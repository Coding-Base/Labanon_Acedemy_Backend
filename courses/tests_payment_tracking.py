import hmac
import hashlib
import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from courses.models import Payment, ActivationUnlock, WebhookEventLog
from courses.webhook_verification import PaystackWebhookVerifier, fulfill_payment


User = get_user_model()


@override_settings(PAYSTACK_SECRET_KEY='sk_test_dummy_secret_key')
class PaymentTrackingFlowTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.student = User.objects.create_user(
            username='student1',
            email='student1@example.com',
            password='Password123!',
            role='student',
        )
        self.admin = User.objects.create_user(
            username='masteradmin',
            email='admin@example.com',
            password='Password123!',
            role='admin',
            is_superuser=True,
            is_staff=True,
        )
        self.payment = Payment.objects.create(
            user=self.student,
            amount=Decimal('5000.00'),
            currency='NGN',
            kind=Payment.KIND_UNLOCK,
            platform_fee=Decimal('5000.00'),
            creator_amount=Decimal('0.00'),
            payment_provider=Payment.PROVIDER_PAYSTACK,
            paystack_reference='PAY_TEST_123456',
            provider_reference=json.dumps({
                'activation_type': 'account',
                'exam_id': 'jamb',
                'selected_subject_ids': [],
            }),
            status=Payment.PENDING,
        )

    def test_webhook_signature_verification_and_charge_success(self):
        payload = {
            'event': 'charge.success',
            'data': {
                'reference': 'PAY_TEST_123456',
                'amount': 500000,
                'currency': 'NGN',
                'fees': 7500,
                'net': 492500,
                'status': 'success',
            },
        }
        raw_body = json.dumps(payload).encode('utf-8')
        sig = hmac.new(b'sk_test_dummy_secret_key', raw_body, hashlib.sha512).hexdigest()

        res = self.client.post(
            '/api/payments/paystack/webhook/',
            data=raw_body,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE=sig,
        )
        self.assertEqual(res.status_code, 200)
        self.payment.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.SUCCESS)
        self.assertTrue(self.payment.webhook_received)
        self.assertTrue(self.student.is_unlocked)
        self.assertTrue(
            ActivationUnlock.objects.filter(user=self.student, exam_identifier='jamb', is_active=True).exists()
        )
        self.assertTrue(WebhookEventLog.objects.filter(reference='PAY_TEST_123456', signature_valid=True).exists())

    def test_webhook_rejects_invalid_signature(self):
        raw_body = json.dumps({'event': 'charge.success', 'data': {'reference': 'PAY_TEST_123456'}}).encode('utf-8')
        res = self.client.post(
            '/api/payments/paystack/webhook/',
            data=raw_body,
            content_type='application/json',
            HTTP_X_PAYSTACK_SIGNATURE='invalid_sig',
        )
        self.assertEqual(res.status_code, 403)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.PENDING)

    def test_admin_reverify_requires_master_admin_and_verifies(self):
        self.client.force_authenticate(user=self.student)
        res_forbidden = self.client.post(f'/api/payments/{self.payment.id}/reverify/')
        self.assertEqual(res_forbidden.status_code, 403)

        self.client.force_authenticate(user=self.admin)
        with patch('courses.payment_views.PaystackClient.verify_payment') as mock_verify:
            mock_verify.return_value = {
                'status': 'success',
                'amount': 500000,
                'currency': 'NGN',
                'fees': 7500,
                'net': 492500,
            }
            res = self.client.post(f'/api/payments/{self.payment.id}/reverify/')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['status'], 'verified')
        self.payment.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.SUCCESS)
        self.assertTrue(self.student.is_unlocked)

    def test_admin_confirm_requires_explicit_flag_and_unlocks(self):
        self.client.force_authenticate(user=self.admin)
        res_bad = self.client.post(f'/api/payments/{self.payment.id}/confirm/', {}, format='json')
        self.assertEqual(res_bad.status_code, 400)

        res_ok = self.client.post(
            f'/api/payments/{self.payment.id}/confirm/',
            {'confirm': True, 'note': 'Confirmed in Paystack dashboard'},
            format='json',
        )
        self.assertEqual(res_ok.status_code, 200)
        self.payment.refresh_from_db()
        self.student.refresh_from_db()
        self.assertEqual(self.payment.status, Payment.SUCCESS)
        self.assertEqual(self.payment.manual_confirmed_by, self.admin)
        self.assertEqual(self.payment.manual_confirmation_note, 'Confirmed in Paystack dashboard')
        self.assertTrue(self.student.is_unlocked)

    def test_admin_webhook_info_endpoint(self):
        self.client.force_authenticate(user=self.admin)
        res = self.client.get('/api/payments/admin/webhook-info/')
        self.assertEqual(res.status_code, 200)
        self.assertIn('/api/payments/paystack/webhook/', res.data['webhook_url'])
        self.assertTrue(res.data['secret_configured'])
