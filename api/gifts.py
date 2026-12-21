"""Gift ownership is separate from the payer; existing verified checkout is reused."""
from datetime import timedelta
from decimal import Decimal
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from .booking_availability import lock_shared_team
from .models import CustomerPackage, GiftOrder, PackagePlan, PaymentMethod, PaymentTransaction, Service
from .payment_services import moyasar_mode, expire_stale_payments
from .permissions import IsManager
from .gift_delivery import GiftDeliveryError, normalize_gift_phone, recipient_account, deliver_from_link, deliver_bound_gifts


class GiftPreviewThrottle(AnonRateThrottle):
    rate = '30/min'


class GiftInput(serializers.Serializer):
    reference = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=['wash', 'package'])
    item_id = serializers.IntegerField(min_value=1)
    sender_name = serializers.CharField(max_length=80)
    recipient_phone = serializers.CharField(max_length=30)

    def validate_recipient_phone(self, value):
        try:
            return normalize_gift_phone(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc

    recipient_name = serializers.CharField(max_length=80, required=False, allow_blank=True, default='')
    message = serializers.CharField(max_length=300, required=False, allow_blank=True, default='')


def state(gift):
    p = gift.purchase
    payment = p.payment
    if payment.status == 'refunded' or p.status in ['revoked', 'rejected']:
        return 'refunded' if payment.status == 'refunded' else 'revoked'
    if p.status == 'refund_pending':
        return 'refund_pending'
    if payment.status != 'paid':
        return payment.status
    if p.expires_at and p.expires_at <= timezone.now():
        return 'expired'
    return 'claimed' if gift.claimed_at else 'ready'


def gift_data(gift, private=False):
    p = gift.purchase
    result = {
        'id': gift.pk, 'kind': gift.kind, 'sender_name': gift.sender_name,
        'recipient_name': gift.recipient_name, 'message': gift.message,
        'name': p.purchase_terms['name'], 'washes_count': p.purchase_terms['washes_count'],
        'validity_days': p.purchase_terms['validity_days'], 'expires_at': p.expires_at,
        'status': state(gift), 'claimed_at': gift.claimed_at,
    }
    if private:
        result.update({
            'amount': str(p.payment.amount), 'created_at': gift.created_at,
            'recipient_phone': gift.recipient_phone,
            'share_url': f'{settings.CUSTOMER_APP_URL.rstrip("/")}/?gift={gift.token}' if state(gift) in ['ready', 'claimed'] else '',
            'checkout_url': f'{settings.PAYMENT_CHECKOUT_ORIGIN}/pay/{p.payment.public_token}/checkout/' if p.payment.status == 'pending' else '',
        })
    return result


@api_view(['GET'])
@permission_classes([AllowAny])
def gift_catalog(request):
    available = moyasar_mode() != 'disabled' and PaymentMethod.objects.filter(code='online', is_active=True, requires_gateway=True).exists()
    washes = Service.objects.filter(is_active=True, group__key='car_wash', group__is_active=True, allows_quantity=False, price__gt=0)
    plans = PackagePlan.objects.filter(is_active=True, is_archived=False, gift_only=False, price__gt=0, washes_count__gt=0, validity_days__gt=0, included_service__is_active=True, included_service__group__key='car_wash', included_service__group__is_active=True)
    return Response({'version': 2, 'revision': '20261221.notify1', 'available': available,
        'washes': [{'id': p.pk, 'name': p.name, 'price': str(p.price), 'washes_count': 1, 'validity_days': 60} for p in washes],
        'packages': [{'id': p.pk, 'name': p.name, 'price': str(p.price), 'washes_count': p.washes_count, 'validity_days': p.validity_days} for p in plans]})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def gifts(request):
    expire_stale_payments()
    if request.method == 'GET':
        rows = GiftOrder.objects.filter(sender=request.user).select_related('purchase__payment', 'purchase__plan').order_by('-id')[:100]
        return Response([gift_data(g, True) for g in rows])
    data = GiftInput(data=request.data)
    data.is_valid(raise_exception=True)
    data = data.validated_data
    with transaction.atomic():
        get_object_or_404(User.objects.select_for_update(), pk=request.user.pk, is_active=True)
        lock_shared_team()
        existing = GiftOrder.objects.filter(reference=data['reference']).select_related('purchase__payment', 'purchase__plan').first()
        if existing:
            if existing.sender_id != request.user.pk:
                return Response({'detail': 'مرجع الطلب مستخدم.'}, status=409)
            original_id = existing.purchase.plan_id if existing.kind == 'package' else existing.purchase.purchased_service_id
            if existing.kind != data['kind'] or original_id != data['item_id'] or existing.recipient_phone != data['recipient_phone']:
                return Response({'detail': 'مرجع الطلب مرتبط بهدية أخرى.'}, status=409)
            return Response(gift_data(existing, True))
        if moyasar_mode() == 'disabled' or not PaymentMethod.objects.filter(code='online', is_active=True, requires_gateway=True).exists():
            return Response({'detail': 'الدفع الإلكتروني غير متاح حاليًا.'}, status=400)
        if data['kind'] == 'package':
            plan = get_object_or_404(PackagePlan.objects.select_for_update(), pk=data['item_id'], is_active=True, is_archived=False, gift_only=False, price__gt=0, washes_count__gt=0, validity_days__gt=0, included_service__is_active=True, included_service__group__key='car_wash', included_service__group__is_active=True)
        else:
            service = get_object_or_404(Service.objects.select_for_update(), pk=data['item_id'], is_active=True, group__key='car_wash', group__is_active=True, allows_quantity=False, price__gt=0)
            plan, _ = PackagePlan.objects.get_or_create(gift_only=True, included_service=service, defaults={'name': 'هدية غسلة', 'washes_count': 1, 'price': service.price, 'validity_days': 60, 'is_active': False, 'is_archived': True})
        try:
            account = recipient_account(data['recipient_phone'])
        except GiftDeliveryError as exc:
            return Response({'detail': str(exc)}, status=400)
        item = CustomerPackage(customer=request.user, plan=plan, payment_method='online')
        if data['kind'] == 'wash':
            item.plan_snapshot = {'name': f'هدية: {service.name}', 'washes_count': 1, 'price': str(service.price), 'validity_days': 60, 'included_service_name': service.name}
            item.included_service_snapshot = service
        item.save()
        PaymentTransaction.objects.create(customer_package=item, amount=Decimal(item.purchase_terms['price']), expires_at=timezone.now() + timedelta(minutes=30))
        gift = GiftOrder.objects.create(sender=request.user, purchase=item, reference=data['reference'], kind=data['kind'], sender_name=data['sender_name'], recipient_name=data['recipient_name'], recipient_phone=data['recipient_phone'], recipient_account=account, message=data['message'])
    return Response(gift_data(gift, True), status=201)


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([GiftPreviewThrottle])
def gift_preview(request, token):
    gift = get_object_or_404(GiftOrder.objects.select_related('purchase__payment', 'purchase__plan'), token=token)
    if gift.recipient_phone:
        if not request.user.is_authenticated:
            return Response({'detail': 'سجّل الدخول بحساب المستلم.'}, status=401)
        try:
            matches = normalize_gift_phone(request.user.username) == gift.recipient_phone
        except ValueError:
            matches = False
        if not matches or (gift.recipient_account_id and gift.recipient_account_id != request.user.pk):
            return Response({'detail': 'هذه الهدية تخص حساب المستلم.'}, status=403)
    if state(gift) not in ['ready', 'claimed']:
        return Response({'detail': 'الهدية غير متاحة للتفعيل.'}, status=400)
    response = Response(gift_data(gift))
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def gift_claim(request, token):
    try:
        purchase = deliver_from_link(request.user, token)
    except GiftOrder.DoesNotExist:
        return Response({'detail': 'الهدية غير موجودة.'}, status=404)
    except GiftDeliveryError as exc:
        return Response({'detail': str(exc)}, status=403)
    return Response({'detail': 'الهدية موجودة في حسابك. اختر موعدك من طلب الخدمات.', 'customer_package_id': purchase.pk})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def received_gifts(request):
    deliver_bound_gifts(request.user)
    rows = GiftOrder.objects.filter(claimed_by=request.user, purchase__status='active',
        purchase__remaining_washes__gt=0, purchase__expires_at__gt=timezone.now()).select_related('purchase__payment', 'purchase__plan').order_by('-id')[:100]
    response = Response([dict(gift_data(g), remaining_washes=g.purchase.remaining_washes, is_new=g.recipient_notified_at is None) for g in rows])
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['GET'])
@permission_classes([IsManager])
def manager_gifts(request):
    rows = GiftOrder.objects.select_related('purchase__payment', 'purchase__plan').order_by('-id')[:200]
    return Response([dict(gift_data(g, True), sender_id=g.sender_id, recipient_id=g.claimed_by_id) for g in rows])


class GiftSeenInput(serializers.Serializer):
    gift_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False, max_length=100)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def gift_notifications_seen(request):
    data = GiftSeenInput(data=request.data)
    data.is_valid(raise_exception=True)
    ids = set(data.validated_data['gift_ids'])
    with transaction.atomic():
        owned = GiftOrder.objects.filter(pk__in=ids, claimed_by=request.user)
        if owned.count() != len(ids):
            return Response({'detail': 'الهدية غير موجودة في حسابك.'}, status=404)
        owned.filter(recipient_notified_at__isnull=True).update(recipient_notified_at=timezone.now())
    return Response({'seen': True})
