"""
Webhook verification utilities for secure payment status reconciliation.
This module handles verification and processing of webhooks from payment gateways.
"""

import hmac
import hashlib
import json
import os
import logging
from decimal import Decimal
from datetime import datetime, timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Payment, Enrollment, DiplomaEnrollment, ActivationUnlock
from promos.models import PromoCode
from .referral_utils import award_course_purchase, award_material_purchase
from cbt.models import Subject
from .paystack_utils import PaystackClient, get_paystack_webhook_secrets
from .flutterwave_utils import FlutterwaveClient

logger = logging.getLogger(__name__)


class WebhookVerificationError(Exception):
    """Raised when webhook verification fails."""
    pass


class PaystackWebhookVerifier:
    """Handles Paystack webhook signature verification and processing."""
    
    @staticmethod
    def verify_signature(body: bytes, signature: str) -> bool:
        """
        Verify Paystack webhook signature.
        
        Args:
            body: Raw request body
            signature: Signature from X-Paystack-Signature header
            
        Returns:
            True if signature is valid, False otherwise
        """
        if not signature or not body:
            return False
        secrets = get_paystack_webhook_secrets()
        if not secrets:
            logger.error("No Paystack secret key configured for webhook verification")
            return False
        sig_clean = signature.strip().lower()
        for secret in secrets:
            computed = hmac.new(secret.encode('utf-8'), body, hashlib.sha512).hexdigest().lower()
            if hmac.compare_digest(computed, sig_clean):
                return True
        return False
    
    @staticmethod
    def process_webhook(data: dict) -> dict:
        """
        Process Paystack webhook data and update payment status.
        
        Args:
            data: Webhook payload
            
        Returns:
            Dictionary with processing result
        """
        event = data.get('event')
        payload = data.get('data', {})
        
        if event == 'charge.success':
            reference = payload.get('reference')
            return PaystackWebhookVerifier._handle_charge_success(reference, payload)
        
        elif event == 'charge.failed':
            reference = payload.get('reference')
            return PaystackWebhookVerifier._handle_charge_failed(reference)
        
        return {'status': 'ignored', 'event': event}
    
    @staticmethod
    @staticmethod
    def _handle_charge_success(reference: str, payload: dict) -> dict:
        """Handle charge.success webhook event."""
        if not reference:
            return {'status': 'error', 'reference': '', 'message': 'Missing payment reference'}
        try:
            with transaction.atomic():
                payment = Payment.objects.select_for_update().get(paystack_reference=reference)

                # Track webhook receipt
                previous_status = payment.status
                payment.webhook_attempts += 1
                payment.webhook_received = True
                payment.webhook_received_at = timezone.now()

                # Verify currency matches
                tx_currency = (payload.get('currency') or '').strip().upper()
                if tx_currency and payment.currency and tx_currency != payment.currency.upper():
                    payment.save(update_fields=['webhook_attempts', 'webhook_received', 'webhook_received_at'])
                    logger.critical(
                        f"Webhook currency mismatch for reference {reference}: expected {payment.currency}, got {tx_currency}"
                    )
                    return {
                        'status': 'error',
                        'reference': reference,
                        'message': f'Currency mismatch: expected {payment.currency}, got {tx_currency}'
                    }

                # Verify paid amount matches expected amount (fail closed if missing)
                paid_kobo = payload.get('amount')
                expected_kobo = int(Decimal(str(payment.amount)) * Decimal('100'))
                if paid_kobo is None or int(paid_kobo) < expected_kobo:
                    payment.save(update_fields=['webhook_attempts', 'webhook_received', 'webhook_received_at'])
                    logger.critical(
                        f"Webhook amount mismatch for reference {reference}: expected {expected_kobo} kobo, got {paid_kobo} kobo"
                    )
                    return {
                        'status': 'error',
                        'reference': reference,
                        'message': f'Amount mismatch: expected {expected_kobo} kobo, got {paid_kobo} kobo'
                    }

                if payment.status != Payment.SUCCESS:
                    payment.status = Payment.SUCCESS
                    payment.verified_at = timezone.now()

                    # Extract gateway fee from webhook payload (in kobo, convert to Naira)
                    gateway_fee_kobo = payload.get('fees', 0) or 0
                    payment.gateway_fee = Decimal(str(gateway_fee_kobo)) / Decimal('100')
                    payment.net_amount = Decimal(str(payload.get('net', 0) or 0)) / Decimal('100')

                    payment.save()

                    # Create enrollments / unlocks / subscriptions atomically
                    fulfill_payment(payment, payload)

                    logger.info(
                        f"Payment {reference} status updated via webhook: "
                        f"{previous_status} -> {payment.status} | Gateway fee: NGN {payment.gateway_fee}"
                    )
                    return {
                        'status': 'success',
                        'reference': reference,
                        'action': 'updated',
                        'previous_status': previous_status
                    }
                else:
                    # Update gateway fee even if payment already successful
                    if payload.get('fees'):
                        payment.gateway_fee = Decimal(str(payload.get('fees', 0) or 0)) / Decimal('100')
                        payment.net_amount = Decimal(str(payload.get('net', 0) or 0)) / Decimal('100')
                    payment.save()
                    logger.info(f"Webhook received for already successful payment {reference}")
                    return {
                        'status': 'success',
                        'reference': reference,
                        'action': 'acknowledged',
                        'message': 'Payment already successful'
                    }
        
        except Payment.DoesNotExist:
            logger.warning(f"Webhook received for non-existent payment reference: {reference}")
            return {
                'status': 'error',
                'reference': reference,
                'message': 'Payment not found'
            }
        except Exception as e:
            logger.error(f"Error processing charge.success webhook for {reference}: {str(e)}")
            return {
                'status': 'error',
                'reference': reference,
                'message': str(e)
            }
    
    @staticmethod
    def _handle_charge_failed(reference: str) -> dict:
        """Handle charge.failed webhook event."""
        if not reference:
            return {'status': 'error', 'message': 'Missing payment reference'}
        try:
            with transaction.atomic():
                payment = Payment.objects.select_for_update().get(paystack_reference=reference)
                previous_status = payment.status
                payment.webhook_attempts += 1
                payment.webhook_received_at = timezone.now()

                if payment.status not in (Payment.SUCCESS, Payment.FAILED):
                    payment.status = Payment.FAILED
                    payment.save()
                    logger.info(
                        f"Payment {reference} marked as failed via webhook: "
                        f"{previous_status} -> FAILED"
                    )
                    return {
                        'status': 'success',
                        'reference': reference,
                        'action': 'marked_failed'
                    }
                else:
                    payment.save(update_fields=['webhook_attempts', 'webhook_received_at'])
                    logger.info(f"Webhook charge.failed ignored for payment {reference} in status {payment.status}")
                    return {
                        'status': 'success',
                        'reference': reference,
                        'action': 'acknowledged'
                    }
        except Payment.DoesNotExist:
            logger.warning(f"Webhook received for non-existent payment reference: {reference}")
            return {'status': 'error', 'message': 'Payment not found'}
        except Exception as e:
            logger.error(f"Error processing charge.failed webhook for {reference}: {str(e)}")
            return {'status': 'error', 'message': str(e)}
    
    @staticmethod
    def _create_enrollments(payment: Payment, transaction_data: dict = None):
        """Create necessary enrollments based on payment kind."""
        fulfill_payment(payment, transaction_data)

    @staticmethod
    def _handle_material_payment(payment: Payment):
        try:
            from materials.models import Material, MaterialPurchase
            material_id = None
            if payment.provider_reference:
                try:
                    payload = json.loads(payment.provider_reference)
                    material_id = payload.get('material_id') if isinstance(payload, dict) else None
                except Exception:
                    material_id = payment.provider_reference
            if not material_id:
                return
            material = Material.objects.get(id=material_id)
            MaterialPurchase.objects.update_or_create(
                user=payment.user,
                material=material,
                defaults={'payment': payment}
            )
            award_material_purchase(payment, material)
        except Exception as exc:
            logger.error(f"Failed to process material webhook referral/access for payment {payment.id}: {str(exc)}")


