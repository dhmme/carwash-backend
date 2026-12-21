from django.contrib.auth import authenticate
from django.contrib.auth.tokens import default_token_generator
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.contrib.auth.models import User, Group
from django.contrib.admin.models import LogEntry, ADDITION, CHANGE
from django.contrib.contenttypes.models import ContentType
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.http import FileResponse, HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.dateparse import parse_date
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from decimal import Decimal
from datetime import timedelta
from pathlib import Path
from io import BytesIO
import uuid
from openpyxl import Workbook
from django.shortcuts import get_object_or_404, render
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework_simplejwt.tokens import RefreshToken, TokenError

from .models import (
    AddOn, Booking, Car, Location, Service, VehicleCategory, Invoice, Expense,
    PaymentTransaction, BookingTimeSlot, ServiceGroup, PaymentMethod, PromoCode,
    PackagePlan, CustomerPackage, GiftOrder,
)
from .payment_services import (
    PaymentVerificationError,
    expire_stale_payments,
    moyasar_mode,
    record_moyasar_reference,
    verify_moyasar_transaction,
)
from .refunds import cancel_purchase, RefundError
from .permissions import IsManager
from .booking_availability import shared_booked_labels, lock_shared_team
from .staff_accounts import DELETED_WORKERS_GROUP
from .throttles import LoginRateThrottle, RegisterRateThrottle
from .serializers import (
    BookingSerializer,
    AddOnSerializer,
    BookingStatusSerializer,
    CarSerializer,
    LocationSerializer,
    RegisterSerializer,
    ServiceSerializer,
    UserSerializer,
    WorkerBookingSerializer,
    VehicleCategorySerializer,
    ManagerBookingSerializer,
    InvoiceSerializer,
    ManagerStaffSerializer,
    ExpenseSerializer, PaymentMethodSerializer, PromoCodeSerializer,
    PackagePlanSerializer, ManagerPackagePlanSerializer, CustomerPackageSerializer, ManagerPackageGrantSerializer,
    past_booking_slots,
    BookingTimeSlotSerializer,
    ServiceGroupSerializer,
)
from .package_management import (
    package_catalog_queryset, paginated_package_purchases, package_state,
    record_package_adjustment, freeze_legacy_package_terms,
)


@api_view(['GET'])
@permission_classes([AllowAny])
def hello_view(request):
    return Response({'message': 'Car Wash API is working!'})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([RegisterRateThrottle])
