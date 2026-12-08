from rest_framework import viewsets, permissions, status, filters
from rest_framework.pagination import PageNumberPagination
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.views import APIView
from django.core.mail import send_mail
from rest_framework.permissions import AllowAny
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from django.core.files.storage import default_storage
from django.db import models
from django.db.models import Sum, Count, Q
from django.http import JsonResponse, FileResponse
from django.utils import timezone
from django.conf import settings
from django.utils.text import slugify
import uuid
import random
import string
import os

from users.permissions import IsMasterAdmin
from users.models import User
from messaging.models import Message
from .models import (
    Institution, Course, Module, Lesson, Enrollment, CartItem, 
    Diploma, DiplomaEnrollment, Portfolio, PortfolioGalleryItem, 
    Certificate, Payment, GospelVideo, SeriesItem,
    ModuleQuiz, QuizQuestion, QuizOption, ModuleQuizAttempt, QuizAnswer,
    LegalDocument
)
from .serializers import (
    InstitutionSerializer, CourseSerializer, ModuleSerializer, 
    LessonSerializer, EnrollmentSerializer, CartItemSerializer, 
    DiplomaSerializer, DiplomaEnrollmentSerializer, PortfolioSerializer, 
    PortfolioGalleryItemSerializer, CertificateSerializer, PaymentSerializer,
    GospelVideoSerializer, SeriesItemSerializer,
    ModuleQuizSerializer, QuizQuestionSerializer, QuizOptionSerializer,
    ModuleQuizAttemptSerializer, ModuleQuizAttemptSubmitSerializer,
    LegalDocumentSerializer
)
from .permissions import IsCreatorOrTeacherOrAdmin
from rest_framework.decorators import action
from rest_framework.response import Response

# --- NEW PERMISSION CLASS ---
class IsInstitutionOwnerOrReadOnly(permissions.BasePermission):
    """
    Custom permission to only allow owners of an institution to edit it.
    """
    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True
        return obj.owner == request.user or request.user.is_staff


class StandardResultsSetPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100

class CourseViewSet(viewsets.ModelViewSet):
    queryset = Course.objects.all().order_by('-created_at')
    serializer_class = CourseSerializer
    permission_classes = [IsCreatorOrTeacherOrAdmin]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter, DjangoFilterBackend]
    search_fields = ['title', 'description', 'creator__username', 'institution__name']
    filterset_fields = ['published', 'price', 'institution', 'creator']
    ordering_fields = ['created_at', 'price', 'title']

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    @action(detail=True, methods=['post'], permission_classes=[permissions.AllowAny])
    def increment_views(self, request, pk=None):
        """Atomically increment the course views count."""
        try:
            course = Course.objects.get(pk=pk)
        except Course.DoesNotExist:
            return Response({'detail': 'Course not found'}, status=404)
        
        course.views_count = models.F('views_count') + 1
        course.save(update_fields=['views_count'])
        return Response({'status': 'views incremented'})

    def get_queryset(self):
        if IsMasterAdmin().has_permission(self.request, self):
            qs = Course.objects.all().order_by('-created_at')
        elif self.request.user.is_authenticated:
            qs = Course.objects.filter(
                Q(creator=self.request.user) | Q(published=True)
            ).order_by('-created_at')
        else:
            qs = Course.objects.filter(published=True).order_by('-created_at')

        # Filter by is_series query param
        is_series = self.request.query_params.get('is_series')
        if is_series is not None:
            val = is_series.lower() in ('true', '1')
            qs = qs.filter(is_series=val)

        return qs


    def perform_create(self, serializer):
        title = serializer.validated_data.get('title', '')
        base_slug = slugify(title) or 'course'
        slug = base_slug
        i = 0
        while Course.objects.filter(slug=slug).exists():
            i += 1
            suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=4))
            slug = f"{base_slug}-{suffix}"
        
        # Automatically link the user's institution if they have one
        institution = Institution.objects.filter(owner=self.request.user).first()
        
        course = serializer.save(
            creator=self.request.user, 
            slug=slug,
            institution=institution 
        )
        self._update_series_items(course)

    def perform_update(self, serializer):
        course = serializer.save()
        self._update_series_items(course)

    def _update_series_items(self, course):
        if not course.is_series:
            return
        
        sub_course_ids = None
        if hasattr(self.request.data, 'getlist'):
            sub_course_ids = self.request.data.getlist('sub_course_ids')
        
        if not sub_course_ids:
            raw_ids = self.request.data.get('sub_course_ids')
            if raw_ids is not None:
                sub_course_ids = raw_ids if isinstance(raw_ids, list) else [raw_ids]
        
        if sub_course_ids:
            SeriesItem.objects.filter(series=course).delete()
            for idx, sc_id in enumerate(sub_course_ids):
                try:
                    sub_c = Course.objects.get(id=sc_id)
                    SeriesItem.objects.create(series=course, course=sub_c, order=idx)
                except (Course.DoesNotExist, ValueError):
                    pass


    @action(detail=True, methods=['get'], permission_classes=[IsMasterAdmin])
    def admin_detail(self, request, pk=None):
        """Admin-facing detailed course view including sales and enrollment stats."""
        try:
            course = Course.objects.get(pk=pk)
        except Course.DoesNotExist:
            return Response({'detail': 'Course not found'}, status=404)

        serializer = CourseSerializer(course, context={'request': request})

        sold_count = Payment.objects.filter(course=course, status=Payment.SUCCESS).count()
        payments_total = Payment.objects.filter(course=course, status=Payment.SUCCESS).aggregate(total=Sum('amount'))['total'] or 0
        students_count = Enrollment.objects.filter(course=course, purchased=True).values('user').distinct().count()

        data = serializer.data
        data.update({
            'sold_count': sold_count,
            'payments_total': float(payments_total),
            'students_count': students_count,
        })
        return Response(data)

    @action(detail=True, methods=['post'], permission_classes=[IsMasterAdmin])
    def unpublish(self, request, pk=None):
        try:
            course = Course.objects.get(pk=pk)
        except Course.DoesNotExist:
            return Response({'detail': 'Course not found'}, status=404)
        course.published = False
        course.save()
        return Response({'detail': 'Course unpublished'})

class ModuleViewSet(viewsets.ModelViewSet):
    queryset = Module.objects.all().order_by('order') # Added order_by
    serializer_class = ModuleSerializer
    permission_classes = [IsCreatorOrTeacherOrAdmin]

    def perform_create(self, serializer):
        course = serializer.validated_data.get('course')
        if course and course.creator != self.request.user and not self.request.user.is_staff:
            raise permissions.PermissionDenied('You do not own this course')
        serializer.save()

class LessonViewSet(viewsets.ModelViewSet):
    queryset = Lesson.objects.all().order_by('order') # Added order_by
    serializer_class = LessonSerializer
    permission_classes = [IsCreatorOrTeacherOrAdmin]

    def perform_create(self, serializer):
        module = serializer.validated_data.get('module')
        if module and module.course.creator != self.request.user and not self.request.user.is_staff:
            raise permissions.PermissionDenied('You do not own this module/course')
        lesson = serializer.save()
        if lesson.video_s3 and lesson.video_s3.duration:
            # Add duration from video automatically
            lesson.duration_minutes = max(1, int(lesson.video_s3.duration / 60))
            lesson.save(update_fields=['duration_minutes'])

    def perform_update(self, serializer):
        module = serializer.validated_data.get('module')
        if module and module.course.creator != self.request.user and not self.request.user.is_staff:
            raise permissions.PermissionDenied('You do not own this module/course')
        lesson = serializer.save()
        if lesson.video_s3 and lesson.video_s3.duration:
            lesson.duration_minutes = max(1, int(lesson.video_s3.duration / 60))
            lesson.save(update_fields=['duration_minutes'])

    @action(detail=False, methods=['post'], permission_classes=[IsCreatorOrTeacherOrAdmin])
    def reorder(self, request):
        """Reorder lessons within a module. Expects payload: {'lessons': [{'id': 1, 'order': 0}, {'id': 2, 'order': 1}]}"""
        items = request.data.get('lessons') or request.data.get('items')
        if not isinstance(items, list):
            return Response({'detail': 'lessons list is required'}, status=status.HTTP_400_BAD_REQUEST)
        
        updated_count = 0
        for item in items:
            lesson_id = item.get('id')
            new_order = item.get('order')
            if lesson_id is not None and new_order is not None:
                Lesson.objects.filter(id=lesson_id).update(order=new_order)
                updated_count += 1
        
        return Response({'status': 'success', 'updated_count': updated_count})