class FlutterwaveWebhookVerifier:
    """Handles Flutterwave webhook signature verification and processing."""
    
    @staticmethod
    def verify_signature(body: bytes, signature: str) -> bool:
        """
        Verify Flutterwave webhook signature securely.
        Supports both verif-hash secret header and HMAC-SHA256 signature.
        """
        if not signature:
            return False
        
        secret = os.getenv('FLUTTERWAVE_SECRET_KEY') or getattr(settings, 'FLUTTERWAVE_SECRET_KEY', None)
        enc_key = os.getenv('FLUTTERWAVE_ENCRYPTION_KEY') or getattr(settings, 'FLUTTERWAVE_ENCRYPTION_KEY', None)
        webhook_hash = os.getenv('FLUTTERWAVE_WEBHOOK_HASH')
        
        # 1. Compare against verif-hash secrets
        for candidate in (secret, enc_key, webhook_hash):
            if candidate and hmac.compare_digest(signature.strip(), candidate.strip()):
                return True
                
        # 2. HMAC-SHA256 comparison if body is signed
        if secret and body:
            try:
                body_bytes = body if isinstance(body, bytes) else str(body).encode('utf-8')
                computed = hmac.new(secret.encode('utf-8'), body_bytes, hashlib.sha256).hexdigest()
                if hmac.compare_digest(signature.strip(), computed):
                    return True
            except Exception:
                pass
                
        return False
    
    @staticmethod
    def process_webhook(data: dict) -> dict:
        """
        Process Flutterwave webhook data and update payment status.
        
        Args:
            data: Webhook payload
            
        Returns:
            Dictionary with processing result
        """
        event = data.get('event')
        
        if event == 'charge.completed':
            payload = data.get('data', {})
            reference = payload.get('tx_ref')
            return FlutterwaveWebhookVerifier._handle_charge_completed(reference, payload)
        
        return {'status': 'ignored', 'event': event}
    
    @staticmethod
    def _handle_charge_completed(reference: str, payload: dict) -> dict:
        """Handle charge.completed webhook event."""
        if not reference:
            return {'status': 'error', 'message': 'Missing payment reference'}
        try:
            with transaction.atomic():
                payment = Payment.objects.select_for_update().get(flutterwave_reference=reference)
            
            previous_status = payment.status
            payment.webhook_attempts += 1
            payment.webhook_received_at = timezone.now()
            
            charge_status = payload.get('status')
            
            if charge_status == 'successful':
                if payment.status != Payment.SUCCESS:
                    with transaction.atomic():
                        payment.status = Payment.SUCCESS
                        payment.flutterwave_transaction_id = payload.get('id')
                        payment.verified_at = timezone.now()
                        payment.webhook_received = True
                        
                        # Extract gateway fee from Flutterwave webhook
                        # Flutterwave: charged_amount - amount = gateway fee
                        amount = payload.get('amount', 0)
                        charged_amount = payload.get('charged_amount', 0)
                        payment.gateway_fee = max(0, charged_amount - amount)
                        payment.net_amount = amount
                        
                        payment.save()
                        
                        # Create enrollments
                        FlutterwaveWebhookVerifier._create_enrollments(payment)
                    
                    logger.info(
                        f"Payment {reference} status updated via webhook: "
                        f"{previous_status} → SUCCESS | Gateway fee: ₦{payment.gateway_fee}"
                    )
                    return {
                        'status': 'success',
                        'reference': reference,
                        'action': 'updated',
                        'previous_status': previous_status
                    }
                else:
                    # Update gateway fee even if already successful
                    amount = payload.get('amount', 0)
                    charged_amount = payload.get('charged_amount', 0)
                    if charged_amount > 0:
                        payment.gateway_fee = max(0, charged_amount - amount)
                        payment.net_amount = amount
                    payment.webhook_received = True
                    payment.save()
                    logger.info(f"Webhook received for already successful payment {reference}")
                    return {
                        'status': 'success',
                        'reference': reference,
                        'action': 'acknowledged'
                    }
            
            elif charge_status in ['failed', 'cancelled']:
                if payment.status != Payment.FAILED:
                    payment.status = Payment.FAILED
                    payment.webhook_received = True
                    payment.save()
                    logger.info(
                        f"Payment {reference} marked as failed via webhook: {charge_status}"
                    )
                return {
                    'status': 'success',
                    'reference': reference,
                    'action': 'marked_failed'
                }
        
        except Payment.DoesNotExist:
            logger.warning(f"Webhook received for non-existent payment reference: {reference}")
            return {'status': 'error', 'message': 'Payment not found'}
        except Exception as e:
            logger.error(f"Error processing charge.completed webhook for {reference}: {str(e)}")
            return {'status': 'error', 'message': str(e)}
    
    @staticmethod
    def _create_enrollments(payment: Payment, transaction_data: dict = None):
        """Create necessary enrollments based on payment kind."""
        fulfill_payment(payment, transaction_data)


