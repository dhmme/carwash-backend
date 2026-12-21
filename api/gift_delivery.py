"""Bind gifts to their intended account; a link also proves delivery for new accounts."""
import re
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from .booking_availability import lock_shared_team
from .models import CustomerPackage, GiftOrder


class GiftDeliveryError(Exception):
    pass


def normalize_gift_phone(value):
    value = str(value).translate(str.maketrans('٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹', '01234567890123456789'))
    value = re.sub(r'[\s()\-]', '', value)
    if value.startswith('+966'):
        value = '0' + value[4:]
    elif value.startswith('00966'):
        value = '0' + value[5:]
    elif value.startswith('966'):
        value = '0' + value[3:]
    elif re.fullmatch(r'5[0-9]{8}', value):
        value = '0' + value
    if not re.fullmatch(r'05[0-9]{8}', value):
        raise ValueError('أدخل رقم جوال المستلم بشكل صحيح، مثل 05xxxxxxxx.')
    return value


def recipient_account(phone):
    aliases = [phone, phone[1:], '966' + phone[1:], '+966' + phone[1:], '00966' + phone[1:]]
    matches = list(User.objects.filter(username__in=aliases, is_active=True, is_staff=False, is_superuser=False)[:2])
    if len(matches) > 1:
        raise GiftDeliveryError('رقم المستلم مرتبط بأكثر من حساب. تواصل مع الدعم لتحديد الحساب الصحيح.')
    return matches[0] if matches else None


def _deliver_locked(gift, purchase, payment, user):
    """Caller holds the shared mutex and purchase row; never lock a User here."""
    if gift.claimed_by_id:
        if gift.claimed_by_id != user.pk:
            raise GiftDeliveryError('هذه الهدية تخص حسابًا آخر.')
        return purchase
    if gift.recipient_account_id and gift.recipient_account_id != user.pk:
        raise GiftDeliveryError('هذه الهدية مرتبطة بحساب المستلم.')
    if gift.recipient_phone:
        try:
            matches = normalize_gift_phone(user.username) == gift.recipient_phone
        except ValueError:
            matches = False
        if not matches:
            raise GiftDeliveryError('ادخل بحساب رقم الجوال الذي أُرسلت له الهدية.')
    if not user.is_active or user.is_staff or user.is_superuser:
        raise GiftDeliveryError('الهدية متاحة لحساب المستلم فقط.')
    if payment.status != 'paid' or purchase.status != 'gift_ready' or not purchase.expires_at or purchase.expires_at <= timezone.now():
        raise GiftDeliveryError('الهدية غير متاحة حاليًا أو انتهت صلاحيتها.')
    purchase.customer = user
    purchase.status = 'active'
    purchase.remaining_washes = purchase.purchase_terms['washes_count']
    purchase.save(update_fields=['customer', 'status', 'remaining_washes'])
    gift.recipient_account = user
    gift.claimed_by = user
    gift.claimed_at = timezone.now()
    gift.save(update_fields=['recipient_account', 'claimed_by', 'claimed_at'])
    return purchase


def deliver_paid_gift(purchase, payment):
    """Called by verified settlement under its existing transaction and locks."""
    gift = GiftOrder.objects.select_for_update(of=('self',)).select_related('recipient_account').get(purchase=purchase)
    if gift.recipient_account_id:
        try:
            _deliver_locked(gift, purchase, payment, gift.recipient_account)
        except GiftDeliveryError:
            # An inactive/changed account cannot receive it automatically. Keep the
            # paid gift ready and its financial history intact for support.
            pass


def deliver_from_link(user, token):
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        lock_shared_team()
        gift = GiftOrder.objects.get(token=token)
        purchase = CustomerPackage.objects.select_for_update(of=('self',)).select_related('payment', 'plan').get(pk=gift.purchase_id)
        gift = GiftOrder.objects.select_for_update().get(pk=gift.pk)
        return _deliver_locked(gift, purchase, purchase.payment, user)


def deliver_bound_gifts(user):
    # Existing accounts are fixed at purchase. A later registrant cannot collect
    # gifts by merely typing somebody else's number: new accounts need the shared
    # gift link, which the app applies automatically after login.
    tokens = list(GiftOrder.objects.filter(recipient_account=user, claimed_at__isnull=True,
        purchase__status='gift_ready', purchase__payment__status='paid',
        purchase__expires_at__gt=timezone.now()).values_list('token', flat=True))
    for token in tokens:
        try:
            deliver_from_link(user, token)
        except (GiftDeliveryError, GiftOrder.DoesNotExist):
            continue