class LessonMediaUploadView(APIView):
    permission_classes = [IsCreatorOrTeacherOrAdmin, permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, format=None):
        upload = request.FILES.get('file')
        if not upload:
            return JsonResponse({'detail': 'No file provided'}, status=400)
        ext = upload.name.split('.')[-1]
        name = f"lessons/{uuid.uuid4().hex}.{ext}"
        
        # Use Cloudinary explicitly for lesson media (images, documents, etc.)
        # If Cloudinary is enabled, use it; otherwise fall back to default storage
        use_cloudinary = os.environ.get('USE_CLOUDINARY', 'False').lower() in ('1', 'true', 'yes')
        
        if use_cloudinary:
            try:
                from cloudinary_storage.storage import MediaCloudinaryStorage
                storage = MediaCloudinaryStorage()
            except ImportError:
                storage = default_storage
        else:
            storage = default_storage
        
        saved_name = storage.save(name, upload)
        try:
            url = storage.url(saved_name)
        except Exception:
            url = f"{getattr(settings, 'SITE_URL', '').rstrip('/')}{getattr(settings, 'MEDIA_URL', '/media/')}{saved_name}"
        if url.startswith('/') and getattr(settings, 'SITE_URL', None):
            url = f"{settings.SITE_URL.rstrip('/')}{url}"
        return JsonResponse({'name': saved_name, 'url': url})


class CourseImageUploadView(APIView):
    permission_classes = [IsCreatorOrTeacherOrAdmin, permissions.IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, format=None):
        upload = request.FILES.get('file')
        if not upload:
            return JsonResponse({'detail': 'No file provided'}, status=400)
        ext = upload.name.split('.')[-1]
        name = f"courses/{uuid.uuid4().hex}.{ext}"
        
        # Use Cloudinary explicitly for course images (not videos)
        # If Cloudinary is enabled, use it; otherwise fall back to default storage
        use_cloudinary = os.environ.get('USE_CLOUDINARY', 'False').lower() in ('1', 'true', 'yes')
        
        if use_cloudinary:
            try:
                from cloudinary_storage.storage import MediaCloudinaryStorage
                storage = MediaCloudinaryStorage()
            except ImportError:
                storage = default_storage
        else:
            storage = default_storage
        
        saved_name = storage.save(name, upload)
        try:
            url = storage.url(saved_name)
        except Exception:
            url = f"{getattr(settings, 'SITE_URL', '').rstrip('/')}{getattr(settings, 'MEDIA_URL', '/media/')}{saved_name}"
        if url.startswith('/') and getattr(settings, 'SITE_URL', None):
            url = f"{settings.SITE_URL.rstrip('/')}{url}"
        
        course_id = request.data.get('course_id') or request.POST.get('course_id')
        if course_id:
            try:
                course = Course.objects.get(pk=course_id)
                course.image = url
                course.save()
            except Course.DoesNotExist:
                pass
        return JsonResponse({'name': saved_name, 'url': url})

class InstitutionViewSet(viewsets.ModelViewSet):
    queryset = Institution.objects.all().order_by('-created_at')
    serializer_class = InstitutionSerializer
    permission_classes = [permissions.IsAuthenticated, IsInstitutionOwnerOrReadOnly]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description', 'owner__username']
    ordering_fields = ['name', 'created_at']
    ordering = ['-created_at']

    def get_queryset(self):
        return Institution.objects.all().order_by('-created_at')

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)

    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def my_institution(self, request):
        """Get the current user's institution"""
        institution = Institution.objects.filter(owner=request.user).first()
        
        if institution:
            serializer = self.get_serializer(institution)
            return Response(serializer.data)
        else:
            return Response(
                {'detail': 'You do not have an institution account'},
                status=status.HTTP_404_NOT_FOUND
            )

class EnrollmentViewSet(viewsets.ModelViewSet):
    queryset = Enrollment.objects.all().order_by('-purchased_at') # Added order_by default
    serializer_class = EnrollmentSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        qs = Enrollment.objects.filter(user=self.request.user).order_by('-purchased_at')
        is_series = self.request.query_params.get('is_series')
        if is_series is not None:
            val = is_series.lower() in ('true', '1')
            qs = qs.filter(course__is_series=val)
        return qs


    def perform_create(self, serializer):
        course = serializer.validated_data.get('course')
        user = self.request.user
        enrollment = serializer.save(user=user)
        if course and float(course.price) == 0:
            enrollment.purchased = True
            enrollment.purchased_at = timezone.now()
            enrollment.save()
            
            payment_exists = Payment.objects.filter(
                user=user,
                course=course,
                status=Payment.SUCCESS,
                kind=Payment.KIND_COURSE
            ).exists()
            
            if not payment_exists:
                Payment.objects.create(
                    user=user,
                    course=course,
                    amount=0,
                    platform_fee=0,
                    kind=Payment.KIND_COURSE,
                    status=Payment.SUCCESS,
                )


    @action(detail=True, methods=['post'])
    def purchase(self, request, pk=None):
        enrollment = self.get_object()
        if enrollment.purchased:
            return Response({'detail': 'Already purchased'}, status=status.HTTP_400_BAD_REQUEST)

        course = enrollment.course
        amount = float(course.price)

        if amount == 0:
            enrollment.purchased = True
            enrollment.purchased_at = timezone.now()
            enrollment.save()
            Payment.objects.create(
                user=request.user,
                course=course,
                amount=0,
                platform_fee=0,
                kind=Payment.KIND_COURSE,
                status=Payment.SUCCESS,
            )
            return Response({'detail': 'Enrollment completed (free course)'} , status=status.HTTP_200_OK)

        commission = getattr(settings, 'PLATFORM_COMMISSION', 0.05)
        platform_fee = float(amount) * float(commission)

        payment = Payment.objects.create(
            user=request.user,
            course=course,
            amount=amount,
            platform_fee=platform_fee,
            status=Payment.PENDING,
            kind=Payment.KIND_COURSE,
        )

        fake_payment_url = f"https://pay.example.com/checkout/{payment.id}"
        serializer = PaymentSerializer(payment)
        return Response({'payment': serializer.data, 'payment_url': fake_payment_url})

class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Payment.objects.all().order_by('-created_at')
    serializer_class = PaymentSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        user = self.request.user
        params = self.request.query_params

        # 1. Master Admin sees everything
        if IsMasterAdmin().has_permission(self.request, self):
            qs = Payment.objects.all().order_by('-created_at')
            if params.get('status'):
                qs = qs.filter(status=params.get('status'))
            return qs

        # 2. Filter by Tutor
        tutor_param = params.get('tutor')
        status_param = params.get('status')
        
        if tutor_param:
            try:
                tutor_id = int(tutor_param)
                if user.id == tutor_id:
                    qs = Payment.objects.filter(
                        Q(course__creator__id=tutor_id) | Q(diploma__creator__id=tutor_id)
                    ).order_by('-created_at')
                    if status_param:
                        qs = qs.filter(status=status_param)
                    return qs
            except (TypeError, ValueError):
                pass
            return Payment.objects.none()

        # 3. Filter by Institution
        institution_param = params.get('course__institution') or params.get('diploma__institution')
        if institution_param:
            try:
                institution_id = int(institution_param)
                Institution.objects.get(id=institution_id, owner=user)
                
                qs = Payment.objects.filter(
                    Q(course__institution__id=institution_id) | Q(diploma__institution__id=institution_id)
                ).order_by('-created_at')
                
                if status_param:
                    qs = qs.filter(status=status_param)
                return qs
            except (Institution.DoesNotExist, TypeError, ValueError):
                return Payment.objects.none()

        # 4. Default: User's own purchases
        qs = Payment.objects.filter(user=user).order_by('-created_at')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    @action(detail=False, methods=['get'], permission_classes=[IsMasterAdmin])
    def admin_list(self, request):
        queryset = Payment.objects.select_related('user', 'course', 'diploma', 'manual_confirmed_by').order_by('-created_at')
        status_filter = request.query_params.get('status')
        if status_filter and status_filter in (Payment.PENDING, Payment.SUCCESS, Payment.FAILED):
            queryset = queryset.filter(status=status_filter)
        search = (request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(paystack_reference__icontains=search) |
                Q(flutterwave_reference__icontains=search) |
                Q(user__email__icontains=search) |
                Q(user__username__icontains=search)
            )
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], permission_classes=[IsMasterAdmin])
    def stats(self, request):
        total_revenue = Payment.objects.filter(status=Payment.SUCCESS).aggregate(total=Sum('amount'))['total'] or 0
        total_transactions = Payment.objects.filter(status=Payment.SUCCESS).count()
        platform_commission = Payment.objects.filter(status=Payment.SUCCESS).aggregate(total=Sum('platform_fee'))['total'] or 0
        pending_payouts = Payment.objects.filter(status=Payment.PENDING).aggregate(total=Sum('amount'))['total'] or 0
        return Response({
            'total_revenue': float(total_revenue),
            'total_transactions': total_transactions,
            'platform_commission': float(platform_commission),
            'pending_payouts': float(pending_payouts)
        })