class PaymentReconciliation:
    """
    Payment reconciliation service to recover payments that may have timed out
    during verification but were actually successful on the gateway.
    """
    
    @staticmethod
    def reconcile_pending_payments(minutes_old: int = 5) -> dict:
        """
        Check pending payments that are older than specified minutes.
        This handles cases where verification timed out but payment succeeded.
        
        Args:
            minutes_old: Only reconcile payments older than this many minutes
            
        Returns:
            Dictionary with reconciliation results
        """
        cutoff_time = timezone.now() - timedelta(minutes=minutes_old)
        
        pending_payments = Payment.objects.filter(
            status=Payment.PENDING,
            created_at__lt=cutoff_time
        ).select_related('user', 'course', 'diploma')
        
        results = {
            'total_checked': 0,
            'paystack_updated': 0,
            'flutterwave_updated': 0,
            'already_successful': 0,
            'confirmed_failed': 0,
            'errors': [],
            'details': []
        }
        
        for payment in pending_payments:
            results['total_checked'] += 1
            
            try:
                if payment.payment_provider == Payment.PROVIDER_PAYSTACK:
                    result = PaymentReconciliation._reconcile_paystack_payment(payment)
                elif payment.payment_provider == Payment.PROVIDER_FLUTTERWAVE:
                    result = PaymentReconciliation._reconcile_flutterwave_payment(payment)
                else:
                    result = {'status': 'error', 'message': 'Unknown provider'}
                
                results['details'].append({
                    'payment_id': payment.id,
                    'reference': payment.paystack_reference or payment.flutterwave_reference,
                    **result
                })
                
                if result.get('status') == 'updated':
                    if payment.payment_provider == Payment.PROVIDER_PAYSTACK:
                        results['paystack_updated'] += 1
                    else:
                        results['flutterwave_updated'] += 1
                    logger.info(
                        f"Payment {payment.id} reconciled: {result.get('action')}"
                    )
                
            except Exception as e:
                error_msg = f"Payment {payment.id}: {str(e)}"
                results['errors'].append(error_msg)
                logger.error(f"Reconciliation error: {error_msg}")
        
        logger.info(
            f"Payment reconciliation complete: {results['paystack_updated']} Paystack, "
            f"{results['flutterwave_updated']} Flutterwave updated"
        )
        
        return results
    
    @staticmethod
    def _reconcile_paystack_payment(payment: Payment) -> dict:
        """Check Paystack payment status and update if successful."""
        try:
            if not payment.paystack_reference:
                return {'status': 'error', 'message': 'No Paystack reference'}
            
            client = PaystackClient()
            transaction_data = client.verify_payment(payment.paystack_reference)
            
            if transaction_data.get('status') == 'success':
                # Gateway says payment succeeded
                if payment.status == Payment.SUCCESS:
                    return {
                        'status': 'acknowledged',
                        'action': 'already_successful',
                        'gateway_status': 'success'
                    }
                
                # Verify currency & paid amount match expected
                tx_currency = (transaction_data.get('currency') or '').strip().upper()
                if tx_currency and payment.currency and tx_currency != payment.currency.upper():
                    return {
                        'status': 'error',
                        'message': f'Currency mismatch: expected {payment.currency}, got {tx_currency}'
                    }

                paid_kobo = transaction_data.get('amount')
                expected_kobo = int(Decimal(str(payment.amount)) * Decimal('100'))
                if paid_kobo is None or int(paid_kobo) < expected_kobo:
                    logger.critical(
                        f"Reconciliation amount mismatch for payment {payment.id}: expected {expected_kobo} kobo, got {paid_kobo} kobo"
                    )
                    return {
                        'status': 'error',
                        'message': f'Amount mismatch: expected {expected_kobo} kobo, got {paid_kobo} kobo'
                    }

                # Update payment to success
                with transaction.atomic():
                    locked_payment = Payment.objects.select_for_update().get(id=payment.id)
                    if locked_payment.status == Payment.SUCCESS:
                        return {
                            'status': 'acknowledged',
                            'action': 'already_successful',
                            'gateway_status': 'success'
                        }
                    locked_payment.status = Payment.SUCCESS
                    locked_payment.verified_at = timezone.now()
                    locked_payment.webhook_received = True  # Mark as reconciled
                    
                    # Extract gateway fee from Paystack reconciliation
                    gateway_fee_kobo = transaction_data.get('fees', 0) or 0
                    locked_payment.gateway_fee = Decimal(str(gateway_fee_kobo)) / Decimal('100')
                    locked_payment.net_amount = Decimal(str(transaction_data.get('net', 0) or 0)) / Decimal('100')
                    
                    locked_payment.save()
                    
                    # Create enrollments / unlocks / subscriptions
                    fulfill_payment(locked_payment, transaction_data)
                
                return {
                    'status': 'updated',
                    'action': 'recovered_from_timeout',
                    'gateway_status': 'success'
                }
            else:
                gw_status = (transaction_data.get('status') or '').lower()
                # Only mark FAILED when gateway explicitly reports failed/reversed (not abandoned/ongoing)
                if gw_status in ('failed', 'reversed') and payment.status != Payment.FAILED:
                    payment.status = Payment.FAILED
                    payment.save(update_fields=['status'])
                    return {
                        'status': 'updated',
                        'action': 'confirmed_failed',
                        'gateway_status': gw_status
                    }
                return {
                    'status': 'acknowledged',
                    'action': 'still_pending' if gw_status not in ('failed', 'reversed') else 'already_failed',
                    'gateway_status': gw_status or 'unknown'
                }
        
        except Exception as e:
            logger.error(f"Paystack reconciliation error for payment {payment.id}: {str(e)}")
            return {
                'status': 'error',
                'message': str(e)
            }
    
    @staticmethod
    def _reconcile_flutterwave_payment(payment: Payment) -> dict:
        """Check Flutterwave payment status and update if successful."""
        try:
            if not payment.flutterwave_reference:
                return {'status': 'error', 'message': 'No Flutterwave reference'}
            
            client = FlutterwaveClient()
            transaction_data = client.verify_payment_by_reference(payment.flutterwave_reference)
            
            if transaction_data.get('status') == 'successful':
                # Gateway says payment succeeded
                if payment.status == Payment.SUCCESS:
                    return {
                        'status': 'acknowledged',
                        'action': 'already_successful',
                        'gateway_status': 'successful'
                    }
                
                # Update payment to success
                with transaction.atomic():
                    payment.status = Payment.SUCCESS
                    payment.flutterwave_transaction_id = transaction_data.get('id')
                    payment.verified_at = timezone.now()
                    payment.webhook_received = True  # Mark as reconciled
                    
                    # Extract gateway fee from Flutterwave reconciliation
                    amount = transaction_data.get('amount', 0)
                    charged_amount = transaction_data.get('charged_amount', 0)
                    payment.gateway_fee = max(0, charged_amount - amount)
                    payment.net_amount = amount
                    
                    payment.save()
                    
                    # Create enrollments
                    FlutterwaveWebhookVerifier._create_enrollments(payment)
                
                return {
                    'status': 'updated',
                    'action': 'recovered_from_timeout',
                    'gateway_status': 'successful'
                }
            else:
                gw_status = (transaction_data.get('status') or '').lower()
                # Only mark FAILED when gateway explicitly reports failed/reversed (not abandoned/ongoing)
                if gw_status in ('failed', 'reversed') and payment.status != Payment.FAILED:
                    payment.status = Payment.FAILED
                    payment.save(update_fields=['status'])
                    return {
                        'status': 'updated',
                        'action': 'confirmed_failed',
                        'gateway_status': gw_status
                    }
                return {
                    'status': 'acknowledged',
                    'action': 'still_pending' if gw_status not in ('failed', 'reversed') else 'already_failed',
                    'gateway_status': gw_status or 'unknown'
                }
        
        except Exception as e:
            logger.error(f"Flutterwave reconciliation error for payment {payment.id}: {str(e)}")
            return {
                'status': 'error',
                'message': str(e)
            }


