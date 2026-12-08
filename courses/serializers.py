# backend/courses/serializers.py
from rest_framework import serializers
from django.conf import settings
from django.db.models import Avg, Sum 
from django.core.files.storage import default_storage
import re
import uuid
import os

from .models import (
    Institution, Course, Module, Lesson, Enrollment, Payment, 
    CartItem, Diploma, DiplomaEnrollment, Portfolio, 
    PortfolioGalleryItem, Certificate, Review, GospelVideo,
    ModuleQuiz, QuizQuestion, QuizOption, ModuleQuizAttempt, QuizAnswer,
    VerificationDocument, TutorVerificationDocument, LegalDocument, ComplianceSubmission,
    SeriesItem
)

from .models import Visit

class InstitutionSerializer(serializers.ModelSerializer):
    owner_username = serializers.CharField(source='owner.username', read_only=True)
    courses_count = serializers.SerializerMethodField()
    # Read-only computed fields that return absolute URLs
    logo_image = serializers.SerializerMethodField()
    signature_image = serializers.SerializerMethodField()
    # Write-only fields to accept raw URLs during PATCH/PUT
    logo_image_input = serializers.CharField(
        write_only=True, required=False, allow_blank=True, source='logo_image'
    )
    signature_image_input = serializers.CharField(
        write_only=True, required=False, allow_blank=True, source='signature_image'
    )

    class Meta:
        model = Institution
        fields = [
            'id', 'owner_username', 'name', 'description', 'is_active', 
            'courses_count', 'created_at', 'signer_name', 'signer_position',
            'signature_image', 'logo_image',
            'signature_image_input', 'logo_image_input',
        ]
        read_only_fields = [
            'id', 'owner_username', 'courses_count', 'created_at'
        ]

    def get_courses_count(self, obj):
        return obj.courses.count()

    def _get_absolute_url(self, raw: str) -> str:
        """Helper to convert relative media paths to absolute URLs"""
        raw = (raw or '').strip()
        if not raw:
            return ''
        if raw.startswith('http://') or raw.startswith('https://'):
            return raw
        media_prefix = getattr(settings, 'MEDIA_URL', '/media/').rstrip('/')
        site = getattr(settings, 'SITE_URL', '').rstrip('/')
        raw = re.sub(r'(^/+)', '/', raw)
        if not raw.startswith(media_prefix):
            raw = f"{media_prefix}/{raw.lstrip('/')}"
        if site:
            return f"{site}{raw}"
        request = self.context.get('request')
        if request is not None:
            return request.build_absolute_uri(raw)
        return raw

    def get_logo_image(self, obj):
        return self._get_absolute_url(obj.logo_image or '')

    def get_signature_image(self, obj):
        return self._get_absolute_url(obj.signature_image or '')


class LessonSerializer(serializers.ModelSerializer):
    module = serializers.PrimaryKeyRelatedField(queryset=Module.objects.all(), required=False)
    video_s3_url = serializers.SerializerMethodField(read_only=True)
    video_s3_status = serializers.CharField(source='video_s3.status', read_only=True, allow_null=True)

    class Meta:
        model = Lesson
        fields = [
            'id', 'module', 'title', 'content', 'video', 'video_s3', 
            'video_s3_url', 'video_s3_status', 'youtube_url', 'duration_minutes', 'order'
        ]
    
    def get_video_s3_url(self, obj):
        if obj.video_s3 and obj.video_s3.status == 'ready':
            return obj.video_s3.cloudfront_url
        return None


class ModuleSerializer(serializers.ModelSerializer):
    lessons = LessonSerializer(many=True, read_only=True)
    quiz = serializers.SerializerMethodField()

    class Meta:
        model = Module
        fields = ['id', 'course', 'title', 'order', 'lessons', 'quiz']

    def get_quiz(self, obj):
        try:
            quiz = getattr(obj, 'quiz', None)
            if not quiz:
                return None
            # ModuleQuizSerializer is defined later in this module; at runtime it will be available
            return ModuleQuizSerializer(quiz, context=self.context).data
        except Exception:
            return None


class SeriesSubCourseSerializer(serializers.ModelSerializer):
    class Meta:
        model = Course
        fields = ['id', 'title', 'slug', 'image', 'price', 'level', 'description', 'course_type']