class CartItemViewSet(viewsets.ModelViewSet):
    queryset = CartItem.objects.all().order_by('-added_at')
    serializer_class = CartItemSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        return CartItem.objects.filter(user=self.request.user).order_by('-added_at')

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=True, methods=['post'])
    def checkout(self, request, pk=None):
        cart_item = self.get_object()
        course = cart_item.course
        amount = float(course.price)

        if amount == 0:
            enrollment, _ = Enrollment.objects.get_or_create(user=request.user, course=course)
            enrollment.purchased = True
            enrollment.purchased_at = timezone.now()
            enrollment.save()
            Payment.objects.create(
                user=request.user,
                course=course,
                amount=0,
                platform_fee=0,
                kind=Payment.KIND_COURSE,
                status=Payment.SUCCESS,
            )
            cart_item.delete()
            return Response({'detail': 'Enrolled (free course)'} , status=status.HTTP_200_OK)

        commission = getattr(settings, 'PLATFORM_COMMISSION', 0.05)
        platform_fee = float(amount) * float(commission)
        payment = Payment.objects.create(
            user=request.user,
            course=course,
            amount=amount,
            platform_fee=platform_fee,
            status=Payment.PENDING,
            kind=Payment.KIND_COURSE,
        )

        fake_payment_url = f"https://pay.example.com/checkout/{payment.id}"
        serializer = PaymentSerializer(payment)
        return Response({'payment': serializer.data, 'payment_url': fake_payment_url})

    @action(detail=False, methods=['post'])
    def checkout_all(self, request):
        items = self.get_queryset()
        payments = []
        for item in items:
            course = item.course
            amount = float(course.price)
            if amount == 0:
                enrollment, _ = Enrollment.objects.get_or_create(user=request.user, course=course)
                enrollment.purchased = True
                enrollment.purchased_at = timezone.now()
                enrollment.save()
                Payment.objects.create(
                    user=request.user,
                    course=course,
                    amount=0,
                    platform_fee=0,
                    kind=Payment.KIND_COURSE,
                    status=Payment.SUCCESS,
                )
                item.delete()
            else:
                commission = getattr(settings, 'PLATFORM_COMMISSION', 0.05)
                platform_fee = float(amount) * float(commission)
                payment = Payment.objects.create(
                    user=request.user,
                    course=course,
                    amount=amount,
                    platform_fee=platform_fee,
                    status=Payment.PENDING,
                    kind=Payment.KIND_COURSE,
                )
                payments.append({'payment_id': payment.id, 'payment_url': f"https://pay.example.com/checkout/{payment.id}", 'course': course.id})

        return Response({'payments': payments})