def fulfill_payment(payment: Payment, transaction_data: dict = None, skip_consumables: bool = False):
    """
    Unified, idempotent fulfillment for a successful Payment across all flows:
    VerifyPaymentView, webhooks, reconciliation, and admin manual confirm/reverify.
    """
    # 1. Consume promo code atomically if present (skip on already-fulfilled re-checks)
    if not skip_consumables:
        try:
            if getattr(payment, 'promo_code', None):
                promo = PromoCode.objects.select_for_update().filter(code=payment.promo_code).first()
                if promo and promo.is_usable():
                    promo.consume()
                    logger.info(f"Promo {promo.code} consumed for Payment {payment.id}")
        except Exception:
            logger.exception(f"Error consuming promo for Payment {payment.id}")

    # 2. Grant access by payment kind
    if payment.kind == Payment.KIND_COURSE and payment.course:
        Enrollment.objects.update_or_create(
            user=payment.user,
            course=payment.course,
            defaults={'purchased': True, 'purchased_at': timezone.now()}
        )
        try:
            award_course_purchase(payment)
        except Exception:
            logger.exception(f"Failed to award course referral for Payment {payment.id}")

    elif payment.kind == Payment.KIND_DIPLOMA and payment.diploma:
        DiplomaEnrollment.objects.update_or_create(
            user=payment.user,
            diploma=payment.diploma,
            defaults={'purchased': True, 'purchased_at': timezone.now()}
        )

    elif payment.kind == Payment.KIND_MATERIAL:
        _handle_material_payment(payment, transaction_data)

    elif payment.kind == Payment.KIND_UNLOCK:
        _handle_unlock_payment(payment, transaction_data)

    elif payment.kind == Payment.KIND_SUBSCRIPTION and not skip_consumables:
        _handle_subscription_payment(payment, transaction_data)