class SeriesItemSerializer(serializers.ModelSerializer):
    course_details = SeriesSubCourseSerializer(source='course', read_only=True)

    class Meta:
        model = SeriesItem
        fields = ['id', 'series', 'course', 'course_details', 'order', 'created_at']
        read_only_fields = ['series', 'created_at']


class CourseSerializer(serializers.ModelSerializer):
    modules = ModuleSerializer(many=True, read_only=True)
    series_items = SeriesItemSerializer(many=True, read_only=True)
    creator = serializers.StringRelatedField()
    creator_username = serializers.CharField(source='creator.username', read_only=True)
    institution_name = serializers.CharField(source='institution.name', read_only=True, allow_null=True)
    slug = serializers.SlugField(read_only=True)
    
    image = serializers.SerializerMethodField()
    image_upload = serializers.FileField(write_only=True, required=False)

    stats = serializers.SerializerMethodField()

    start_date = serializers.DateField(required=False, allow_null=True)
    end_date = serializers.DateField(required=False, allow_null=True)
    meeting_time = serializers.TimeField(required=False, allow_null=True)
    meeting_place = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    meeting_link = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = Course
        fields = [
            'id', 'title', 'slug', 'image', 'image_upload', 'description', 'price', 
            'published', 'creator', 'creator_username', 
            'institution', 'institution_name', 'is_series', 'series_items',
            'course_type', 'level', 'outcome', 'required_tools',
            'created_at', 'modules', 'stats', 'views_count',
            'start_date', 'end_date', 'meeting_time', 'meeting_place', 'meeting_link'
        ]


    def get_stats(self, obj):
        reviews = obj.reviews.all()
        avg_rating = reviews.aggregate(Avg('rating'))['rating__avg'] or 0
        ratings_count = reviews.count()
        students_count = obj.enrollments.filter(purchased=True).count()
        total_minutes = Lesson.objects.filter(module__course=obj).aggregate(total=Sum('duration_minutes'))['total'] or 0
        hours = total_minutes // 60
        minutes = total_minutes % 60
        duration_str = f"{int(hours)}h {int(minutes)}m"

        return {
            'rating': round(avg_rating, 1),
            'ratings_count': ratings_count,
            'students': students_count,
            'duration': duration_str,
            'views': obj.views_count
        }

    def _normalize_path(self, raw: str) -> str:
        if not raw: return ''
        raw = raw.strip()
        if raw.startswith('http://') or raw.startswith('https://'): return raw
        site = getattr(settings, 'SITE_URL', '').rstrip('/')
        if site and raw.startswith(site): raw = raw[len(site):]
        raw = re.sub(r'(^/+)', '/', raw)
        raw = re.sub(r'(\/media\/)+', '/media/', raw)
        media_prefix = settings.MEDIA_URL.rstrip('/')
        if not raw.startswith(media_prefix):
            raw = f"{media_prefix}/{raw.lstrip('/')}"
        return raw

    def get_image(self, obj):
        raw = (obj.image or '').strip()
        if not raw: return ''
        if raw.startswith('http://') or raw.startswith('https://'): return raw
        normalized = self._normalize_path(raw)
        request = self.context.get('request')
        if request is not None: return request.build_absolute_uri(normalized)
        site = getattr(settings, 'SITE_URL', '').rstrip('/')
        if site: return f"{site}{normalized}"
        return normalized

    def create(self, validated_data):
        image_file = validated_data.pop('image_upload', None)
        course = super().create(validated_data)
        if image_file:
            self._handle_image_upload(course, image_file)
        return course

    def update(self, instance, validated_data):
        image_file = validated_data.pop('image_upload', None)
        course = super().update(instance, validated_data)
        if image_file:
            self._handle_image_upload(course, image_file)
        return course

    def _handle_image_upload(self, course, image_file):
        try:
            ext = image_file.name.split('.')[-1]
            name = f"courses/{uuid.uuid4().hex}.{ext}"
            
            # Use Cloudinary explicitly for course images
            use_cloudinary = os.environ.get('USE_CLOUDINARY', 'False').lower() in ('1', 'true', 'yes')
            
            if use_cloudinary:
                try:
                    from cloudinary_storage.storage import MediaCloudinaryStorage
                    storage = MediaCloudinaryStorage()
                except ImportError:
                    storage = default_storage
            else:
                storage = default_storage
            
            saved_name = storage.save(name, image_file)
            
            try:
                url = storage.url(saved_name)
            except Exception:
                url = f"{getattr(settings, 'MEDIA_URL', '/media/')}{saved_name}"
            
            if url.startswith('/') and getattr(settings, 'SITE_URL', None):
                url = f"{settings.SITE_URL.rstrip('/')}{url}"
                
            course.image = url
            course.save()
        except Exception as e:
            print(f"Error saving course image: {e}")