class DiplomaViewSet(viewsets.ModelViewSet):
    queryset = Diploma.objects.all().order_by('-created_at')
    serializer_class = DiplomaSerializer
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter, DjangoFilterBackend]
    search_fields = ['title', 'description', 'institution__name']
    filterset_fields = ['institution', 'published', 'creator']
    ordering_fields = ['created_at', 'price']

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        if IsMasterAdmin().has_permission(self.request, self):
            return Diploma.objects.all().order_by('-created_at')
        if self.request.user.is_authenticated:
            return Diploma.objects.filter(
                Q(creator=self.request.user) | Q(published=True)
            ).order_by('-created_at')
        return Diploma.objects.filter(published=True).order_by('-created_at')

    def perform_create(self, serializer):
        title = serializer.validated_data.get('title', '')
        base_slug = slugify(title) or 'diploma'
        slug = base_slug
        i = 0
        while Diploma.objects.filter(slug=slug).exists():
            i += 1
            suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=4))
            slug = f"{base_slug}-{suffix}"
        serializer.save(creator=self.request.user, slug=slug)

    @action(detail=False, methods=['get'])
    def my_diplomas(self, request):
        diplomas = self.get_queryset().filter(creator=request.user)
        serializer = self.get_serializer(diplomas, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def enroll(self, request, pk=None):
        diploma = self.get_object()
        enrollment, created = DiplomaEnrollment.objects.get_or_create(
            user=request.user,
            diploma=diploma,
            defaults={'purchased': True, 'purchased_at': timezone.now()}
        )
        if not created:
            enrollment.purchased = True
            enrollment.purchased_at = timezone.now()
            enrollment.save()
        serializer = DiplomaEnrollmentSerializer(enrollment)
        return Response(serializer.data)

class DiplomaEnrollmentViewSet(viewsets.ModelViewSet):
    serializer_class = DiplomaEnrollmentSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        user = self.request.user
        if IsMasterAdmin().has_permission(self.request, self):
            return DiplomaEnrollment.objects.all().order_by('-purchased_at') # Added order_by
        return DiplomaEnrollment.objects.filter(
            Q(user=user) | Q(diploma__creator=user)
        ).order_by('-purchased_at') # Added order_by

    def perform_create(self, serializer):
        serializer.save(user=self.request.user)

    @action(detail=False, methods=['post'])
    def submit_enrollment_info(self, request):
        """Submit enrollment form data and send emails to institution and platform"""
        try:
            diploma_id = request.data.get('diploma_id')
            full_name = request.data.get('full_name', '').strip()
            phone = request.data.get('phone', '').strip()
            email = request.data.get('email', '').strip()
            academic_status = request.data.get('academic_status', '').strip()
            address = request.data.get('address', '').strip()
            
            # Validate required fields
            if not all([diploma_id, full_name, phone, email, academic_status]):
                return Response(
                    {'detail': 'Full name, phone, email, and academic status are required'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Get diploma
            try:
                diploma = Diploma.objects.get(id=diploma_id)
            except Diploma.DoesNotExist:
                return Response({'detail': 'Diploma not found'}, status=status.HTTP_404_NOT_FOUND)
            
            # Get institution and its portfolio
            institution = diploma.institution
            if not institution:
                return Response({'detail': 'Institution not found'}, status=status.HTTP_400_BAD_REQUEST)
            
            # Email styling
            style_container = "max-width:600px; margin:0 auto; font-family:Arial,sans-serif; background-color:#f9fafb; padding:20px;"
            style_header = "background:linear-gradient(135deg,#16a34a 0%,#fbbf24 100%); color:white; padding:20px; border-radius:8px 8px 0 0;"
            style_body = "background-color:white; padding:20px; border-radius:0 0 0 8px;"
            style_footer = "font-size:12px; color:#999; text-align:center; margin-top:20px;"
            
            # Format academic status display name
            academic_status_display = academic_status.replace('_', ' ').title()
            
            # ===== EMAIL 1: TO INSTITUTION =====
            institution_subject = f"New Enrollment Request - {diploma.title}"
            institution_html = f"""
            <div style="{style_container}">
                <div style="{style_header}"><h2 style="margin:0;">New Enrollment Request</h2></div>
                <div style="{style_body}">
                    <p><strong>You have received a new enrollment request for:</strong></p>
                    <h3 style="color:#16a34a; margin:10px 0;">{diploma.title}</h3>
                    <br>
                    <table style="width:100%; border-collapse:collapse;">
                        <tr style="background-color:#f0fdf4;">
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold; width:40%;">Student Name</td>
                            <td style="padding:10px; border:1px solid #ddd;">{full_name}</td>
                        </tr>
                        <tr>
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Email</td>
                            <td style="padding:10px; border:1px solid #ddd;"><a href="mailto:{email}">{email}</a></td>
                        </tr>
                        <tr style="background-color:#f0fdf4;">
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Phone</td>
                            <td style="padding:10px; border:1px solid #ddd;"><a href="tel:{phone}">{phone}</a></td>
                        </tr>
                        <tr>
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Academic Status</td>
                            <td style="padding:10px; border:1px solid #ddd;">{academic_status_display}</td>
                        </tr>
                        <tr style="background-color:#f0fdf4;">
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Location</td>
                            <td style="padding:10px; border:1px solid #ddd;">{address or 'Not provided'}</td>
                        </tr>
                    </table>
                    <br>
                    <div style="background-color:#fef3c7; padding:15px; border-left:4px solid #f59e0b; border-radius:4px;">
                        <strong>Action Required:</strong><br>
                        Please contact the student via email or phone to proceed with enrollment.
                    </div>
                    <br>
                    <p style="font-size:12px; color:#666;">This is an automated notification from LightHub Academy.</p>
                </div>
                <div style="{style_footer}">&copy; {timezone.now().year} LightHub Academy</div>
            </div>"""
            
            institution_plain = f"""
New Enrollment Request for: {diploma.title}

Student Information:
- Name: {full_name}
- Email: {email}
- Phone: {phone}
- Academic Status: {academic_status_display}
- Location: {address or 'Not provided'}

Please contact the student to proceed with enrollment.
"""
            
            # ===== EMAIL 2: TO PLATFORM ADMIN =====
            admin_subject = f"New Diploma Enrollment Request - {full_name} for {diploma.title}"
            admin_html = f"""
            <div style="{style_container}">
                <div style="{style_header}"><h2 style="margin:0;">New Diploma Enrollment Submission</h2></div>
                <div style="{style_body}">
                    <p><strong>New enrollment request submitted on LightHub Academy</strong></p>
                    <br>
                    <table style="width:100%; border-collapse:collapse;">
                        <tr style="background-color:#f0fdf4;">
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold; width:40%;">Program</td>
                            <td style="padding:10px; border:1px solid #ddd;">{diploma.title}</td>
                        </tr>
                        <tr>
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Institution</td>
                            <td style="padding:10px; border:1px solid #ddd;">{institution.name}</td>
                        </tr>
                        <tr style="background-color:#f0fdf4;">
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Student Name</td>
                            <td style="padding:10px; border:1px solid #ddd;">{full_name}</td>
                        </tr>
                        <tr>
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Email</td>
                            <td style="padding:10px; border:1px solid #ddd;"><a href="mailto:{email}">{email}</a></td>
                        </tr>
                        <tr style="background-color:#f0fdf4;">
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Phone</td>
                            <td style="padding:10px; border:1px solid #ddd;">{phone}</td>
                        </tr>
                        <tr>
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Academic Status</td>
                            <td style="padding:10px; border:1px solid #ddd;">{academic_status_display}</td>
                        </tr>
                        <tr style="background-color:#f0fdf4;">
                            <td style="padding:10px; border:1px solid #ddd; font-weight:bold;">Location</td>
                            <td style="padding:10px; border:1px solid #ddd;">{address or 'Not provided'}</td>
                        </tr>
                    </table>
                    <br>
                    <p style="font-size:12px; color:#666;">This is a platform notification - no action required unless manual intervention is needed.</p>
                </div>
                <div style="{style_footer}">&copy; {timezone.now().year} LightHub Academy Admin System</div>
            </div>"""
            
            admin_plain = f"""
Diploma Enrollment Notification

Program: {diploma.title}
Institution: {institution.name}
Student: {full_name}
Email: {email}
Phone: {phone}
Academic Status: {academic_status_display}
Location: {address or 'Not provided'}

Submitted at: {timezone.now().strftime('%Y-%m-%d %H:%M:%S')}
"""
            
            # ===== EMAIL 3: TO STUDENT =====
            student_subject = f"Enrollment Request Received - {diploma.title}"
            student_html = f"""
            <div style="{style_container}">
                <div style="{style_header}"><h2 style="margin:0;">Enrollment Request Received</h2></div>
                <div style="{style_body}">
                    <p>Dear <strong>{full_name}</strong>,</p>
                    <p>Thank you for your interest in the <strong>{diploma.title}</strong> program at <strong>{institution.name}</strong>.</p>
                    <br>
                    <div style="background-color:#f0fdf4; padding:15px; border-left:4px solid #16a34a; border-radius:4px;">
                        <p><strong>✓ Your enrollment information has been received</strong></p>
                        <p>We have successfully submitted your enrollment details to {institution.name}. The institution will contact you shortly at:</p>
                        <ul style="margin:10px 0;">
                            <li><strong>Email:</strong> {email}</li>
                            <li><strong>Phone:</strong> {phone}</li>
                        </ul>
                    </div>
                    <br>
                    <p><strong>Next Steps:</strong></p>
                    <ol style="line-height:1.8;">
                        <li>The institution will review your profile</li>
                        <li>They will contact you to confirm enrollment </li>
                        <li>You will receive enrollment confirmation details</li>
                        {f"<li>Complete payment if applicable</li>" if diploma.price > 0 else ""}
                    </ol>
                    <br>
                    <p>If you don't hear from the institution within 24-48 hours, please contact LightHub Academy support.</p>
                    <br>
                    <p>Best regards,<br><strong>The LightHub Academy Team</strong></p>
                </div>
                <div style="{style_footer}">&copy; {timezone.now().year} LightHub Academy. All rights reserved.<br><a href="https://lighthubacademy.org" style="color:#16a34a; text-decoration:none;">Visit Website</a></div>
            </div>"""
            
            student_plain = f"""
Enrollment Request Received

Dear {full_name},

Thank you for your interest in the {diploma.title} program at {institution.name}.

Your enrollment information has been received and submitted to the institution. They will contact you soon at:
- Email: {email}
- Phone: {phone}

Best regards,
The LightHub Academy Team
"""
            
            # Send emails
            try:
                # Send to institution
                if institution.email:
                    send_mail(
                        subject=institution_subject,
                        message=institution_plain,
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[institution.email],
                        html_message=institution_html,
                        fail_silently=False
                    )
                
                # Send to platform admin
                admin_email = getattr(settings, 'ADMIN_EMAIL', settings.DEFAULT_FROM_EMAIL)
                send_mail(
                    subject=admin_subject,
                    message=admin_plain,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[admin_email],
                    html_message=admin_html,
                    fail_silently=False
                )
                
                # Send confirmation to student
                send_mail(
                    subject=student_subject,
                    message=student_plain,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[email],
                    html_message=student_html,
                    fail_silently=True
                )
                
            except Exception as e:
                # Log error but don't fail - emails might not be critical
                print(f"Email sending error: {str(e)}")
            
            # For free diplomas, create enrollment immediately
            if diploma.price == 0:
                enrollment, created = DiplomaEnrollment.objects.get_or_create(
                    user=request.user,
                    diploma=diploma,
                    defaults={'purchased': True, 'purchased_at': timezone.now()}
                )
                if not created:
                    enrollment.purchased = True
                    enrollment.purchased_at = timezone.now()
                    enrollment.save()
                
                return Response(
                    {
                        'success': True,
                        'detail': 'Enrollment form submitted successfully. Free program access granted.',
                        'enrolled': True
                    },
                    status=status.HTTP_200_OK
                )
            
            # For paid diplomas, return success - user will proceed to payment
            return Response(
                {
                    'success': True,
                    'detail': 'Enrollment information submitted successfully. Proceed to payment.',
                    'enrolled': False
                },
                status=status.HTTP_200_OK
            )
            
        except Exception as e:
            print(f"Error in submit_enrollment_info: {str(e)}")
            return Response(
                {'detail': f'Error processing enrollment: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=True, methods=['post'])
    def purchase(self, request, pk=None):
        enrollment = self.get_object()
        if enrollment.purchased:
            return Response({'detail': 'Already purchased'}, status=status.HTTP_400_BAD_REQUEST)
        diploma = enrollment.diploma
        amount = float(diploma.price)
        if amount == 0:
            enrollment.purchased = True
            enrollment.purchased_at = timezone.now()
            enrollment.save()
            return Response({'detail': 'Enrollment completed (free program)', 'enrolled': True}, status=status.HTTP_200_OK)
        commission = getattr(settings, 'PLATFORM_COMMISSION', 0.05)
        platform_fee = float(amount) * float(commission)
        payment = Payment.objects.create(
            user=request.user,
            course=diploma, 
            amount=amount,
            platform_fee=platform_fee,
            status=Payment.PENDING,
            kind=Payment.KIND_COURSE,
        )
        fake_payment_url = f"https://pay.example.com/checkout/{payment.id}"
        return Response({'payment_url': fake_payment_url}, status=status.HTTP_200_OK)

class PortfolioViewSet(viewsets.ModelViewSet):
    queryset = Portfolio.objects.all().order_by('-created_at') # Added order_by default
    serializer_class = PortfolioSerializer
    permission_classes = [permissions.IsAuthenticatedOrReadOnly]

    def get_queryset(self):
        user = self.request.user
        
        if user and user.is_authenticated and (IsMasterAdmin().has_permission(self.request, self) or hasattr(user, 'role')):
            # Authenticated admin sees all
            if IsMasterAdmin().has_permission(self.request, self):
                return Portfolio.objects.all().order_by('-created_at')
            # Authenticated institution owner sees their own
            return Portfolio.objects.filter(institution__owner=user).order_by('-created_at')
        
        # Unauthenticated users see only published portfolios
        return Portfolio.objects.filter(published=True).order_by('-created_at')

    def perform_update(self, serializer):
        """Log incoming data before saving"""
        import logging
        logger = logging.getLogger(__name__)
        logger.info(f"Portfolio Update - Description preview: {serializer.validated_data.get('description', '')[:100]}")
        logger.info(f"Portfolio Update - Overview preview: {serializer.validated_data.get('overview', '')[:100]}")
        serializer.save()

    def perform_create(self, serializer):
        """Log incoming data before saving"""
        import logging
        logger = logging.getLogger(__name__)
        logger.info(f"Portfolio Create - Description preview: {serializer.validated_data.get('description', '')[:100]}")
        logger.info(f"Portfolio Create - Overview preview: {serializer.validated_data.get('overview', '')[:100]}")
        serializer.save()

    @action(detail=False, methods=['get'], permission_classes=[AllowAny])
    def by_token(self, request):
        token = request.query_params.get('token')
        if not token:
            return Response({'detail': 'Token required'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            portfolio = Portfolio.objects.get(public_token=token, published=True)
            import logging
            logger = logging.getLogger(__name__)
            logger.info(f"Public Portfolio Fetch - Description preview: {portfolio.description[:100]}")
            logger.info(f"Public Portfolio Fetch - Overview preview: {portfolio.overview[:100]}")
            serializer = self.get_serializer(portfolio)
            return Response(serializer.data)
        except Portfolio.DoesNotExist:
            return Response({'detail': 'Portfolio not found'}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=True, methods=['post'])
    def publish(self, request, pk=None):
        portfolio = self.get_object()
        if portfolio.institution.owner != request.user and not IsMasterAdmin().has_permission(request, self):
            return Response({'detail': 'Permission denied'}, status=status.HTTP_403_FORBIDDEN)
        portfolio.published = True
        portfolio.save()
        serializer = self.get_serializer(portfolio)
        return Response(serializer.data)

    @action(detail=True, methods=['post'])
    def unpublish(self, request, pk=None):
        portfolio = self.get_object()
        if portfolio.institution.owner != request.user and not IsMasterAdmin().has_permission(request, self):
            return Response({'detail': 'Permission denied'}, status=status.HTTP_403_FORBIDDEN)
        portfolio.published = False
        portfolio.save()
        serializer = self.get_serializer(portfolio)
        return Response(serializer.data)

class PortfolioGalleryItemViewSet(viewsets.ModelViewSet):
    serializer_class = PortfolioGalleryItemSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        portfolio_id = self.request.query_params.get('portfolio')
        if portfolio_id:
            return PortfolioGalleryItem.objects.filter(portfolio_id=portfolio_id).order_by('order')
        return PortfolioGalleryItem.objects.all().order_by('order')

class SignatureView(APIView):
    def get(self, request):
        signature_path = os.path.join(settings.BASE_DIR, 'signature.png')
        if os.path.exists(signature_path):
            return FileResponse(open(signature_path, 'rb'), content_type='image/png', as_attachment=False)
        else:
            return Response({'detail': 'Signature image not found'}, status=status.HTTP_404_NOT_FOUND)


class AdminSignatureView(APIView):
    """
    GET: return JSON metadata for platform signature (signer_name, signature_url)
    POST: upload multipart 'file' to overwrite backend/signature.png and/or update signer_name
    """
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request):
        meta_path = os.path.join(settings.BASE_DIR, 'signature_meta.json')
        signer_name = None
        if os.path.exists(meta_path):
            try:
                import json
                with open(meta_path, 'r', encoding='utf-8') as f:
                    meta = json.load(f)
                    signer_name = meta.get('signer_name')
            except Exception:
                signer_name = None
        return Response({'signer_name': signer_name, 'signature_url': request.build_absolute_uri('/api/signature/')})

    def post(self, request):
        # Only staff can modify platform signature
        if not request.user or not request.user.is_staff:
            return Response({'detail': 'Permission denied'}, status=status.HTTP_403_FORBIDDEN)

        # Handle optional signer_name
        signer_name = request.data.get('signer_name')

        # Handle file upload
        upload = request.FILES.get('file')
        written = False
        if upload:
            try:
                signature_path = os.path.join(settings.BASE_DIR, 'signature.png')
                with open(signature_path, 'wb') as out:
                    for chunk in upload.chunks():
                        out.write(chunk)
                written = True
            except Exception as e:
                return Response({'detail': f'Failed to write signature file: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # Save metadata
        if signer_name is not None:
            try:
                import json
                meta_path = os.path.join(settings.BASE_DIR, 'signature_meta.json')
                with open(meta_path, 'w', encoding='utf-8') as f:
                    json.dump({'signer_name': signer_name}, f)
            except Exception as e:
                return Response({'detail': f'Failed to write meta file: {str(e)}'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({'written': written, 'signer_name': signer_name})

class LogoView(APIView):
    def get(self, request):
        logo_path = os.path.join(settings.BASE_DIR, 'labanonlogo.png')
        if os.path.exists(logo_path):
            return FileResponse(open(logo_path, 'rb'), content_type='image/png', as_attachment=False)
        else:
            return Response({'detail': 'Logo image not found'}, status=status.HTTP_404_NOT_FOUND)

class CertificateViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = CertificateSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.OrderingFilter, filters.SearchFilter]
    search_fields = ['course__title', 'certificate_id']
    ordering_fields = ['created_at', 'issue_date', 'completion_date']
    ordering = ['-created_at']

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            return Certificate.objects.all().order_by('-created_at')
        return Certificate.objects.filter(user=user).order_by('-created_at')

    @action(detail=False, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def create_certificate(self, request):
        course_id = request.data.get('course_id')
        completion_date = request.data.get('completion_date')
        if not course_id:
            return Response({'detail': 'course_id is required'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            course = Course.objects.get(id=course_id)
        except Course.DoesNotExist:
            return Response({'detail': 'Course not found'}, status=status.HTTP_404_NOT_FOUND)
        try:
            enrollment = Enrollment.objects.get(user=request.user, course=course, purchased=True)
        except Enrollment.DoesNotExist:
            return Response({'detail': 'You are not enrolled in this course or have not purchased it'}, status=status.HTTP_403_FORBIDDEN)
        
        certificate, created = Certificate.objects.get_or_create(
            user=request.user,
            course=course,
            enrollment=enrollment,
            defaults={
                'certificate_id': self._generate_certificate_id(),
                'completion_date': completion_date if completion_date else timezone.now().date()
            }
        )

        # Check if this sub-course belongs to any published umbrella Series
        series_certificates_created = []
        parent_series_items = SeriesItem.objects.filter(course=course, series__published=True)
        for s_item in parent_series_items:
            series_course = s_item.series
            sub_course_ids = list(series_course.series_items.values_list('course_id', flat=True))
            if sub_course_ids:
                user_cert_course_ids = set(Certificate.objects.filter(user=request.user, course_id__in=sub_course_ids).values_list('course_id', flat=True))
                if set(sub_course_ids).issubset(user_cert_course_ids):
                    series_cert, s_created = Certificate.objects.get_or_create(
                        user=request.user,
                        course=series_course,
                        defaults={
                            'certificate_id': self._generate_certificate_id(),
                            'completion_date': completion_date if completion_date else timezone.now().date()
                        }
                    )
                    if s_created:
                        series_certificates_created.append(CertificateSerializer(series_cert, context={'request': request}).data)

        serializer = self.get_serializer(certificate)
        res_data = serializer.data
        if series_certificates_created:
            res_data['series_certificates_created'] = series_certificates_created

        return Response(res_data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def mark_downloaded(self, request, pk=None):
        certificate = self.get_object()
        if certificate.user != request.user and not request.user.is_staff:
            return Response({'detail': 'Permission denied'}, status=status.HTTP_403_FORBIDDEN)
        certificate.mark_downloaded()
        serializer = self.get_serializer(certificate)
        return Response(serializer.data)

    @staticmethod
    def _generate_certificate_id():
        timestamp = timezone.now().strftime('%Y%m%d%H%M%S')
        random_suffix = ''.join(random.choices(string.ascii_uppercase + string.digits, k=6))
        return f"CERT-{timestamp}-{random_suffix}"

class TutorApplicationView(APIView):
    permission_classes = [AllowAny]
    def post(self, request):
        data = request.data
        full_name = data.get('fullName')
        email = data.get('email')
        phone = data.get('whatsappNumber')
        country = data.get('country')
        subject = data.get('subject')
        level = data.get('academicLevel', 'N/A')
        address = data.get('address')
        info = data.get('additionalInfo', 'N/A')

        if not all([full_name, email, phone, country, subject, address]):
             return Response({'detail': 'Please fill in all required fields.'}, status=status.HTTP_400_BAD_REQUEST)

        style_container = "font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 0; border: 1px solid #e0e0e0; border-radius: 8px; overflow: hidden;"
        style_header = "background-color: #16a34a; padding: 20px; text-align: center; color: white;"
        style_body = "padding: 20px; color: #333; line-height: 1.6;"
        style_footer = "background-color: #f9fafb; padding: 15px; text-align: center; font-size: 12px; color: #6b7280; border-top: 1px solid #e0e0e0;"
        style_table = "width: 100%; border-collapse: collapse; margin-top: 10px;"
        style_th = "text-align: left; padding: 8px; background-color: #f3f4f6; border-bottom: 1px solid #e5e7eb; font-weight: bold; width: 35%;"
        style_td = "padding: 8px; border-bottom: 1px solid #e5e7eb;"

        admin_subject = f"New Tutor Request: {subject} - {full_name}"
        admin_html_message = f"""
        <div style="{style_container}">
            <div style="{style_header}"><h2 style="margin:0;">New Tutor Request</h2></div>
            <div style="{style_body}">
                <p><strong>You have received a new application.</strong></p>
                <table style="{style_table}">
                    <tr><td style="{style_th}">Applicant Name</td><td style="{style_td}">{full_name}</td></tr>
                    <tr><td style="{style_th}">Email</td><td style="{style_td}"><a href="mailto:{email}" style="color:#16a34a;">{email}</a></td></tr>
                    <tr><td style="{style_th}">WhatsApp</td><td style="{style_td}">{phone}</td></tr>
                    <tr><td style="{style_th}">Level/Class</td><td style="{style_td}">{level}</td></tr>
                    <tr><td style="{style_th}">Subject</td><td style="{style_td}">{subject}</td></tr>
                    <tr><td style="{style_th}">Country</td><td style="{style_td}">{country}</td></tr>
                    <tr><td style="{style_th}">Address</td><td style="{style_td}">{address}</td></tr>
                </table>
                <br>
                <div style="background-color: #f0fdf4; padding: 15px; border-left: 4px solid #16a34a; border-radius: 4px;"><strong>Additional Info:</strong><br>{info}</div>
                <br><p>Please contact the applicant via WhatsApp or Email to proceed.</p>
            </div>
            <div style="{style_footer}">&copy; {timezone.now().year} LightHub Academy Admin System</div>
        </div>"""
        
        admin_plain_message = f"New Tutor Request Received.\nName: {full_name}\nEmail: {email}\nPhone: {phone}\nLevel: {level}\nSubject: {subject}\nLocation: {country}, {address}\nAdditional Info: {info}"
        
        user_subject = "Request Received - LightHub Academy"
        user_html_message = f"""
        <div style="{style_container}">
            <div style="{style_header}"><h2 style="margin:0;">Request Received</h2></div>
            <div style="{style_body}">
                <p>Dear <strong>{full_name}</strong>,</p>
                <p>Thank you for choosing <strong>LightHub Academy</strong>.</p>
                <p>We have successfully received your request for a private tutor in <strong>{subject}</strong>.</p>
                <p>Our team is currently reviewing your details to match you with the best available expert. We will reach out to you shortly via <strong>WhatsApp</strong> or <strong>Email</strong> to finalize the arrangements.</p>
                <br><p>Best regards,<br><strong>The LightHub Academy Team</strong></p>
            </div>
            <div style="{style_footer}">&copy; {timezone.now().year} LightHub Academy. All rights reserved.<br><a href="https://lebanonacademy.ng" style="color: #16a34a; text-decoration: none;">Visit Website</a></div>
        </div>"""
        user_plain_message = f"Dear {full_name},\nThank you for choosing LightHub Academy. We have received your request for a tutor in {subject}.\nWe will contact you shortly via WhatsApp or Email.\nBest regards,\nThe LightHub Academy Team"

        try:
            admin_email = getattr(settings, 'ADMIN_EMAIL', settings.DEFAULT_FROM_EMAIL)
            send_mail(subject=admin_subject, message=admin_plain_message, from_email=settings.DEFAULT_FROM_EMAIL, recipient_list=[admin_email], fail_silently=False, html_message=admin_html_message)
            send_mail(subject=user_subject, message=user_plain_message, from_email=settings.DEFAULT_FROM_EMAIL, recipient_list=[email], fail_silently=True, html_message=user_html_message)
            return Response({'detail': 'Application submitted successfully'}, status=status.HTTP_200_OK)
        except Exception as e:
            print(f"Email sending error: {str(e)}")
            return Response({'detail': 'Application received, but failed to send notification emails. We will contact you.'}, status=status.HTTP_200_OK)


class TutorsLeaderboardView(APIView):
    """Get tutors leaderboard based on VERIFIED course sales, enrollments, and performance, with drill-down support by tutor_id.
    Strictly excludes failed or pending payment transactions from revenue and sales metrics."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from django.db.models import Count, Avg, Sum, Q
        from django.contrib.auth import get_user_model
        from courses.models import Course, Payment, Enrollment, Review
        User = get_user_model()

        tutor_id = request.query_params.get('tutor_id')
        limit = int(request.query_params.get('limit', 50))

        # Single Tutor Drill-Down Report
        if tutor_id:
            try:
                tutor = User.objects.get(pk=tutor_id, role='tutor')
            except User.DoesNotExist:
                return Response({'detail': 'Tutor not found'}, status=status.HTTP_404_NOT_FOUND)

            courses = Course.objects.filter(creator=tutor)

            # Revenue strictly from successful payments only (failed transactions excluded)
            total_revenue = float(Payment.objects.filter(
                course__in=courses,
                status=Payment.SUCCESS
            ).aggregate(total=Sum('amount'))['total'] or 0)

            courses_data = []
            paid_course_students = set()
            free_course_students = set()

            for c in courses:
                is_free = (c.price or 0) <= 0
                if is_free:
                    enrollments_count = c.enrollments.count()
                    course_rev = 0.0
                    free_course_students.update(c.enrollments.values_list('user', flat=True))
                else:
                    # Only count verified purchases (purchased=True)
                    enrollments_count = c.enrollments.filter(purchased=True).count()
                    course_rev = float(Payment.objects.filter(
                        course=c,
                        status=Payment.SUCCESS
                    ).aggregate(total=Sum('amount'))['total'] or 0)
                    paid_course_students.update(
                        c.enrollments.filter(purchased=True).values_list('user', flat=True)
                    )

                avg_c_rating = c.reviews.aggregate(avg=Avg('rating'))['avg']

                courses_data.append({
                    'id': c.id,
                    'title': c.title,
                    'category': getattr(c.category, 'name', '') if hasattr(c, 'category') and c.category else '',
                    'price': float(c.price or 0),
                    'enrollments_count': enrollments_count,
                    'rating': round(float(avg_c_rating or 5.0), 1) if avg_c_rating else 5.0,
                    'status': getattr(c, 'status', 'published'),
                    'revenue': course_rev
                })

            total_students_taught = len(paid_course_students.union(free_course_students))

            # Calculate rank among all tutors based on successful revenue, then verified sales
            all_tutors = User.objects.filter(role='tutor')
            tutor_scores = []
            for t in all_tutors:
                t_rev = float(Payment.objects.filter(
                    course__creator=t,
                    status=Payment.SUCCESS
                ).aggregate(total=Sum('amount'))['total'] or 0)
                t_sales = Enrollment.objects.filter(
                    course__creator=t,
                    course__price__gt=0,
                    purchased=True
                ).count()
                tutor_scores.append((t.id, t_rev, t_sales))

            tutor_scores.sort(key=lambda x: (x[1], x[2]), reverse=True)
            tutor_rank = None
            for idx, (tid, _, _) in enumerate(tutor_scores, 1):
                if tid == tutor.id:
                    tutor_rank = idx
                    break

            avg_rating = Review.objects.filter(course__creator=tutor).aggregate(avg=Avg('rating'))['avg']
            full_name = f"{tutor.first_name} {tutor.last_name}".strip() or tutor.username

            return Response({
                'tutor_id': tutor.id,
                'name': full_name,
                'username': tutor.username,
                'email': tutor.email,
                'rank': tutor_rank,
                'total_tutors_ranked': len(tutor_scores),
                'total_courses': courses.count(),
                'total_students_taught': total_students_taught,
                'total_revenue': total_revenue,
                'average_rating': round(float(avg_rating or 5.0), 1) if avg_rating else 5.0,
                'metrics': {
                    'total_courses': courses.count(),
                    'total_students_taught': total_students_taught,
                    'total_revenue': total_revenue,
                    'average_rating': round(float(avg_rating or 5.0), 1) if avg_rating else 5.0,
                },
                'courses': courses_data
            })

        # Global Tutors Leaderboard (Strictly successful payments and verified enrollments only)
        all_tutors = User.objects.filter(role='tutor')

        leaderboard_data = []
        for tutor in all_tutors:
            t_courses = tutor.courses.all()
            courses_count = t_courses.count()
            if courses_count == 0:
                continue

            rev = float(Payment.objects.filter(
                course__in=t_courses,
                status=Payment.SUCCESS
            ).aggregate(total=Sum('amount'))['total'] or 0)

            paid_students = set(Enrollment.objects.filter(
                course__in=t_courses.filter(price__gt=0),
                purchased=True
            ).values_list('user', flat=True))

            free_students = set(Enrollment.objects.filter(
                course__in=t_courses.filter(Q(price__isnull=True) | Q(price=0))
            ).values_list('user', flat=True))

            students_taught = len(paid_students.union(free_students))
            sales_count = len(paid_students)

            avg_rating = Review.objects.filter(course__in=t_courses).aggregate(avg=Avg('rating'))['avg']
            full_name = f"{tutor.first_name} {tutor.last_name}".strip() or tutor.username

            leaderboard_data.append({
                'id': tutor.id,
                'username': tutor.username,
                'name': full_name,
                'email': tutor.email,
                'sales': sales_count,
                'students_taught': students_taught,
                'courses_created': courses_count,
                'total_revenue': rev,
                'rating': round(float(avg_rating or 5.0), 1) if avg_rating else 5.0,
                'avatar_initial': full_name[0].upper() if full_name else 'T'
            })

        leaderboard_data.sort(key=lambda x: (x['total_revenue'], x['sales'], x['rating']), reverse=True)
        for idx, item in enumerate(leaderboard_data, 1):
            item['rank'] = idx

        return Response(leaderboard_data[:limit])


class GospelVideoViewSet(viewsets.ModelViewSet):
    """Manage gospel videos - only Master Admin can create/edit/delete"""
    queryset = GospelVideo.objects.all()
    serializer_class = GospelVideoSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_permissions(self):
        """Only master admin can create/update/delete; all authenticated users can view"""
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsMasterAdmin()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        return GospelVideo.objects.all().order_by('-updated_at')

    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def current(self, request):
        """Get the currently active gospel video"""
        gospel = GospelVideo.get_active()
        if gospel:
            serializer = self.get_serializer(gospel)
            return Response(serializer.data)
        return Response(None)


# ========== MODULE QUIZ VIEWSETS (DISTINCT FROM CBT) ==========

class ModuleQuizViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing module quizzes.
    
    - Tutors/admins can create and edit quizzes.
    - Students can view quiz questions and submit answers.
    - This is SEPARATE from CBT exams.
    """
    queryset = ModuleQuiz.objects.all()
    serializer_class = ModuleQuizSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_queryset(self):
        # Filter quizzes by course
        course_id = self.request.query_params.get('course_id')
        if course_id:
            return ModuleQuiz.objects.filter(module__course_id=course_id)
        return ModuleQuiz.objects.all()
    
    def create(self, request, *args, **kwargs):
        """Tutors/admins create a quiz for a module."""
        # Check permission: user must be creator of the course or admin
        module_id = request.data.get('module')
        try:
            module = Module.objects.get(id=module_id)
            course = module.course
            if course.creator != request.user and not request.user.is_staff:
                return Response({'detail': 'Not authorized'}, status=status.HTTP_403_FORBIDDEN)
        except Module.DoesNotExist:
            return Response({'detail': 'Module not found'}, status=status.HTTP_404_NOT_FOUND)
        # If a quiz already exists for this module, update it instead of creating duplicate
        existing = ModuleQuiz.objects.filter(module=module).first()
        if existing:
            serializer = self.get_serializer(existing, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data, status=status.HTTP_200_OK)

        return super().create(request, *args, **kwargs)
    
    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAuthenticated])
    def submit_answers(self, request, pk=None):
        """
        Student submits quiz answers.
        POST body: { "answers": [{"question_id": int, "option_id": int}, ...] }
        """
        quiz = self.get_object()
        user = request.user
        serializer = ModuleQuizAttemptSubmitSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        
        answers_data = serializer.validated_data['answers']
        
        # Create or update attempt
        attempt, created = ModuleQuizAttempt.objects.get_or_create(
            user=user, quiz=quiz,
            defaults={'total_points': quiz.calculate_total_points()}
        )
        
        # Clear previous answers if retaking
        if not created:
            attempt.answers.all().delete()
        
        # Process answers
        earned_points = 0
        for answer_data in answers_data:
            question_id = answer_data.get('question_id')
            option_id = answer_data.get('option_id')
            
            try:
                question = QuizQuestion.objects.get(id=question_id, quiz=quiz)
                option = QuizOption.objects.get(id=option_id, question=question)
                is_correct = option.is_correct
                points = question.points if is_correct else 0
                earned_points += points
                
                QuizAnswer.objects.create(
                    attempt=attempt,
                    question=question,
                    selected_option=option,
                    is_correct=is_correct,
                    points_earned=points
                )
            except (QuizQuestion.DoesNotExist, QuizOption.DoesNotExist):
                return Response({'detail': 'Invalid question or option'}, status=status.HTTP_400_BAD_REQUEST)
        
        # Calculate score as percentage
        total_points = attempt.total_points or 1  # Avoid division by zero
        score_percentage = round((earned_points / total_points) * 100, 2)
        passed = score_percentage >= quiz.passing_score
        
        attempt.submitted_at = timezone.now()
        attempt.score = score_percentage
        attempt.earned_points = earned_points
        attempt.passed = passed
        attempt.save()
        
        attempt_serializer = ModuleQuizAttemptSerializer(attempt)
        return Response(attempt_serializer.data, status=status.HTTP_201_CREATED)
    
    @action(detail=True, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def my_attempt(self, request, pk=None):
        """Get current user's attempt at this quiz."""
        quiz = self.get_object()
        try:
            attempt = ModuleQuizAttempt.objects.get(user=request.user, quiz=quiz)
            serializer = ModuleQuizAttemptSerializer(attempt)
            return Response(serializer.data)
        except ModuleQuizAttempt.DoesNotExist:
            return Response({'detail': 'No attempt found'}, status=status.HTTP_404_NOT_FOUND)


class QuizQuestionViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing quiz questions within a module quiz.
    """
    queryset = QuizQuestion.objects.all()
    serializer_class = QuizQuestionSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_queryset(self):
        quiz_id = self.request.query_params.get('quiz_id')
        if quiz_id:
            return QuizQuestion.objects.filter(quiz_id=quiz_id).order_by('order')
        return QuizQuestion.objects.all()
    
    def create(self, request, *args, **kwargs):
        """Only course creators/admins can add questions."""
        quiz_id = request.data.get('quiz')
        try:
            quiz = ModuleQuiz.objects.get(id=quiz_id)
            course = quiz.module.course
            if course.creator != request.user and not request.user.is_staff:
                return Response({'detail': 'Not authorized'}, status=status.HTTP_403_FORBIDDEN)
        except ModuleQuiz.DoesNotExist:
            return Response({'detail': 'Quiz not found'}, status=status.HTTP_404_NOT_FOUND)
        
        return super().create(request, *args, **kwargs)


class QuizOptionViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing quiz options (answer choices).
    """
    queryset = QuizOption.objects.all()
    serializer_class = QuizOptionSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_queryset(self):
        question_id = self.request.query_params.get('question_id')
        if question_id:
            return QuizOption.objects.filter(question_id=question_id).order_by('order')
        return QuizOption.objects.all()


class ModuleQuizAttemptViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for viewing quiz attempts (read-only for students to see results).
    Submission happens via the submit_answers action on ModuleQuizViewSet.
    """
    queryset = ModuleQuizAttempt.objects.all()
    serializer_class = ModuleQuizAttemptSerializer
    permission_classes = [permissions.IsAuthenticated]
    
    def get_queryset(self):
        # Students see only their own attempts
        if not self.request.user.is_staff:
            return ModuleQuizAttempt.objects.filter(user=self.request.user)
        return ModuleQuizAttempt.objects.all()


class LegalDocumentViewSet(viewsets.ModelViewSet):
    """
    API ViewSet for managing legal/agreement documents.
    
    - Master admins can create, update, and delete documents
    - All authenticated users can view and download active documents
    - Document types: terms_of_service, creator_agreement, data_privacy, 
      intellectual_property, payment_terms, code_of_conduct, other
    - Supports versioning and activation/deactivation of document versions
    """
    queryset = LegalDocument.objects.filter(is_active=True).order_by('-updated_at')
    serializer_class = LegalDocumentSerializer
    permission_classes = [permissions.IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter, DjangoFilterBackend]
    search_fields = ['title', 'description', 'document_type']
    filterset_fields = ['document_type', 'is_active']
    ordering_fields = ['created_at', 'updated_at', 'title']
    ordering = ['-updated_at']
    
    def get_permissions(self):
        """
        Permission strategy:
        - create/update/destroy: Only MasterAdmin
        - list/retrieve/download: All authenticated users
        """
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsMasterAdmin()]
        return [permissions.IsAuthenticated()]
    
    def get_queryset(self):
        """
        Get documents based on user role and recipient type.
        
        - Master admins: see all documents (active and inactive)
        - Tutors: see documents where recipient_type='all' OR user is in tutor_recipients
        - Institution users: see documents where recipient_type='all' OR institution is in institution_recipients
        - Other users: see only documents with recipient_type='all'
        """
        if IsMasterAdmin().has_permission(self.request, self):
            return LegalDocument.objects.all().order_by('-updated_at')
        
        user = self.request.user
        
        # Start with active documents
        qs = LegalDocument.objects.filter(is_active=True)
        
        # Get documents for all users
        all_user_docs = qs.filter(recipient_type='all')
        
        # Get specific documents for this user
        specific_docs = qs.filter(recipient_type='specific')
        
        # Check if user is a tutor (check role field first, then tutor_profile/groups as fallback)
        if user.role == 'tutor' or hasattr(user, 'tutor_profile') or user.groups.filter(name='Tutors').exists():
            # User is a tutor - get docs where they're in tutor_recipients
            tutor_docs = specific_docs.filter(tutor_recipients=user)
            return (all_user_docs | tutor_docs).distinct().order_by('-updated_at')
        
        # Check if user is an institution owner (check role field first, then owned_institutions as fallback)
        is_institution = user.role == 'institution'
        if not is_institution:
            try:
                is_institution = user.owned_institutions.exists()
            except:
                is_institution = False
        
        if is_institution:
            try:
                institution = user.owned_institutions.first()
                if institution:
                    # User owns an institution - get docs where their institution is in recipients
                    inst_docs = specific_docs.filter(institution_recipients=institution)
                    return (all_user_docs | inst_docs).distinct().order_by('-updated_at')
            except:
                pass
        
        # Default: only show all-user documents
        return all_user_docs.order_by('-updated_at')
    
    def perform_create(self, serializer):
        """Set the updated_by field and create notifications for specific recipients."""
        instance = serializer.save(updated_by=self.request.user)
        self._create_notifications_for_document(instance)
    
    def perform_update(self, serializer):
        """Set the updated_by field and create/update notifications for specific recipients."""
        instance = serializer.save(updated_by=self.request.user)
        self._create_notifications_for_document(instance)
    
    def _create_notifications_for_document(self, document):
        """
        Create notification messages when a document is sent to specific recipients.
        """
        if document.recipient_type != 'specific':
            return
        
        from django.utils import timezone
        
        # Create messages for tutor recipients
        for tutor in document.tutor_recipients.all():
            Message.objects.get_or_create(
                sender=self.request.user,
                recipient=tutor,
                subject=f"New Document: {document.title}",
                defaults={
                    'message': f"You have been assigned a new document: {document.title}\n\nType: {document.get_document_type_display()}\nVersion: {document.version}\n\nPlease review it on your compliance page.",
                    'message_type': 'support',
                }
            )
        
        # Create messages for institution owner (recipient) 
        for institution in document.institution_recipients.all():
            if institution.owner:
                Message.objects.get_or_create(
                    sender=self.request.user,
                    recipient=institution.owner,
                    subject=f"New Document for {institution.name}: {document.title}",
                    defaults={
                        'message': f"{institution.name} has been assigned a new document: {document.title}\n\nType: {document.get_document_type_display()}\nVersion: {document.version}\n\nPlease review it on your compliance page.",
                        'message_type': 'support',
                    }
                )
    
    @action(detail=True, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def download(self, request, pk=None):
        """
        Download the document file.
        
        Returns the document file with proper headers for download.
        The user will be prompted to save the file to their device.
        """
        document = self.get_object()
        
        if not document.document_file:
            return Response(
                {'detail': 'Document file not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        try:
            # If the document_file is a URL, redirect to it
            if document.document_file.startswith('http'):
                return Response(
                    {'url': document.document_file},
                    status=status.HTTP_200_OK
                )
            
            # Try to serve the file from storage
            if hasattr(document.document_file, 'open'):
                file_response = FileResponse(
                    document.document_file.open('rb'),
                    content_type='application/octet-stream'
                )
                filename = document.document_file.name.split('/')[-1] or f"{document.title}.pdf"
                file_response['Content-Disposition'] = f'attachment; filename="{filename}"'
                return file_response
            
            # If it's a path, try to open it
            from django.conf import settings
            file_path = str(document.document_file)
            if not file_path.startswith('/'):
                file_path = f"{settings.MEDIA_ROOT}/{file_path}"
            
            with open(file_path, 'rb') as f:
                file_response = FileResponse(
                    f,
                    content_type='application/octet-stream'
                )
                filename = document.title.replace(' ', '_')
                file_response['Content-Disposition'] = f'attachment; filename="{filename}.pdf"'
                return file_response
                
        except FileNotFoundError:
            return Response(
                {'detail': 'Document file not accessible'},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {'detail': f'Error downloading document: {str(e)}'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    
    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def by_type(self, request):
        """
        Get all documents grouped by type.
        
        Returns documents organized by their document_type for easy categorization.
        """
        document_type = request.query_params.get('type')
        
        if document_type:
            documents = self.get_queryset().filter(document_type=document_type)
        else:
            documents = self.get_queryset()
        
        serializer = self.get_serializer(documents, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'], permission_classes=[IsMasterAdmin])
    def set_active(self, request, pk=None):
        """
        Activate or deactivate a document version.
        
        Only one version per document_type should be active at a time.
        When activating a new version, previous versions are automatically deactivated.
        """
        document = self.get_object()
        
        # When setting this document as active, deactivate others with same type
        if not document.is_active:
            LegalDocument.objects.filter(
                document_type=document.document_type,
                is_active=True
            ).exclude(id=document.id).update(is_active=False)
        
        document.is_active = True
        document.save()
        
        serializer = self.get_serializer(document)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'], permission_classes=[permissions.IsAuthenticated])
    def latest(self, request):
        """
        Get the latest version of each document type.
        
        Useful for fetching the current active agreements without needing to know all versions.
        """
        from django.db.models import Max
        
        latest_ids = LegalDocument.objects.filter(
            is_active=True
        ).values('document_type').annotate(
            max_id=Max('id')
        ).values_list('max_id', flat=True)
        
        documents = self.get_queryset().filter(id__in=latest_ids)
        serializer = self.get_serializer(documents, many=True)
        return Response(serializer.data)