def _handle_material_payment(payment: Payment, transaction_data: dict = None):
    try:
        import uuid as uuid_module
        from materials.models import Material, MaterialPurchase

        material_id = None
        if payment.provider_reference:
            try:
                payload = json.loads(payment.provider_reference)
                if isinstance(payload, dict):
                    material_id = payload.get('material_id') or payload.get('item_id')
            except Exception:
                material_id = payment.provider_reference

        if not material_id and isinstance(transaction_data, dict):
            tx_meta = transaction_data.get('metadata') or {}
            if isinstance(tx_meta, dict):
                material_id = tx_meta.get('item_id') or tx_meta.get('material_id')

        if not material_id:
            logger.error(f"No material_id found for Payment {payment.id}")
            return

        mat_id_uuid = uuid_module.UUID(str(material_id)) if isinstance(material_id, str) else material_id
        material = Material.objects.get(id=mat_id_uuid)
        MaterialPurchase.objects.update_or_create(
            user=payment.user,
            material=material,
            defaults={'payment': payment, 'accessed_at': timezone.now()}
        )
        try:
            award_material_purchase(payment, material)
        except Exception:
            logger.exception(f"Failed to award material referral for Payment {payment.id}")
    except Exception as exc:
        logger.error(f"Failed to process material access for payment {payment.id}: {str(exc)}")