class EnrollmentSerializer(serializers.ModelSerializer):
    course = CourseSerializer(read_only=True)
    course_id = serializers.PrimaryKeyRelatedField(queryset=Course.objects.all(), write_only=True, source='course')

    class Meta:
        model = Enrollment
        fields = ['id', 'course', 'course_id', 'purchased', 'purchased_at']

    def validate(self, attrs):
        user = self.context['request'].user
        course = attrs.get('course')
        if Enrollment.objects.filter(user=user, course=course, purchased=True).exists():
            raise serializers.ValidationError("You are already enrolled in this course.")
        return attrs

    def create(self, validated_data):
        user = self.context['request'].user
        course = validated_data.get('course')
        enrollment, created = Enrollment.objects.get_or_create(user=user, course=course)
        return enrollment




class PaymentSerializer(serializers.ModelSerializer):
    course_title = serializers.CharField(source='course.title', read_only=True, allow_null=True)
    diploma_title = serializers.CharField(source='diploma.title', read_only=True, allow_null=True)
    gateway = serializers.CharField(source='payment_provider', read_only=True)
    reference = serializers.SerializerMethodField()
    merchant_fee = serializers.DecimalField(source='platform_fee', max_digits=10, decimal_places=2, read_only=True)
    gateway_fee = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    net_amount = serializers.DecimalField(max_digits=10, decimal_places=2, read_only=True)
    user_email = serializers.EmailField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    manual_confirmed_by_username = serializers.CharField(source='manual_confirmed_by.username', read_only=True, allow_null=True)
    # Currency for this payment (ISO 4217 code)
    currency = serializers.CharField(max_length=3, required=False)

    class Meta:
        model = Payment
        fields = [
            'id', 'user', 'user_email', 'user_name', 'course', 'course_title', 'diploma', 'diploma_title',
            'amount', 'currency', 'kind', 'platform_fee', 'creator_amount', 'paystack_reference',
            'provider_reference', 'payment_provider', 'gateway', 'reference', 'merchant_fee',
            'gateway_fee', 'net_amount', 'status', 'webhook_received', 'webhook_received_at',
            'webhook_attempts', 'manual_confirmed_by_username', 'manual_confirmed_at',
            'manual_confirmation_note', 'created_at', 'verified_at'
        ]
        read_only_fields = [
            'platform_fee', 'creator_amount', 'gateway_fee', 'net_amount', 'status',
            'webhook_received', 'webhook_received_at', 'webhook_attempts',
            'manual_confirmed_by_username', 'manual_confirmed_at', 'manual_confirmation_note',
            'created_at', 'verified_at'
        ]

    def get_user_name(self, obj):
        if not obj.user:
            return ''
        full = f"{obj.user.first_name or ''} {obj.user.last_name or ''}".strip()
        return full or obj.user.username

    def get_reference(self, obj):
        """Return the appropriate reference based on payment provider"""
        if obj.payment_provider == 'paystack':
            return obj.paystack_reference
        elif obj.payment_provider == 'flutterwave':
            return obj.flutterwave_reference or obj.flutterwave_transaction_id
        return obj.provider_reference

    def validate_currency(self, value):
        """Validate currency against supported list (override via settings)."""
        if not value:
            return value
        supported = getattr(settings, 'SUPPORTED_CURRENCIES', ['NGN','USD','EUR','GBP','GHS','KES','ZAR','CAD','AUD','INR'])
        code = value.strip().upper()
        if code not in supported:
            raise serializers.ValidationError(f"Unsupported currency '{value}'. Supported: {', '.join(supported)}")
        return code


class CartItemSerializer(serializers.ModelSerializer):
    course = CourseSerializer(read_only=True)
    course_id = serializers.PrimaryKeyRelatedField(queryset=Course.objects.all(), write_only=True, source='course')

    class Meta:
        model = CartItem
        fields = ['id', 'course', 'course_id', 'added_at']
        extra_kwargs = {
            'course_id': {'write_only': True}
        }