def register_view(request):
    serializer = RegisterSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    user = serializer.save()
    refresh = RefreshToken.for_user(user)
    return Response(
        {
            'access': str(refresh.access_token),
            'refresh': str(refresh),
            'user': UserSerializer(user).data,
            'is_staff': user.is_staff,
            'is_superuser': user.is_superuser,
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LoginRateThrottle])
def login_view(request):
    username = request.data.get('username', '').strip()
    password = request.data.get('password', '')
    user = authenticate(request, username=username, password=password)
    if user is None:
        return Response(
            {'detail': 'رقم الجوال أو كلمة المرور غير صحيحة.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    refresh = RefreshToken.for_user(user)
    return Response({
        'access': str(refresh.access_token),
        'refresh': str(refresh),
        'user': UserSerializer(user).data,
        'is_staff': user.is_staff,
        'is_superuser': user.is_superuser,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def logout_view(request):
    refresh_value = request.data.get('refresh', '')
    if refresh_value:
        try:
            RefreshToken(refresh_value).blacklist()
        except TokenError:
            pass
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LoginRateThrottle])
def password_reset_request(request):
    email = str(request.data.get('email', '')).strip().lower()
    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if user:
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        reset_url = f"{settings.CUSTOMER_APP_URL}/?reset_uid={uid}&reset_token={token}"
        try:
            send_mail(
                'إعادة تعيين كلمة مرور Code Care',
                f'مرحبًا {user.first_name or user.username}\n\nلإنشاء كلمة مرور جديدة افتح الرابط التالي:\n{reset_url}\n\nإذا لم تطلب ذلك فتجاهل الرسالة.',
                settings.DEFAULT_FROM_EMAIL,
                [user.email],
                fail_silently=False,
            )
        except Exception:
            return Response(
                {'detail': 'خدمة البريد غير جاهزة حاليًا. تواصل مع الدعم الفني.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
    return Response({'detail': 'إذا كان البريد مسجلًا فسيصلك رابط إعادة التعيين.'})


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LoginRateThrottle])
def password_reset_confirm(request):
    try:
        user_id = force_str(urlsafe_base64_decode(str(request.data.get('uid', ''))))
        user = User.objects.get(pk=user_id, is_active=True)
    except Exception:
        return Response({'detail': 'رابط إعادة التعيين غير صالح.'}, status=status.HTTP_400_BAD_REQUEST)
    token = str(request.data.get('token', ''))
    if not default_token_generator.check_token(user, token):
        return Response({'detail': 'انتهت صلاحية الرابط أو تم استخدامه سابقًا.'}, status=status.HTTP_400_BAD_REQUEST)
    password = str(request.data.get('password', ''))
    try:
        validate_password(password, user=user)
    except ValidationError as exc:
        return Response({'detail': list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)
    user.set_password(password)
    user.save(update_fields=['password'])
    return Response({'detail': 'تم تغيير كلمة المرور بنجاح.'})


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def customer_email(request):
    if request.method == 'GET':
        return Response({'email': request.user.email})
    email = str(request.data.get('email', '')).strip().lower()
    if not email:
        return Response({'email': ['البريد الإلكتروني مطلوب.']}, status=status.HTTP_400_BAD_REQUEST)
    if User.objects.exclude(pk=request.user.pk).filter(email__iexact=email).exists():
        return Response({'email': ['البريد الإلكتروني مستخدم في حساب آخر.']}, status=status.HTTP_400_BAD_REQUEST)
    request.user.email = email
    request.user.save(update_fields=['email'])
    return Response({'email': request.user.email})


@api_view(['GET'])
@permission_classes([AllowAny])
def service_list(request):
    services = Service.objects.filter(is_active=True, group__is_active=True)
    group = request.GET.get('group')
    if group:
        services = services.filter(group__key=group)
    return Response(ServiceSerializer(services, many=True).data)


@api_view(['GET'])
@permission_classes([AllowAny])
def service_group_list(request):
    return Response(ServiceGroupSerializer(ServiceGroup.objects.all(), many=True).data)


@api_view(['GET'])
@permission_classes([AllowAny])
def add_on_list(request):
    add_ons = AddOn.objects.filter(is_active=True)
    return Response(AddOnSerializer(add_ons, many=True).data)


@api_view(['GET'])
@permission_classes([AllowAny])
def vehicle_category_list(request):
    categories = VehicleCategory.objects.filter(is_active=True).order_by('id')
    return Response(VehicleCategorySerializer(categories, many=True).data)


@api_view(['GET'])
@permission_classes([AllowAny])
def booking_time_slot_list(request):
    slots = BookingTimeSlot.objects.filter(is_active=True, group__is_active=True)
    group = request.GET.get('group')
    if group:
        slots = slots.filter(group__key=group)
    return Response(BookingTimeSlotSerializer(slots, many=True).data)


@api_view(['GET'])
@permission_classes([AllowAny])
def payment_config_view(request):
    mode = moyasar_mode()
    methods = PaymentMethod.objects.filter(is_active=True)
    if mode == 'disabled':
        methods = methods.filter(requires_gateway=False)
    return Response({
        'online_enabled': mode != 'disabled',
        'mode': mode,
        'methods': PaymentMethodSerializer(methods, many=True).data,
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def package_plan_list(request):
    return Response(PackagePlanSerializer(PackagePlan.objects.filter(is_active=True, is_archived=False), many=True).data)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def customer_packages(request):
    if request.method == 'GET':
        from .gift_delivery import deliver_bound_gifts
        deliver_bound_gifts(request.user)
        items = CustomerPackage.objects.filter(customer=request.user).exclude(gift__isnull=False, gift__claimed_at__isnull=True).select_related('plan__included_service', 'gift')
        response = Response(CustomerPackageSerializer(items, many=True).data)
        response['Cache-Control'] = 'no-store'
        return response
    payment_code = str(request.data.get('payment_method', 'bank_transfer'))
    method = PaymentMethod.objects.filter(code=payment_code, is_active=True).first()
    if method is None or (method.requires_gateway and (payment_code != 'online' or moyasar_mode() == 'disabled')):
        return Response({'payment_method': ['طريقة الدفع غير متاحة.']}, status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        get_object_or_404(User.objects.select_for_update(), pk=request.user.pk, is_active=True)
        plan = get_object_or_404(PackagePlan.objects.select_for_update(), pk=request.data.get('plan'), is_active=True, is_archived=False)
        if method.requires_gateway and plan.price <= 0:
            return Response({'detail': 'سعر الباقة غير صالح للدفع الإلكتروني.'}, status=400)
        item = CustomerPackage.objects.create(customer=request.user, plan=plan, payment_method=payment_code)
        if method.requires_gateway:
            PaymentTransaction.objects.create(
                customer_package=item, amount=Decimal(item.purchase_terms['price']),
                expires_at=timezone.now() + timedelta(minutes=30),
            )
    return Response(CustomerPackageSerializer(item).data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([AllowAny])
def validate_promo_code(request):
    code = str(request.data.get('code', '')).strip().upper()
    try:
        subtotal = max(Decimal(str(request.data.get('subtotal', '0'))), Decimal('0'))
    except Exception:
        subtotal = Decimal('0')
    promo = PromoCode.objects.filter(code__iexact=code, is_active=True).first()
    if promo is None:
        return Response({'detail': 'كود الخصم غير صحيح أو غير مفعّل.'}, status=status.HTTP_400_BAD_REQUEST)
    discount = min(promo.discount_amount, subtotal)
    return Response({'code': promo.code, 'discount_amount': discount, 'total': subtotal - discount})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def car_list_create(request):
    if request.method == 'GET':
        cars = Car.objects.filter(user=request.user)
        return Response(CarSerializer(cars, many=True).data)

    serializer = CarSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    serializer.save(user=request.user)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def car_detail(request, item_id):
    car = get_object_or_404(Car, pk=item_id, user=request.user)
    if Booking.objects.filter(
        car=car,
        status__in=['pending', 'accepted', 'on_the_way', 'in_progress'],
    ).exists():
        return Response(
            {'detail': 'لا يمكن حذف مركبة مرتبطة بحجز قائم.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    car.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def location_list_create(request):
    if request.method == 'GET':
        locations = Location.objects.filter(user=request.user).order_by('-id')
        return Response(LocationSerializer(locations, many=True).data)

    serializer = LocationSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    serializer.save(user=request.user)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def location_detail(request, item_id):
    location = get_object_or_404(Location, pk=item_id, user=request.user)
    location.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def booking_list_create(request):
    expire_stale_payments()
    if request.method == 'GET':
        bookings = Booking.objects.filter(
            customer=request.user
        ).select_related('service', 'service_group', 'customer', 'payment').order_by('-id')
        serializer = BookingSerializer(
            bookings,
            many=True,
            context={'request': request},
        )
        return Response(serializer.data)

    serializer = BookingSerializer(
        data=request.data,
        context={'request': request},
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cancel_booking(request, booking_id):
    booking = get_object_or_404(Booking, pk=booking_id, customer=request.user)
    try:
        detail = cancel_purchase(actor=request.user, booking_id=booking.pk)
    except RefundError as exc:
        return Response({'detail': str(exc)}, status=400)
    return Response({'id': booking.id, 'status': 'canceled', 'detail': detail})


@api_view(['PATCH'])
@permission_classes([IsAuthenticated])
def update_booking_location(request, booking_id):
    with transaction.atomic():
        booking = get_object_or_404(
            Booking.objects.select_for_update(),
            pk=booking_id,
            customer=request.user,
        )
        if booking.status not in ['pending', 'accepted']:
            return Response(
                {'detail': 'لا يمكن تعديل الموقع بعد بدء تنفيذ الطلب.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        location_id = request.data.get('location')
        if location_id:
            location = get_object_or_404(
                Location,
                pk=location_id,
                user=request.user,
            )
            address_text = location.name
            latitude = location.latitude
            longitude = location.longitude
        else:
            try:
                latitude = float(request.data.get('latitude'))
                longitude = float(request.data.get('longitude'))
            except (TypeError, ValueError):
                return Response(
                    {'detail': 'حدد موقعًا محفوظًا أو موقعك الحالي.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
                return Response(
                    {'detail': 'إحداثيات الموقع غير صحيحة.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            address_text = 'الموقع الحالي'
        booking.address_text = address_text
        booking.latitude = latitude
        booking.longitude = longitude
        booking.save(update_fields=['address_text', 'latitude', 'longitude'])
    return Response(BookingSerializer(booking, context={'request': request}).data)


@api_view(['GET'])
@permission_classes([AllowAny])
def booked_slots(request):
    expire_stale_payments()
    date = request.GET.get('date')
    if not date:
        return Response(
            {'error': 'date query parameter is required'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    booking_date = parse_date(date)
    if booking_date is None:
        return Response(
            {'error': 'date query parameter is invalid'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    group = get_object_or_404(ServiceGroup, key=request.GET.get('group', 'car_wash'))
    return Response({
        'booked': shared_booked_labels(booking_date, group),
        'unavailable': past_booking_slots(booking_date, group),
        'availability_scope': 'shared_team',
        'evening_slot_windows': {'hours': [16, 18, 20, 22], 'minutes': [0, 10, 20], 'capacity': 1},
    })


@api_view(['GET'])
@permission_classes([IsAdminUser])
def worker_bookings(request):
    date = request.GET.get('date') or timezone.localdate()
    bookings = Booking.objects.filter(date=date).exclude(status='pending').exclude(
        status__in=['completed', 'canceled', 'refund_pending']
    ).select_related('service', 'service_group', 'car', 'customer', 'payment').order_by('time_slot')
    return Response(WorkerBookingSerializer(bookings, many=True).data)


@api_view(['PATCH'])
@permission_classes([IsAdminUser])
@transaction.atomic
def update_booking_status(request, booking_id):
    lock_shared_team()
    try:
        booking = Booking.objects.get(pk=booking_id)
    except Booking.DoesNotExist:
        return Response(
            {'detail': 'الطلب غير موجود.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    requested_status = request.data.get('status')
    if requested_status in ['canceled', 'refund_pending', 'pending']:
        return Response({'detail': 'استخدم زر الإلغاء لمعالجة الاسترجاع؛ لا يمكن تعديل الحالة مباشرة.'}, status=400)
    if not request.user.is_superuser and requested_status != 'completed':
        return Response(
            {'status': ['العامل يستطيع فقط إنهاء طلب الغسيل.']},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if booking.status in ['completed', 'canceled', 'refund_pending']:
        return Response(
            {'status': ['لا يمكن تعديل طلب منتهٍ أو ملغي.']},
            status=status.HTTP_400_BAD_REQUEST,
        )
    serializer = BookingStatusSerializer(
        booking,
        data=request.data,
        partial=True,
    )
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsManager])
def manager_dashboard(request):
    today = timezone.localdate()
    today_qs = Booking.objects.filter(date=today)
    month_qs = Booking.objects.filter(date__year=today.year, date__month=today.month)
    return Response({
        'today_total': today_qs.count(),
        'today_active': today_qs.exclude(status__in=['completed', 'canceled']).count(),
        'today_completed': today_qs.filter(status='completed').count(),
        'month_completed_car_washes': month_qs.filter(status='completed').filter(
            Q(service_group__key='car_wash') |
            Q(service_group__isnull=True, service__group__key='car_wash')
        ).count(),
        'today_revenue': today_qs.filter(status='completed').aggregate(v=Sum('total_price'))['v'] or 0,
        'month_revenue': month_qs.filter(status='completed').aggregate(v=Sum('total_price'))['v'] or 0,
        'customers': User.objects.filter(is_staff=False).exclude(username__startswith='deleted-').count(),
        'workers': User.objects.filter(is_staff=True, is_superuser=False, is_active=True).count(),
    })


def _catalog(request, model, serializer_class):
    if request.method == 'GET':
        return Response(serializer_class(model.objects.all().order_by('id'), many=True).data)
    serializer = serializer_class(data=request.data)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data, status=status.HTTP_201_CREATED)


def _catalog_detail(request, model, serializer_class, item_id):
    try:
        item = model.objects.get(pk=item_id)
    except model.DoesNotExist:
        return Response({'detail': 'العنصر غير موجود.'}, status=status.HTTP_404_NOT_FOUND)
    if request.method == 'DELETE':
        item.is_active = False
        item.save(update_fields=['is_active'])
        return Response(status=status.HTTP_204_NO_CONTENT)
    serializer = serializer_class(item, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_services(request):
    return _catalog(request, Service, ServiceSerializer)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_service_detail(request, item_id):
    return _catalog_detail(request, Service, ServiceSerializer, item_id)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_service_groups(request):
    return _catalog(request, ServiceGroup, ServiceGroupSerializer)


@api_view(['PATCH'])
@permission_classes([IsManager])
def manager_service_group_detail(request, item_id):
    return _catalog_detail(request, ServiceGroup, ServiceGroupSerializer, item_id)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_add_ons(request):
    return _catalog(request, AddOn, AddOnSerializer)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_add_on_detail(request, item_id):
    return _catalog_detail(request, AddOn, AddOnSerializer, item_id)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_categories(request):
    return _catalog(request, VehicleCategory, VehicleCategorySerializer)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_category_detail(request, item_id):
    return _catalog_detail(request, VehicleCategory, VehicleCategorySerializer, item_id)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_promo_codes(request):
    return _catalog(request, PromoCode, PromoCodeSerializer)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_promo_code_detail(request, item_id):
    return _catalog_detail(request, PromoCode, PromoCodeSerializer, item_id)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_payment_methods(request):
    return _catalog(request, PaymentMethod, PaymentMethodSerializer)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_payment_method_detail(request, item_id):
    try:
        item = PaymentMethod.objects.get(pk=item_id)
    except PaymentMethod.DoesNotExist:
        return Response({'detail': 'طريقة الدفع غير موجودة.'}, status=status.HTTP_404_NOT_FOUND)
    if request.method == 'DELETE':
        if Booking.objects.filter(payment_method=item.code).exists() or Expense.objects.filter(payment_method=item.code).exists():
            return Response(
                {'detail': 'لا يمكن حذف طريقة مرتبطة بسجلات سابقة. أوقفها بدلًا من ذلك.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    serializer = PaymentMethodSerializer(item, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_packages(request):
    if request.method == 'POST':
        serializer = PackagePlanSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        item = serializer.save()
        return Response(ManagerPackagePlanSerializer(package_catalog_queryset().get(pk=item.pk)).data, status=201)
    return Response(ManagerPackagePlanSerializer(package_catalog_queryset(), many=True).data)


@api_view(['GET', 'PATCH', 'DELETE', 'POST'])
@permission_classes([IsManager])
def manager_package_detail(request, item_id):
    if request.method == 'GET':
        return Response(ManagerPackagePlanSerializer(get_object_or_404(package_catalog_queryset(), pk=item_id)).data)
    with transaction.atomic():
        item = get_object_or_404(PackagePlan.objects.select_for_update(), pk=item_id)
        freeze_legacy_package_terms(item)
        if request.method == 'DELETE':
            item.is_archived, item.is_active = True, False
            item.save(update_fields=['is_archived', 'is_active'])
            return Response(status=204)
        if request.method == 'POST':
            if not item.is_archived:
                return Response({'detail': 'الباقة ليست مؤرشفة.'}, status=400)
            item.is_archived, item.is_active = False, False
            item.save(update_fields=['is_archived', 'is_active'])
        else:
            serializer = PackagePlanSerializer(item, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
    return Response(ManagerPackagePlanSerializer(package_catalog_queryset().get(pk=item.pk)).data)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_package_purchases(request):
    if request.method == 'POST':
        serializer = ManagerPackageGrantSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            # Serializes grants for this customer, including retries of one request.
            customer = get_object_or_404(User.objects.select_for_update(), pk=data['customer'].pk)
            if not customer.is_active or customer.username.startswith('deleted-'):
                return Response({'detail': 'حساب العميل محذوف أو موقوف.'}, status=400)
            existing = CustomerPackage.objects.filter(grant_reference=data['reference']).first()
            if existing:
                if existing.customer_id != data['customer'].pk or existing.plan_id != data['plan'].pk:
                    return Response({'detail': 'مرجع المنح مستخدم لعملية أخرى.'}, status=409)
                return Response(CustomerPackageSerializer(existing).data)
            plan = get_object_or_404(PackagePlan.objects.select_for_update(), pk=data['plan'].pk, is_active=True, is_archived=False)
            now = timezone.now()
            item, created = CustomerPackage.objects.get_or_create(
                grant_reference=data['reference'],
                defaults={
                    'customer': data['customer'], 'plan': plan,
                    'payment_method': 'manager_grant', 'status': 'active',
                    'remaining_washes': plan.washes_count,
                    'activated_at': now,
                    'expires_at': now + timedelta(days=plan.validity_days),
                },
            )
            if not created:
                if item.customer_id != data['customer'].pk or item.plan_id != data['plan'].pk:
                    return Response({'detail': 'مرجع المنح مستخدم لعملية أخرى.'}, status=409)
                return Response(CustomerPackageSerializer(item).data)
            _log_package_change(request, item, ADDITION, 'منح إداري: ' + data['reason'])
            record_package_adjustment(request, item, 'grant', data['reason'], {})
        return Response(CustomerPackageSerializer(item).data, status=201)
    return paginated_package_purchases(request)


def _log_package_change(request, item, action, message):
    LogEntry.objects.create(
        user=request.user,
        content_type=ContentType.objects.get_for_model(CustomerPackage),
        object_id=str(item.pk), object_repr=f'باقة #{item.pk} للعميل #{item.customer_id}',
        action_flag=action, change_message=message,
    )


@api_view(['POST'])
@permission_classes([IsManager])
def manager_revoke_package(request, item_id):
    reason = request.data.get('reason')
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
        return Response({'detail': 'اكتب سبب الإلغاء (حتى ٥٠٠ حرف).'}, status=400)
    with transaction.atomic():
        item = get_object_or_404(CustomerPackage.objects.select_for_update(), pk=item_id)
        if item.status == 'revoked':
            return Response(CustomerPackageSerializer(item).data)
        before = package_state(item)
        item.status = 'revoked'
        item.save(update_fields=['status'])
        _log_package_change(
            request, item, CHANGE,
            f'إلغاء الباقة؛ الرصيد الموقوف: {item.remaining_washes}. السبب: {reason.strip()}',
        )
        record_package_adjustment(request, item, 'revoke', reason.strip(), before)
    return Response(CustomerPackageSerializer(item).data)


@api_view(['PATCH'])
@permission_classes([IsManager])
def manager_package_purchase_detail(request, item_id):
    requested = request.data.get('status')
    if requested not in ['active', 'rejected']:
        return Response({'status': ['الحالة غير صحيحة.']}, status=status.HTTP_400_BAD_REQUEST)
    with transaction.atomic():
        item = get_object_or_404(CustomerPackage.objects.select_for_update(), pk=item_id)
        if requested == 'active' and item.status == 'active':
            return Response(CustomerPackageSerializer(item).data)
        if item.status != 'pending':
            return Response({'detail': 'يمكن اعتماد أو رفض الطلبات المنتظرة فقط. امنح باقة جديدة عند الحاجة.'}, status=400)
        before = package_state(item)
        if requested == 'active' and item.payment_method == 'online':
            payment = PaymentTransaction.objects.filter(customer_package=item, status='paid').first()
            if payment is None:
                return Response({'detail': 'بانتظار التحقق من الدفع الإلكتروني.'}, status=400)
        if requested == 'active':
            item.status = 'active'
            item.remaining_washes = item.purchase_terms['washes_count']
            item.activated_at = timezone.now()
            item.expires_at = item.activated_at + timedelta(days=item.purchase_terms['validity_days'])
            item.save(update_fields=['status', 'remaining_washes', 'activated_at', 'expires_at'])
        else:
            item.status = 'rejected'
            item.save(update_fields=['status'])
        _log_package_change(request, item, CHANGE, 'تغيير الحالة إلى ' + requested)
        record_package_adjustment(request, item, 'approve' if requested == 'active' else 'reject', 'تغيير الحالة إلى ' + requested, before)
    return Response(CustomerPackageSerializer(item).data)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_time_slots(request):
    if request.method == 'GET':
        slots = BookingTimeSlot.objects.all()
        return Response(BookingTimeSlotSerializer(slots, many=True).data)

    serializer = BookingTimeSlotSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_time_slot_detail(request, item_id):
    try:
        item = BookingTimeSlot.objects.get(pk=item_id)
    except BookingTimeSlot.DoesNotExist:
        return Response(
            {'detail': 'الوقت غير موجود.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    if request.method == 'DELETE':
        has_future_bookings = Booking.objects.filter(
            service_group=item.group,
            date__gte=timezone.localdate(),
            time_slot=item.label,
        ).exclude(status='canceled').exists()
        if has_future_bookings:
            return Response(
                {'detail': 'لا يمكن حذف وقت عليه حجوزات حالية أو مستقبلية.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    serializer = BookingTimeSlotSerializer(item, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsManager])
def manager_bookings(request):
    bookings = Booking.objects.select_related(
        'service', 'service_group', 'car', 'customer', 'invoice', 'payment'
    ).order_by('-date', '-id')
    status_filter = request.GET.get('status')
    if status_filter:
        bookings = bookings.filter(status=status_filter)
    date_filter = parse_date(request.GET.get('date', ''))
    if date_filter:
        bookings = bookings.filter(date=date_filter)
    return Response(ManagerBookingSerializer(bookings[:500], many=True).data)


@api_view(['POST'])
@permission_classes([IsManager])
def manager_cancel_booking(request, booking_id):
    booking = get_object_or_404(Booking, pk=booking_id)
    try:
        detail = cancel_purchase(actor=request.user, booking_id=booking.pk, manager=True)
    except RefundError as exc:
        return Response({'detail': str(exc)}, status=400)
    return Response({'id': booking.id, 'status': 'canceled', 'detail': detail})


@api_view(['GET'])
@permission_classes([IsManager])
def manager_invoices(request):
    for booking in Booking.objects.exclude(
        status__in=['canceled', 'pending']
    ).filter(invoice__isnull=True):
        Invoice.objects.get_or_create(booking=booking)
    invoices = Invoice.objects.select_related('booking__service', 'booking__service_group', 'booking__customer').order_by('-id')
    for invoice in invoices:
        invoice.ensure_snapshot()
    return Response(InvoiceSerializer(invoices[:500], many=True, context={'request': request}).data)


def _customer_rows():
    customers = User.objects.filter(is_staff=False).exclude(username__startswith='deleted-').annotate(
        booking_count=Count('booking'),
        completed_count=Count('booking', filter=Q(booking__status='completed')),
        total_spent=Sum('booking__total_price', filter=Q(booking__status='completed')),
        last_booking_at=Max('booking__created_at'),
    ).order_by('-date_joined')
    return customers


@api_view(['GET'])
@permission_classes([IsManager])
def manager_customers(request):
    customers = _customer_rows()
    query = request.GET.get('q', '').strip()
    if query:
        customers = customers.filter(
            Q(first_name__icontains=query) |
            Q(username__icontains=query) |
            Q(email__icontains=query)
        )
    data = [{
        'id': user.id,
        'name': user.first_name or user.username,
        'phone': user.username,
        'email': user.email,
        'date_joined': user.date_joined,
        'is_active': user.is_active,
        'booking_count': user.booking_count,
        'completed_count': user.completed_count,
        'total_spent': user.total_spent or 0,
        'last_booking_at': user.last_booking_at,
    } for user in customers[:1000]]
    return Response(data)


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_delete_customer(request, customer_id):
    with transaction.atomic():
        customer = get_object_or_404(
            User.objects.select_for_update().filter(is_staff=False, is_superuser=False)
            .exclude(username__startswith='deleted-'), pk=customer_id,
        )
        packages = list(CustomerPackage.objects.select_for_update().filter(customer=customer))
        active_bookings = Booking.objects.filter(customer=customer).exclude(
            status__in=['completed', 'canceled'],
        ).count()
        usable_packages = sum(bool(p.usable) for p in packages)
        booking_count = Booking.objects.filter(customer=customer).count()
        invoice_count = Invoice.objects.filter(booking__customer=customer).count()
        if request.method == 'GET':
            return Response({
                'name': customer.first_name or customer.username, 'phone': customer.username,
                'booking_count': booking_count, 'invoice_count': invoice_count,
                'package_count': len(packages), 'active_bookings': active_bookings,
                'usable_packages': usable_packages,
            })
        if request.data.get('confirm_phone') != customer.username:
            return Response({'detail': 'اكتب رقم جوال العميل كاملًا لتأكيد حذف الحساب.'}, status=400)
        reason = request.data.get('reason')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            return Response({'detail': 'اكتب سبب حذف الحساب (حتى ٥٠٠ حرف).'}, status=400)
        if active_bookings or usable_packages:
            return Response({
                'detail': 'يوجد حجز قائم أو رصيد باقة ساري. عالج الحجوزات والباقات أولًا ثم احذف الحساب.',
            }, status=409)
        # Revoke both current access and refresh credentials, preserving business history.
        customer.is_active = False
        customer.set_unusable_password()
        customer.save(update_fields=['is_active', 'password'])
        from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
        from rest_framework.authtoken.models import Token
        for token in OutstandingToken.objects.filter(user=customer):
            BlacklistedToken.objects.get_or_create(token=token)
        Token.objects.filter(user=customer).delete()
        Car.objects.filter(user=customer).delete()
        Location.objects.filter(user=customer).delete()
        CustomerPackage.objects.filter(customer=customer, status='pending').update(status='revoked')
        keep_history = bool(booking_count or packages or GiftOrder.objects.filter(Q(sender=customer) | Q(recipient_account=customer)).exists())
        LogEntry.objects.create(
            user=request.user, content_type=ContentType.objects.get_for_model(User),
            object_id=str(customer.pk), object_repr=f'حساب العميل #{customer.pk}',
            action_flag=CHANGE,
            change_message='حذف حساب العميل مع حفظ السجلات السابقة. السبب: ' + reason.strip(),
        )
        if keep_history:
            customer.username = 'deleted-' + uuid.uuid4().hex
            customer.first_name = 'عميل محذوف'
            customer.last_name = ''
            customer.email = ''
            customer.save(update_fields=['username', 'first_name', 'last_name', 'email'])
        else:
            customer.delete()
    return Response({'detail': 'تم حذف حساب العميل.', 'history_preserved': keep_history})


@api_view(['GET'])
@permission_classes([IsManager])
def manager_customers_export(request):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'العملاء'
    sheet.sheet_view.rightToLeft = True
    sheet.append([
        'رقم العميل', 'الاسم', 'رقم الجوال', 'البريد الإلكتروني',
        'تاريخ التسجيل', 'عدد الحجوزات', 'الحجوزات المكتملة',
        'إجمالي المبالغ (ر.س)', 'آخر حجز', 'حالة الحساب',
    ])
    for user in _customer_rows():
        sheet.append([
            user.id,
            user.first_name or user.username,
            user.username,
            user.email,
            timezone.localtime(user.date_joined).strftime('%Y-%m-%d %H:%M'),
            user.booking_count,
            user.completed_count,
            float(user.total_spent or 0),
            timezone.localtime(user.last_booking_at).strftime('%Y-%m-%d %H:%M') if user.last_booking_at else '',
            'نشط' if user.is_active else 'موقوف',
        ])
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    widths = [14, 24, 18, 30, 22, 16, 20, 23, 22, 16]
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[chr(64 + index)].width = width
    output = BytesIO()
    workbook.save(output)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="code-care-customers.xlsx"'
    response['Cache-Control'] = 'no-store'
    return response


def invoice_print_view(request, token):
    invoice = get_object_or_404(
        Invoice.objects.select_related('booking__service', 'booking__customer'),
        public_token=token,
    )
    invoice.ensure_snapshot()
    booking = invoice.booking
    payment_names = dict(PaymentMethod.objects.values_list('code', 'name'))
    return render(request, 'api/invoice.html', {
        'invoice': invoice,
        'booking': booking,
        'customer_name': booking.customer_name or booking.customer.first_name or booking.customer.username,
        'customer_phone': booking.customer_phone or booking.customer.username,
        'payment_name': payment_names.get(booking.payment_method, booking.payment_method),
    })


def invoice_logo_view(request):
    logo_path = Path(__file__).resolve().parent / 'assets' / 'code-care-logo.png'
    response = FileResponse(logo_path.open('rb'), content_type='image/png')
    response['Cache-Control'] = 'public, max-age=86400'
    return response


def moyasar_checkout_view(request, token):
    expire_stale_payments()
    payment = get_object_or_404(
        PaymentTransaction.objects.select_related('booking__service'),
        public_token=token,
    )
    booking = payment.booking
    publishable_key = settings.MOYASAR_PUBLISHABLE_KEY
    callback_url = request.build_absolute_uri(
        reverse('moyasar-callback', kwargs={'token': payment.public_token})
    )
    reference_url = request.build_absolute_uri(
        reverse('moyasar-reference', kwargs={'token': payment.public_token})
    )
    payment_config = {
        'amount': int(payment.amount * Decimal('100')),
        'currency': payment.currency,
        'description': f'Code Care booking #{booking.id}' if booking else f'Code Care package #{payment.customer_package_id}',
        'publishable_api_key': publishable_key,
        'callback_url': callback_url,
        'supported_networks': ['mada', 'visa', 'mastercard'],
        'methods': [method.strip() for method in settings.MOYASAR_ENABLED_METHODS
                    if method.strip() in ['creditcard', 'applepay', 'stcpay']
                    or (method.strip() == 'samsungpay' and settings.MOYASAR_SAMSUNG_SERVICE_ID)
                    or (method.strip() == 'googlepay' and settings.MOYASAR_GOOGLE_MERCHANT_ID)],
        'apple_pay': {
            'country': 'SA', 'label': 'Code Care',
            'validate_merchant_url': 'https://api.moyasar.com/v1/applepay/initiate',
        },
        'language': 'ar',
        'fixed_width': False,
        'metadata': {
            'booking_id': str(booking.id) if booking else '',
            'customer_package_id': str(payment.customer_package_id) if not booking else '',
            'payment_token': str(payment.public_token),
        },
    }
    if settings.MOYASAR_SAMSUNG_SERVICE_ID and 'samsungpay' in payment_config['methods']:
        payment_config['samsung_pay'] = {
            'service_id': settings.MOYASAR_SAMSUNG_SERVICE_ID,
            'order_number': str(payment.public_token), 'country': 'SA',
            'label': 'Code Care', 'environment': 'PRODUCTION',
        }
    if settings.MOYASAR_GOOGLE_MERCHANT_ID:
        payment_config['google_pay'] = {
            'merchant_id': settings.MOYASAR_GOOGLE_MERCHANT_ID, 'country': 'SA',
            'label': 'Code Care', 'environment': 'PRODUCTION',
            'auth_methods': ['CRYPTOGRAM_3DS'],
        }
    return render(request, 'api/moyasar_checkout.html', {
        'payment': payment,
        'booking': booking,
        'payment_config': payment_config,
        'reference_url': reference_url,
        'configured': moyasar_mode() != 'disabled',
        'test_mode': moyasar_mode() == 'test',
        'customer_app_url': settings.CUSTOMER_APP_URL,
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def moyasar_reference_view(request, token):
    try:
        payment = record_moyasar_reference(token, request.data.get('id', ''))
    except PaymentTransaction.DoesNotExist:
        return Response(
            {'detail': 'عملية الدفع غير موجودة.'},
            status=status.HTTP_404_NOT_FOUND,
        )
    except PaymentVerificationError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    return Response({'saved': True, 'status': payment.status})


def moyasar_callback_view(request, token):
    payment_id = request.GET.get('id', '')
    result = 'error'
    title = 'تعذر تأكيد الدفع'
    message = 'تعذر تأكيد نتيجة العملية. إذا خُصم المبلغ فلا تعِد الدفع، وتواصل مع الدعم برقم الطلب.'
    try:
        payment = verify_moyasar_transaction(token, payment_id)
        if payment.status == 'paid' and payment.customer_package_id and hasattr(payment.customer_package, 'gift') and payment.customer_package.status in ['gift_ready', 'active']:
            result = 'success'
            title = 'تم شراء الهدية بنجاح'
            message = 'عد إلى قسم الإهداء في حسابك لمشاركة رابط الهدية مع المستلم.'
        elif payment.status == 'paid' and payment.customer_package_id and payment.customer_package.status == 'active':
            result = 'success'
            title = 'تم الدفع وتفعيل الباقة'
            message = 'رصيد الغسلات جاهز للاستخدام من حسابك.'
        elif payment.status == 'paid' and payment.booking_id and payment.booking.status in ['accepted', 'completed']:
            result = 'success'
            title = 'تم الدفع وتأكيد الحجز'
            message = 'تم استلام الدفعة بنجاح، وسيظهر الطلب الآن لدى فريق الغسيل.'
        elif payment.status == 'paid':
            title = 'تم الدفع ويحتاج الطلب إلى مراجعة'
            message = 'استلمنا الدفعة، لكن الموعد يحتاج مراجعة من الإدارة. لن يتم تكرار الخصم.'
        elif payment.status == 'refunded':
            result = 'success'
            title = 'تم استرجاع المبلغ'
            message = 'تم رد المبلغ إلى وسيلة الدفع الأصلية. مدة ظهوره تعتمد على البنك.'
        elif payment.status == 'failed':
            title = 'لم تنجح عملية الدفع'
            message = 'لم يتم خصم المبلغ. عد إلى طلباتك واختر موعدًا جديدًا.'
        else:
            result = 'pending'
            title = 'العملية قيد التحقق'
            message = 'لم تصل نتيجة نهائية بعد. تحقق من الطلب بعد قليل.'
    except (PaymentTransaction.DoesNotExist, PaymentVerificationError):
        pass
    return render(request, 'api/payment_result.html', {
        'result': result,
        'title': title,
        'message': message,
        'customer_app_url': settings.CUSTOMER_APP_URL,
    })


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_workers(request):
    if request.method == 'GET':
        workers = User.objects.filter(is_staff=True, is_superuser=False).exclude(
            groups__name=DELETED_WORKERS_GROUP,
        ).order_by('id')
        return Response(ManagerStaffSerializer(workers, many=True).data)
    if not request.data.get('password'):
        return Response({'password': ['كلمة المرور مطلوبة لإضافة عامل.']}, status=400)
    # Reusing a deleted number creates a fresh identity: old access tokens stay invalid.
    with transaction.atomic():
        archived = User.objects.select_for_update().filter(
            username=request.data.get('username'), is_staff=True, is_superuser=False,
            groups__name=DELETED_WORKERS_GROUP,
        ).first()
        if archived:
            archived.username = 'deleted-worker-' + uuid.uuid4().hex
            archived.save(update_fields=['username'])
            serializer = ManagerStaffSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data, status=201)
    serializer = ManagerStaffSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_worker_detail(request, item_id):
    if request.method == 'DELETE':
        with transaction.atomic():
            worker = get_object_or_404(
                User.objects.select_for_update(), pk=item_id,
                is_staff=True, is_superuser=False,
            )
            if worker.groups.filter(name=DELETED_WORKERS_GROUP).exists():
                return Response(status=204)
            worker.is_active = False
            worker.set_unusable_password()
            worker.save(update_fields=['is_active', 'password'])
            group, _ = Group.objects.get_or_create(name=DELETED_WORKERS_GROUP)
            worker.groups.add(group)
            from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
            from rest_framework.authtoken.models import Token
            for token in OutstandingToken.objects.filter(user=worker):
                BlacklistedToken.objects.get_or_create(token=token)
            Token.objects.filter(user=worker).delete()
            LogEntry.objects.create(
                user=request.user, content_type=ContentType.objects.get_for_model(User),
                object_id=str(worker.pk), object_repr=f'حساب العامل #{worker.pk}',
                action_flag=CHANGE, change_message='حذف العامل وإيقاف دخوله مع حفظ السجل السابق.',
            )
        return Response(status=204)
    try:
        worker = User.objects.exclude(groups__name=DELETED_WORKERS_GROUP).get(
            pk=item_id, is_staff=True, is_superuser=False,
        )
    except User.DoesNotExist:
        return Response({'detail': 'العامل غير موجود.'}, status=status.HTTP_404_NOT_FOUND)
    serializer = ManagerStaffSerializer(worker, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsManager])
def manager_ledger(request):
    today = timezone.localdate()
    date_from = parse_date(request.GET.get('from', '')) or today
    date_to = parse_date(request.GET.get('to', '')) or date_from
    if date_to < date_from:
        return Response({'detail': 'تاريخ النهاية يجب أن يكون بعد البداية.'}, status=status.HTTP_400_BAD_REQUEST)

    income = Booking.objects.filter(
        date__range=(date_from, date_to), status='completed'
    ).select_related('service', 'service_group', 'customer')
    expenses = Expense.objects.filter(date__range=(date_from, date_to)).select_related('created_by')

    def total(queryset, method=None):
        if method:
            queryset = queryset.filter(payment_method=method)
        return queryset.aggregate(value=Sum('total_price' if queryset.model is Booking else 'amount'))['value'] or Decimal('0')

    cash_income = total(income, 'cash')
    card_income = total(income, 'card')
    transfer_income = total(income, 'bank_transfer')
    online_income = total(income, 'online')
    cash_expense = total(expenses, 'cash')
    card_expense = total(expenses, 'card')
    transfer_expense = total(expenses, 'bank_transfer')
    online_expense = total(expenses, 'online')
    receipts = cash_income + card_income + transfer_income + online_income
    expense_total = cash_expense + card_expense + transfer_expense + online_expense

    movements = []
    for booking in income:
        if booking.service_items:
            service_name = '، '.join(
                str(item.get('name', '')) for item in booking.service_items
                if isinstance(item, dict) and item.get('name')
            )
        else:
            service_name = ''
        if not service_name:
            service_name = (booking.service.name if booking.service else
                            booking.service_group.name if booking.service_group else 'خدمة')
        movements.append({
            'type': 'income', 'date': booking.date, 'description': f'طلب #{booking.id} - {service_name}',
            'amount': booking.total_price, 'payment_method': booking.payment_method,
        })
    for expense in expenses:
        movements.append({
            'type': 'expense', 'id': expense.id, 'date': expense.date,
            'description': expense.description, 'category': expense.category,
            'amount': expense.amount, 'payment_method': expense.payment_method,
        })
    movements.sort(key=lambda item: (str(item['date']), item.get('id', 0)), reverse=True)

    return Response({
        'from': date_from, 'to': date_to,
        'total_receipts': receipts,
        'total_expenses': expense_total,
        'cash_available': cash_income - cash_expense,
        'net_non_cash': (
            card_income + transfer_income + online_income
        ) - (card_expense + transfer_expense + online_expense),
        'net_total': receipts - expense_total,
        'breakdown': {
            'cash_income': cash_income, 'card_income': card_income,
            'transfer_income': transfer_income, 'online_income': online_income,
            'cash_expenses': cash_expense, 'card_expenses': card_expense,
            'transfer_expenses': transfer_expense, 'online_expenses': online_expense,
        },
        'movements': movements,
    })


@api_view(['GET', 'POST'])
@permission_classes([IsManager])
def manager_expenses(request):
    if request.method == 'GET':
        expenses = Expense.objects.select_related('created_by').order_by('-date', '-id')[:500]
        return Response(ExpenseSerializer(expenses, many=True).data)
    serializer = ExpenseSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    serializer.save(created_by=request.user)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsManager])
def manager_expense_detail(request, item_id):
    try:
        expense = Expense.objects.get(pk=item_id)
    except Expense.DoesNotExist:
        return Response({'detail': 'المصروف غير موجود.'}, status=status.HTTP_404_NOT_FOUND)
    if request.method == 'DELETE':
        expense.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
    serializer = ExpenseSerializer(expense, data=request.data, partial=True)
    serializer.is_valid(raise_exception=True)
    serializer.save()
    return Response(serializer.data)


@api_view(['POST'])
@permission_classes([AllowAny])
def moyasar_webhook_view(request):
    secret = settings.MOYASAR_WEBHOOK_SECRET
    supplied = request.data.get('secret_token', '')
    if not secret or not isinstance(supplied, str) or not constant_time_compare(secret, supplied):
        return Response({'detail': 'Unauthorized'}, status=403)
    if request.data.get('type') not in ['payment_paid', 'payment_failed']:
        return Response({'received': True})
    data = request.data.get('data')
    if not isinstance(data, dict):
        return Response({'detail': 'Invalid payment'}, status=400)
    metadata = data.get('metadata') or {}
    try:
        token = uuid.UUID(str(metadata.get('payment_token')))
        verify_moyasar_transaction(token, data.get('id', ''))
    except (ValueError, TypeError, PaymentTransaction.DoesNotExist, PaymentVerificationError):
        # Non-success lets Moyasar retry delivery after transient verification failures.
        return Response({'detail': 'Payment could not be verified'}, status=503)
    return Response({'received': True})


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def refund_customer_package(request, item_id):
    item = get_object_or_404(CustomerPackage, pk=item_id, customer=request.user)
    try:
        detail = cancel_purchase(actor=request.user, package_id=item.pk)
    except RefundError as exc:
        return Response({'detail': str(exc)}, status=400)
    return Response({'detail': detail})