def _handle_subscription_payment(payment: Payment, transaction_data: dict = None):
    try:
        from .subscription_models import ProPlan, UserSubscription

        plan = None
        auto_renew = True
        try:
            meta = json.loads(payment.provider_reference or '{}')
            if isinstance(meta, dict):
                plan_id = meta.get('plan_id')
                auto_renew = meta.get('auto_renew', True)
                if plan_id:
                    plan = ProPlan.objects.filter(id=plan_id).first()
        except Exception:
            pass

        if not plan:
            plan = ProPlan.objects.filter(is_active=True).first()

        auth_data = (transaction_data or {}).get('authorization', {}) if isinstance(transaction_data, dict) else {}
        customer_data = (transaction_data or {}).get('customer', {}) if isinstance(transaction_data, dict) else {}
        auth_code = auth_data.get('authorization_code') if isinstance(auth_data, dict) else None
        last4 = auth_data.get('last4') if isinstance(auth_data, dict) else None
        brand = auth_data.get('brand') if isinstance(auth_data, dict) else None
        customer_code = customer_data.get('customer_code') if isinstance(customer_data, dict) else None

        now = timezone.now()
        interval_days = plan.billing_interval_days if plan else 30
        end_date = now + timedelta(days=interval_days)

        existing_sub = UserSubscription.objects.filter(user=payment.user).first()
        if existing_sub:
            existing_sub.plan = plan
            existing_sub.status = UserSubscription.STATUS_ACTIVE
            existing_sub.start_date = now
            existing_sub.end_date = end_date
            existing_sub.auto_renew = auto_renew
            if auth_code:
                existing_sub.paystack_authorization_code = auth_code
            if customer_code:
                existing_sub.paystack_customer_code = customer_code
            if last4:
                existing_sub.card_last4 = last4
            if brand:
                existing_sub.card_brand = brand
            existing_sub.save()
        else:
            UserSubscription.objects.create(
                user=payment.user,
                plan=plan,
                status=UserSubscription.STATUS_ACTIVE,
                start_date=now,
                end_date=end_date,
                auto_renew=auto_renew,
                paystack_authorization_code=auth_code,
                paystack_customer_code=customer_code,
                card_last4=last4,
                card_brand=brand,
            )
    except Exception as exc:
        logger.error(f"Failed to process subscription for payment {payment.id}: {str(exc)}")