class VisitSerializer(serializers.ModelSerializer):
    class Meta:
        model = Visit
        fields = [
            'id', 'path', 'full_url', 'referrer', 'utm_source', 'utm_medium',
            'utm_campaign', 'utm_term', 'utm_content', 'user_agent', 'ip_address', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']


class EventSerializer(serializers.Serializer):
    event = serializers.CharField()
    properties = serializers.DictField(child=serializers.CharField(), required=False)
    page_path = serializers.CharField(required=False, allow_blank=True)
    session_id = serializers.CharField(required=False, allow_blank=True)


class DiplomaSerializer(serializers.ModelSerializer):
    institution_name = serializers.CharField(source='institution.name', read_only=True)
    creator_username = serializers.CharField(source='creator.username', read_only=True)
    portfolio_token = serializers.SerializerMethodField()
    
    image = serializers.SerializerMethodField()
    image_upload = serializers.FileField(write_only=True, required=False)

    class Meta:
        model = Diploma
        fields = [
            'id', 'institution', 'institution_name', 'creator', 'creator_username',
            'title', 'slug', 'description', 'image', 'image_upload', 'price', 'duration',
            'start_date', 'end_date', 'meeting_place', 'published', 'created_at', 'portfolio_token',
            'overview', 'admissions', 'academics', 'tuition_financing', 'careers', 'student_experience'
        ]
        read_only_fields = ['slug', 'created_at', 'portfolio_token']

    def get_portfolio_token(self, obj):
        """Get the public token from the institution's portfolio if it exists and is published."""
        try:
            if obj.institution and hasattr(obj.institution, 'portfolio'):
                portfolio = obj.institution.portfolio
                if portfolio.published:
                    return portfolio.public_token
        except:
            pass
        return None

    def _normalize_path(self, raw: str) -> str:
        if not raw: return ''
        raw = raw.strip()
        if raw.startswith('http://') or raw.startswith('https://'): return raw
        site = getattr(settings, 'SITE_URL', '').rstrip('/')
        if site and raw.startswith(site): raw = raw[len(site):]
        raw = re.sub(r'(^/+)', '/', raw)
        raw = re.sub(r'(\/media\/)+', '/media/', raw)
        media_prefix = settings.MEDIA_URL.rstrip('/')
        if not raw.startswith(media_prefix):
            raw = f"{media_prefix}/{raw.lstrip('/')}"
        return raw

    def get_image(self, obj):
        raw = (obj.image or '').strip()
        if not raw: return ''
        if raw.startswith('http://') or raw.startswith('https://'): return raw
        normalized = self._normalize_path(raw)
        request = self.context.get('request')
        if request is not None: return request.build_absolute_uri(normalized)
        site = getattr(settings, 'SITE_URL', '').rstrip('/')
        if site: return f"{site}{normalized}"
        return normalized

    def create(self, validated_data):
        image_file = validated_data.pop('image_upload', None)
        diploma = super().create(validated_data)
        if image_file:
            self._handle_image_upload(diploma, image_file)
        return diploma

    def update(self, instance, validated_data):
        image_file = validated_data.pop('image_upload', None)
        diploma = super().update(instance, validated_data)
        if image_file:
            self._handle_image_upload(diploma, image_file)
        return diploma

    def _handle_image_upload(self, diploma, image_file):
        try:
            ext = image_file.name.split('.')[-1]
            name = f"diplomas/{uuid.uuid4().hex}.{ext}"
            
            # Use Cloudinary explicitly for diploma images
            use_cloudinary = os.environ.get('USE_CLOUDINARY', 'False').lower() in ('1', 'true', 'yes')
            
            if use_cloudinary:
                try:
                    from cloudinary_storage.storage import MediaCloudinaryStorage
                    storage = MediaCloudinaryStorage()
                except ImportError:
                    storage = default_storage
            else:
                storage = default_storage
            
            saved_name = storage.save(name, image_file)
            try:
                url = storage.url(saved_name)
            except Exception:
                url = f"{getattr(settings, 'MEDIA_URL', '/media/')}{saved_name}"
            
            if url.startswith('/') and getattr(settings, 'SITE_URL', None):
                url = f"{settings.SITE_URL.rstrip('/')}{url}"
                
            diploma.image = url
            diploma.save()
        except Exception as e:
            print(f"Error saving diploma image: {e}")


class DiplomaEnrollmentSerializer(serializers.ModelSerializer):
    diploma = DiplomaSerializer(read_only=True)
    diploma_id = serializers.PrimaryKeyRelatedField(queryset=Diploma.objects.all(), write_only=True, source='diploma')
    user = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = DiplomaEnrollment
        fields = ['id', 'user', 'diploma', 'diploma_id', 'purchased', 'purchased_at', 'completed', 'completed_at']

    def get_user(self, obj):
        return obj.user.id if obj.user else None


class PortfolioGalleryItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = PortfolioGalleryItem
        fields = ['id', 'portfolio', 'title', 'description', 'image', 'url', 'order', 'created_at']


class PortfolioSerializer(serializers.ModelSerializer):
    institution_name = serializers.CharField(source='institution.name', read_only=True)
    gallery_items = PortfolioGalleryItemSerializer(many=True, read_only=True)

    class Meta:
        model = Portfolio
        fields = [
            'id', 'institution', 'institution_name', 'title', 'description', 'overview',
            'image', 'website', 'location', 'phone', 'email', 'theme_color', 'published', 'public_token',
            'gallery_items', 'created_at', 'updated_at'
        ]
        read_only_fields = ['public_token', 'created_at', 'updated_at', 'gallery_items']

class CertificateSerializer(serializers.ModelSerializer):
    course_title = serializers.CharField(source='course.title', read_only=True)
    username = serializers.CharField(source='user.username', read_only=True)
    user_id = serializers.IntegerField(source='user.id', read_only=True)
    institution_signature = serializers.SerializerMethodField()
    institution_logo = serializers.SerializerMethodField()
    institution_signer_name = serializers.SerializerMethodField()
    institution_signer_position = serializers.SerializerMethodField()

    class Meta:
        model = Certificate
        fields = [
            'id', 'user_id', 'username', 'course', 'course_title', 'certificate_id',
            'institution_signature', 'institution_logo', 'institution_signer_name', 'institution_signer_position',
            'issue_date', 'completion_date', 'is_downloaded', 'download_count',
            'last_downloaded_at', 'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'user_id', 'username', 'certificate_id', 'institution_signature', 'institution_logo', 'institution_signer_name', 'institution_signer_position', 'issue_date',
            'download_count', 'last_downloaded_at', 'created_at', 'updated_at'
        ]

    def _abs_url(self, raw: str):
        raw = (raw or '').strip()
        if not raw:
            return ''
        if raw.startswith('http://') or raw.startswith('https://'):
            return raw
        request = self.context.get('request')
        if request is not None:
            # ensure leading slash
            if not raw.startswith('/'):
                raw = '/' + raw
            return request.build_absolute_uri(raw)
        site = getattr(settings, 'SITE_URL', '').rstrip('/')
        media_prefix = getattr(settings, 'MEDIA_URL', '/media/').rstrip('/')
        if not raw.startswith(media_prefix):
            raw = f"{media_prefix}/{raw.lstrip('/')}"
        if site:
            return f"{site}{raw}"
        return raw

    def get_institution_signature(self, obj):
        inst = None
        try:
            inst = getattr(obj.course, 'institution', None)
        except Exception:
            inst = None
        # Fallback: try to find an institution owned by the course creator (legacy cases)
        if not inst:
            try:
                creator = getattr(obj.course, 'creator', None)
                if creator:
                    inst = Institution.objects.filter(owner=creator).first()
            except Exception:
                inst = None
        if not inst:
            return ''
        return self._abs_url(getattr(inst, 'signature_image', '') or '')

    def get_institution_logo(self, obj):
        inst = None
        try:
            inst = getattr(obj.course, 'institution', None)
        except Exception:
            inst = None
        # Fallback: try to find an institution owned by the course creator (legacy cases)
        if not inst:
            try:
                creator = getattr(obj.course, 'creator', None)
                if creator:
                    inst = Institution.objects.filter(owner=creator).first()
            except Exception:
                inst = None
        if not inst:
            return ''
        return self._abs_url(getattr(inst, 'logo_image', '') or '')

    def get_institution_signer_name(self, obj):
        inst = None
        try:
            inst = getattr(obj.course, 'institution', None)
        except Exception:
            inst = None
        # Fallback: try to find an institution owned by the course creator (legacy cases)
        if not inst:
            try:
                creator = getattr(obj.course, 'creator', None)
                if creator:
                    inst = Institution.objects.filter(owner=creator).first()
            except Exception:
                inst = None
        if not inst:
            return ''
        return getattr(inst, 'signer_name', '') or ''

    def get_institution_signer_position(self, obj):
        inst = None
        try:
            inst = getattr(obj.course, 'institution', None)
        except Exception:
            inst = None
        # Fallback: try to find an institution owned by the course creator (legacy cases)
        if not inst:
            try:
                creator = getattr(obj.course, 'creator', None)
                if creator:
                    inst = Institution.objects.filter(owner=creator).first()
            except Exception:
                inst = None
        if not inst:
            return ''
        return getattr(inst, 'signer_position', '') or ''


class GospelVideoSerializer(serializers.ModelSerializer):
    class Meta:
        model = GospelVideo
        fields = [
            'id', 'youtube_url', 'scheduled_time', 'title', 'description',
            'is_active', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


# ========== MODULE QUIZ SERIALIZERS (DISTINCT FROM CBT) ==========

class QuizOptionSerializer(serializers.ModelSerializer):
    """Serializer for quiz options (used nested under questions)."""
    id = serializers.IntegerField(read_only=True)
    # Allow creating/updating via API by specifying the parent question
    question = serializers.PrimaryKeyRelatedField(queryset=QuizQuestion.objects.all(), write_only=True, required=False)

    class Meta:
        model = QuizOption
        fields = ['id', 'question', 'text', 'is_correct', 'order']


class QuizQuestionSerializer(serializers.ModelSerializer):
    """Serializer for quiz questions with nested options."""
    id = serializers.IntegerField(read_only=True)
    # Allow creating/updating via API by specifying parent quiz
    quiz = serializers.PrimaryKeyRelatedField(queryset=ModuleQuiz.objects.all(), write_only=True, required=False)
    options = QuizOptionSerializer(many=True, required=False)

    class Meta:
        model = QuizQuestion
        fields = ['id', 'quiz', 'text', 'order', 'points', 'explanation', 'options']


class ModuleQuizSerializer(serializers.ModelSerializer):
    """Full quiz serializer with nested questions and options. Supports create/update with nested data."""
    id = serializers.IntegerField(read_only=True)
    questions = QuizQuestionSerializer(many=True, required=False)
    total_points = serializers.SerializerMethodField()

    class Meta:
        model = ModuleQuiz
        fields = ['id', 'module', 'title', 'description', 'passing_score', 'is_required', 'questions', 'total_points']

    def get_total_points(self, obj):
        return obj.calculate_total_points()

    def _create_or_update_questions(self, quiz, questions_data):
        # Simplest approach: remove existing questions and recreate
        quiz.questions.all().delete()
        for qi, qdata in enumerate(questions_data):
            options = qdata.get('options', []) if isinstance(qdata, dict) else []
            question = QuizQuestion.objects.create(
                quiz=quiz,
                text=qdata.get('text', ''),
                points=qdata.get('points', 1) or 1,
                explanation=qdata.get('explanation', ''),
                order=qi
            )
            for oi, odata in enumerate(options):
                QuizOption.objects.create(
                    question=question,
                    text=odata.get('text', ''),
                    is_correct=odata.get('is_correct', False),
                    order=oi
                )

    def create(self, validated_data):
        questions_data = validated_data.pop('questions', [])
        quiz = ModuleQuiz.objects.create(**validated_data)
        if questions_data:
            self._create_or_update_questions(quiz, questions_data)
        return quiz

    def update(self, instance, validated_data):
        questions_data = validated_data.pop('questions', None)
        for attr, val in validated_data.items():
            setattr(instance, attr, val)
        instance.save()
        if questions_data is not None:
            self._create_or_update_questions(instance, questions_data)
        return instance


class QuizAnswerSerializer(serializers.ModelSerializer):
    """Records student's answer choice for a question."""
    
    class Meta:
        model = QuizAnswer
        fields = ['id', 'question', 'selected_option', 'is_correct', 'points_earned']
        read_only_fields = ['is_correct', 'points_earned']


class ModuleQuizAttemptSubmitSerializer(serializers.Serializer):
    """Serializer for submitting quiz answers."""
    answers = serializers.ListField(
        child=serializers.DictField(
            child=serializers.IntegerField(),
            help_text='Each dict: {question_id, option_id}'
        ),
        help_text='List of {question_id: int, option_id: int} dicts'
    )


class ModuleQuizAttemptSerializer(serializers.ModelSerializer):
    """Serializer for quiz attempt results."""
    answers = QuizAnswerSerializer(many=True, read_only=True)
    quiz_title = serializers.CharField(source='quiz.title', read_only=True)
    module_title = serializers.CharField(source='quiz.module.title', read_only=True)
    
    class Meta:
        model = ModuleQuizAttempt
        fields = [
            'id', 'user', 'quiz', 'quiz_title', 'module_title', 
            'started_at', 'submitted_at', 'score', 'total_points', 
            'earned_points', 'passed', 'answers'
        ]
        read_only_fields = [
            'id', 'user', 'started_at', 'submitted_at', 'score', 
            'total_points', 'earned_points', 'passed'
        ]


# ==================== VERIFICATION SERIALIZERS ====================

class VerificationDocumentSerializer(serializers.ModelSerializer):
    """Serializer for institution verification documents."""
    reviewed_by_username = serializers.CharField(source='reviewed_by.username', read_only=True)
    
    class Meta:
        model = VerificationDocument
        fields = [
            'id', 'institution', 'document_type', 'document_file', 'document_name',
            'status', 'submitted_at', 'reviewed_at', 'reviewed_by_username', 'review_notes'
        ]
        read_only_fields = [
            'id', 'submitted_at', 'reviewed_at', 'reviewed_by_username'
        ]


class TutorVerificationDocumentSerializer(serializers.ModelSerializer):
    """Serializer for tutor verification documents."""
    reviewed_by_username = serializers.CharField(source='reviewed_by.username', read_only=True)
    tutor_username = serializers.CharField(source='tutor.username', read_only=True)
    tutor_email = serializers.CharField(source='tutor.email', read_only=True)
    
    class Meta:
        model = TutorVerificationDocument
        fields = [
            'id', 'tutor', 'tutor_username', 'tutor_email', 'document_type', 
            'document_file', 'document_name', 'status', 'submitted_at', 
            'reviewed_at', 'reviewed_by_username', 'review_notes'
        ]
        read_only_fields = [
            'id', 'submitted_at', 'reviewed_at', 'reviewed_by_username'
        ]


class LegalDocumentSerializer(serializers.ModelSerializer):
    """Serializer for legal documents."""
    updated_by_username = serializers.CharField(source='updated_by.username', read_only=True)
    tutor_recipients_count = serializers.SerializerMethodField()
    institution_recipients_count = serializers.SerializerMethodField()
    
    class Meta:
        model = LegalDocument
        fields = [
            'id', 'document_type', 'title', 'description', 'document_file',
            'version', 'is_active', 'recipient_type', 'tutor_recipients', 
            'institution_recipients', 'tutor_recipients_count', 
            'institution_recipients_count', 'sent_at', 
            'created_at', 'updated_at', 'updated_by_username'
        ]
        read_only_fields = [
            'id', 'created_at', 'updated_at', 'updated_by_username',
            'tutor_recipients_count', 'institution_recipients_count'
        ]
    
    def get_tutor_recipients_count(self, obj):
        """Return count of tutor recipients."""
        return obj.tutor_recipients.count()
    
    def get_institution_recipients_count(self, obj):
        """Return count of institution recipients."""
        return obj.institution_recipients.count()


class InstitutionVerificationSerializer(serializers.ModelSerializer):
    """Extended Institution serializer with verification details."""
    verification_documents = VerificationDocumentSerializer(many=True, read_only=True)
    verified_by_username = serializers.CharField(source='verified_by.username', read_only=True)
    owner_email = serializers.CharField(source='owner.email', read_only=True)
    owner_phone = serializers.CharField(source='owner.phone', read_only=True, allow_null=True)
    
    class Meta:
        model = Institution
        fields = [
            'id', 'name', 'description', 'email', 'phone', 'owner_email', 'owner_phone',
            'verification_status', 'verified_by_username', 'verified_at', 'rejection_reason',
            'custom_share_percentage', 'courses_published_before_verification',
            'verification_documents', 'is_active', 'created_at'
        ]
        read_only_fields = [
            'id', 'verified_by_username', 'verified_at', 'created_at', 'verification_documents'
        ]