# Helper functions for unlock payment handling
def _handle_unlock_payment(payment: Payment, transaction_data: dict = None):
    """Create activation unlock records for unlock kind payments.
    
    Metadata structure:
    {
        'activation_type': 'exam' | 'interview' | 'account' | 'mock_exam',
        'exam_id': str (for CBT exams),
        'subject_id': int (for interview subjects - legacy),
        'selected_subject_ids': [1, 2, 3, 4, 5] (for CBT exam subject selection)
    }
    """
    try:
        meta = None
        if payment.provider_reference:
            try:
                meta = json.loads(payment.provider_reference)
            except Exception:
                meta = None

        tx_meta = transaction_data.get('metadata') if isinstance(transaction_data, dict) else {}
        activation = None
        if isinstance(tx_meta, dict) and tx_meta.get('activation'):
            activation = tx_meta.get('activation')
        elif isinstance(tx_meta, dict) and tx_meta.get('activation_type'):
            activation = tx_meta
        elif isinstance(meta, dict):
            activation = meta.get('activation') or meta

        if activation and isinstance(activation, dict):
            exam_identifier = activation.get('exam_id')
            subject_id = activation.get('subject_id')
            selected_subject_ids = activation.get('selected_subject_ids', [])
            activation_type = activation.get('activation_type')

            if activation_type == 'mock_exam':
                mock_exam_id = activation.get('mock_exam_id') or activation.get('exam_id')
                if mock_exam_id:
                    try:
                        unlock, created = ActivationUnlock.objects.get_or_create(
                            user=payment.user,
                            exam_identifier=f"mock_exam_{mock_exam_id}",
                            defaults={'payment': payment}
                        )
                        if not created:
                            unlock.payment = payment
                            unlock.is_active = True
                            unlock.revoked_at = None
                            unlock.revocation_reason = None
                            unlock.expires_at = None
                            unlock.save(update_fields=['payment', 'is_active', 'revoked_at', 'revocation_reason', 'expires_at'])
                        elif created:
                            logger.info(f"Created mock exam unlock for user {payment.user.username}, exam {mock_exam_id}")
                    except Exception as e:
                        logger.error(f"Failed to create mock exam unlock: {str(e)}")
            elif exam_identifier or subject_id:
                unlock, created = ActivationUnlock.objects.get_or_create(
                    user=payment.user,
                    exam_identifier=str(exam_identifier) if exam_identifier else None,
                    subject_id=int(subject_id) if subject_id else None,
                    defaults={'payment': payment}
                )
                if not created:
                    unlock.payment = payment
                    unlock.is_active = True
                    unlock.revoked_at = None
                    unlock.revocation_reason = None
                    unlock.expires_at = None
                    unlock.save(update_fields=['payment', 'is_active', 'revoked_at', 'revocation_reason', 'expires_at'])
                
                # For CBT exam unlocks: add selected subjects to M2M relationship
                if exam_identifier and selected_subject_ids:
                    try:
                        from cbt.models import Exam
                        exam = None
                        try:
                            if str(exam_identifier).isdigit():
                                exam = Exam.objects.get(id=int(exam_identifier))
                            else:
                                exam = Exam.objects.get(slug=exam_identifier)
                        except Exam.DoesNotExist:
                            pass
                        
                        limit = exam.subject_select_limit if exam else 5
                        if limit == 0:
                            limit = len(selected_subject_ids)
                        
                        subject_ids = selected_subject_ids[:limit] if isinstance(selected_subject_ids, list) else []
                        subjects = Subject.objects.filter(id__in=subject_ids)
                        unlock.selected_exam_subjects.set(subjects)
                        logger.info(f"Added {len(subjects)} subjects to unlock {unlock.id}")
                    except Exception as e:
                        logger.warning(f"Failed to set selected subjects for unlock {unlock.id}: {str(e)}")

                # Exam referral cash reward hook
                try:
                    from .exam_referral_views import check_exam_referral_reward
                    check_exam_referral_reward(payment.user, exam_identifier, unlock)
                except Exception as ref_err:
                    logger.warning(f"Exam referral reward check failed for user {payment.user.id}: {ref_err}")

            # Mark account unlocked if activation_type == 'account'
            if activation_type == 'account':
                payment.user.is_unlocked = True
                payment.user.save(update_fields=['is_unlocked'])
                logger.info(f"User {payment.user.id} marked as unlocked via account activation payment {payment.id}")
    except Exception as e:
        logger.error(f"Failed to create activation unlock for payment {payment.id}: {str(e)}")


# Assign helper to verifier classes
PaystackWebhookVerifier._handle_unlock_payment = staticmethod(_handle_unlock_payment)
FlutterwaveWebhookVerifier._handle_unlock_payment = staticmethod(_handle_unlock_payment)
