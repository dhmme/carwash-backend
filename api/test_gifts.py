from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from .models import GiftOrder, CustomerPackage, PackagePlan, Service, ServiceGroup, Booking, BookingTimeSlot
from .payment_services import verify_moyasar_transaction, PaymentVerificationError
from .refunds import cancel_purchase, RefundError


@override_settings(SECURE_SSL_REDIRECT=False, MOYASAR_PUBLISHABLE_KEY='pk_test_example', MOYASAR_SECRET_KEY='sk_test_example')
class GiftTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.sender = User.objects.create_user(username='0551000001', password='test-pass-123')
        self.recipient = User.objects.create_user(username='0551000002', password='test-pass-123')
        self.other = User.objects.create_user(username='0551000003', password='test-pass-123')
        self.service = Service.objects.create(group=ServiceGroup.objects.get(key='car_wash'), name='Full wash', price=34)
        self.plan = PackagePlan.objects.create(name='Four washes', included_service=self.service, washes_count=4, price=99, validity_days=60)
        self.client.force_authenticate(self.sender)

    def create_gift(self, kind='package', **extra):
        data = {'reference': str(uuid4()), 'kind': kind, 'item_id': self.plan.pk if kind == 'package' else self.service.pk,
                'sender_name': 'Sender', 'recipient_name': 'Friend', 'recipient_phone': self.recipient.username, 'message': 'Enjoy your gift'}
        data.update(extra)
        result = self.client.post('/api/gifts/', data, format='json')
        self.assertEqual(result.status_code, 201, result.data)
        return GiftOrder.objects.get(pk=result.data['id']), data

    def pay(self, gift, **extra):
        payment = gift.purchase.payment
        payload = {'id': str(uuid4()), 'status': 'paid', 'amount': int(payment.amount * 100), 'currency': 'SAR', 'metadata': {'customer_package_id': str(gift.purchase_id)}}
        payload.update(extra)
        with patch('api.payment_services.fetch_moyasar_payment', return_value=payload):
            verify_moyasar_transaction(payment.public_token, payload['id'])
        gift.refresh_from_db()
        gift.purchase.refresh_from_db()
        return payload

    def claim(self, gift, user=None):
        self.client.force_authenticate(user or self.recipient)
        return self.client.post(f'/api/gifts/{gift.token}/claim/')

    def test_unpaid_gift_has_no_share_link_or_usable_balance(self):
        gift, _ = self.create_gift()
        self.assertFalse(gift.purchase.usable)
        sent = self.client.get('/api/gifts/').data[0]
        self.assertEqual(sent['share_url'], '')
        self.assertTrue(sent['checkout_url'].startswith('https://www.codecare.sa/pay/'))
        self.assertEqual(self.client.get('/api/customer-packages/').data, [])
        self.assertEqual(self.claim(gift).status_code, 403)
        self.assertEqual(Booking.objects.count(), 0)

    def test_existing_recipient_receives_paid_gift_without_link_or_manual_claim(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        self.assertEqual(gift.claimed_by_id, self.recipient.pk)
        self.assertEqual(gift.purchase.customer_id, self.recipient.pk)
        self.assertEqual(gift.purchase.remaining_washes, 4)
        self.assertTrue(gift.purchase.usable)
        self.client.force_authenticate(self.recipient)
        self.assertEqual(self.client.get('/api/gifts/received/').data[0]['id'], gift.pk)
        self.assertTrue(self.client.get('/api/customer-packages/').data[0]['is_gift'])
        self.client.force_authenticate(self.sender)
        self.assertEqual(self.client.get('/api/customer-packages/').data, [])
        self.assertTrue(self.client.get('/api/gifts/').data[0]['share_url'])
        self.assertEqual(Booking.objects.count(), 0)

    def test_new_recipient_registers_and_gift_link_adds_balance_without_a_code(self):
        phone = '0551000004'
        gift, _ = self.create_gift(recipient_phone=phone)
        self.pay(gift)
        self.assertEqual(gift.purchase.status, 'gift_ready')
        self.assertEqual(gift.purchase.remaining_washes, 0)
        self.client.force_authenticate(None)
        response = self.client.post('/api/auth/register/', {'username': phone, 'name': 'New recipient', 'email': 'gift-new@example.com', 'password': 'Strong!recipient937'}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + response.data['access'])
        # Unverified registration alone must not disclose waiting gifts. The shared
        # WhatsApp link is consumed automatically by the app after normal login.
        self.assertEqual(self.client.get('/api/customer-packages/').data, [])
        response = self.client.post(f'/api/gifts/{gift.token}/claim/')
        self.assertEqual(response.status_code, 200, response.data)
        gift.purchase.refresh_from_db()
        self.assertTrue(gift.purchase.usable)
        self.assertEqual(gift.purchase.customer.username, phone)

    def test_wrong_number_cannot_collect_gift_even_with_link(self):
        gift, _ = self.create_gift(recipient_phone='0551000004')
        self.pay(gift)
        self.assertEqual(self.claim(gift, self.other).status_code, 403)
        self.assertEqual(self.client.get('/api/gifts/received/').data, [])
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 0)

    def test_repeated_link_and_payment_callbacks_do_not_reset_used_balance(self):
        gift, _ = self.create_gift()
        payload = self.pay(gift)
        expires = gift.purchase.expires_at
        gift.purchase.remaining_washes = 2
        gift.purchase.save()
        for _ in range(2):
            self.assertEqual(self.claim(gift).status_code, 200)
        self.assertEqual(self.claim(gift, self.other).status_code, 403)
        with patch('api.payment_services.fetch_moyasar_payment', return_value=payload):
            verify_moyasar_transaction(gift.purchase.payment.public_token, payload['id'])
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 2)
        self.assertEqual(gift.purchase.expires_at, expires)

    def test_gift_wash_uses_server_price_and_hidden_plan(self):
        gift, _ = self.create_gift('wash', amount='0.01', washes_count=50)
        self.assertEqual(gift.purchase.payment.amount, 34)
        self.assertEqual(gift.purchase.purchase_terms['washes_count'], 1)
        self.assertTrue(gift.purchase.plan.gift_only)
        self.assertNotIn(gift.purchase.plan_id, [p['id'] for p in self.client.get('/api/packages/').data])
        self.pay(gift)
        self.assertEqual(gift.purchase.remaining_washes, 1)
        self.assertEqual(gift.purchase.purchased_service_id, self.service.pk)

    def test_phone_formats_are_normalized_to_same_intended_account(self):
        for phone in ['+966551000002', '966551000002', '٠٥٥١٠٠٠٠٠٢', '055 100 0002']:
            gift, _ = self.create_gift(recipient_phone=phone, recipient_account=self.other.pk)
            self.assertEqual(gift.recipient_phone, self.recipient.username)
            self.assertEqual(gift.recipient_account_id, self.recipient.pk)
        for phone in ['12345', '+971551000002', '055abc0002', '']:
            result = self.client.post('/api/gifts/', {'reference': str(uuid4()), 'kind': 'wash', 'item_id': self.service.pk, 'sender_name': 'Sender', 'recipient_phone': phone}, format='json')
            self.assertEqual(result.status_code, 400)

    def test_terms_and_expiry_frozen_from_purchase_and_payment(self):
        gift, _ = self.create_gift()
        self.plan.washes_count = 6
        self.plan.price = 129
        self.plan.save()
        self.pay(gift)
        self.assertEqual(gift.purchase.remaining_washes, 4)
        self.assertEqual(gift.purchase.purchase_terms['price'], '99.00')

    def test_wrong_payment_amount_never_releases_gift(self):
        gift, _ = self.create_gift()
        with self.assertRaises(PaymentVerificationError):
            self.pay(gift, amount=1)
        gift.refresh_from_db()
        self.assertIsNone(gift.claimed_by_id)
        self.assertEqual(self.claim(gift).status_code, 403)

    def test_idempotency_reference_cannot_change_recipient(self):
        gift, data = self.create_gift()
        self.assertEqual(self.client.post('/api/gifts/', data, format='json').status_code, 200)
        self.assertEqual(GiftOrder.objects.count(), 1)
        data['recipient_phone'] = self.other.username
        self.assertEqual(self.client.post('/api/gifts/', data, format='json').status_code, 409)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post('/api/gifts/', data, format='json').status_code, 409)

    def test_expired_or_revoked_gift_cannot_be_delivered(self):
        gift, _ = self.create_gift(recipient_phone='0551000004')
        self.pay(gift)
        user = User.objects.create_user(username='0551000004', password='test-pass-123')
        gift.purchase.expires_at = timezone.now() - timedelta(seconds=1)
        gift.purchase.save()
        self.assertEqual(self.claim(gift, user).status_code, 403)
        gift.purchase.expires_at = timezone.now() + timedelta(days=1)
        gift.purchase.status = 'revoked'
        gift.purchase.save()
        self.assertEqual(self.claim(gift, user).status_code, 403)

    def test_gifts_cannot_be_refunded_through_any_purchase_path(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        self.client.force_authenticate(self.recipient)
        with patch('api.refunds.post_refund') as post, patch('api.refunds.fetch_moyasar_payment') as fetch:
            self.assertEqual(self.client.post(f'/api/gifts/{gift.pk}/refund/').status_code, 404)
            self.assertEqual(self.client.post(f'/api/customer-packages/{gift.purchase_id}/refund/').status_code, 400)
            for actor in [self.recipient, self.sender]:
                with self.assertRaises(RefundError):
                    cancel_purchase(actor=actor, package_id=gift.purchase_id, manager=True)
            post.assert_not_called()
            fetch.assert_not_called()

    def test_preview_does_not_expose_new_gift_to_wrong_account(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f'/api/gifts/{gift.token}/').status_code, 401)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.get(f'/api/gifts/{gift.token}/').status_code, 403)
        self.client.force_authenticate(self.recipient)
        response = self.client.get(f'/api/gifts/{gift.token}/')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('recipient_phone', response.data)
        self.assertNotIn('amount', response.data)

    def test_legacy_gift_links_remain_usable(self):
        gift, _ = self.create_gift()
        GiftOrder.objects.filter(pk=gift.pk).update(recipient_phone='', recipient_account=None)
        gift.refresh_from_db()
        self.pay(gift)
        self.assertEqual(gift.purchase.status, 'gift_ready')
        self.assertEqual(self.claim(gift).status_code, 200)
        self.assertEqual(self.claim(gift, self.other).status_code, 403)

    def test_redeemed_wash_keeps_booking_and_cancellation_rules(self):
        gift, _ = self.create_gift('wash')
        self.pay(gift)
        expiry = gift.purchase.expires_at
        self.client.force_authenticate(self.recipient)
        slot = BookingTimeSlot.objects.filter(group=self.service.group, is_active=True).first()
        data = {'service': self.service.pk, 'service_group': self.service.group_id,
                'date': str(timezone.localdate() + timedelta(days=1)), 'time_slot': slot.label,
                'customer_name': 'Recipient', 'customer_phone': self.recipient.username,
                'address_text': 'Unaizah', 'payment_method': 'cash', 'customer_package': gift.purchase_id}
        response = self.client.post('/api/bookings/', data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['total_price'], '0.00')
        booking_id = response.data['id']
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 0)
        self.assertEqual(self.client.post(f'/api/bookings/{booking_id}/cancel/').status_code, 200)
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 1)
        self.assertEqual(gift.purchase.expires_at, expiry)

    def test_addressed_recipient_deletion_preserves_history_before_payment(self):
        gift, _ = self.create_gift()
        manager = User.objects.create_superuser('gift-manager', password='test-pass-123')
        self.client.force_authenticate(manager)
        response = self.client.post(f'/api/manager/customers/{self.recipient.pk}/delete/', {'confirm_phone': self.recipient.username, 'reason': 'Requested deletion'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['history_preserved'])
        self.pay(gift)
        self.assertEqual(gift.purchase.status, 'gift_ready')
        self.assertIsNone(gift.claimed_by_id)

    def test_gift_catalog_is_public_but_purchase_requires_login(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get('/api/gifts/catalog/').data['version'], 2)
        self.assertEqual(self.client.post('/api/gifts/', {}, format='json').status_code, 401)

    def test_gift_notification_names_sender_and_is_acknowledged_once(self):
        gift, _ = self.create_gift(sender_name='Mohammed')
        self.pay(gift)
        balance = gift.purchase.remaining_washes
        expiry = gift.purchase.expires_at
        self.client.force_authenticate(self.recipient)
        rows = self.client.get('/api/gifts/received/').data
        self.assertEqual(rows[0]['sender_name'], 'Mohammed')
        self.assertTrue(rows[0]['is_new'])
        owned = self.client.get('/api/customer-packages/').data[0]
        self.assertEqual(owned['gift_sender_name'], 'Mohammed')
        self.assertEqual(owned['status'], 'active')
        self.assertEqual(owned['remaining_washes'], 4)
        response = self.client.post('/api/gifts/seen/', {'gift_ids': [gift.pk]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        gift.refresh_from_db()
        first_seen = gift.recipient_notified_at
        self.assertIsNotNone(first_seen)
        self.client.post('/api/gifts/seen/', {'gift_ids': [gift.pk]}, format='json')
        gift.refresh_from_db()
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.recipient_notified_at, first_seen)
        self.assertFalse(self.client.get('/api/gifts/received/').data[0]['is_new'])
        self.assertEqual(gift.purchase.remaining_washes, balance)
        self.assertEqual(gift.purchase.expires_at, expiry)

    def test_other_account_and_sender_cannot_mark_recipient_notification_seen(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        for actor in [self.sender, self.other]:
            self.client.force_authenticate(actor)
            response = self.client.post('/api/gifts/seen/', {'gift_ids': [gift.pk]}, format='json')
            self.assertEqual(response.status_code, 404)
        gift.refresh_from_db()
        self.assertIsNone(gift.recipient_notified_at)
        self.client.force_authenticate(self.recipient)
        self.assertEqual(self.client.post('/api/gifts/seen/', {'gift_ids': []}, format='json').status_code, 400)

    def test_gift_package_coexists_with_purchased_packages_in_recipient_account(self):
        ordinary = CustomerPackage.objects.create(customer=self.recipient, plan=self.plan, status='active',
            remaining_washes=2, activated_at=timezone.now(), expires_at=timezone.now()+timedelta(days=60))
        gift, _ = self.create_gift()
        self.pay(gift)
        self.client.force_authenticate(self.recipient)
        response = self.client.get('/api/customer-packages/')
        self.assertEqual(response['Cache-Control'], 'no-store')
        packages = {p['id']: p for p in response.data}
        self.assertEqual(set(packages), {ordinary.pk, gift.purchase_id})
        self.assertEqual(packages[gift.purchase_id]['gift_sender_name'], 'Sender')
        self.assertEqual(packages[gift.purchase_id]['effective_status'], 'active')
        self.assertEqual(packages[gift.purchase_id]['remaining_washes'], 4)
        self.assertFalse(packages[ordinary.pk]['is_gift'])
        self.assertEqual(packages[ordinary.pk]['gift_sender_name'], '')
        self.assertEqual(packages[ordinary.pk]['remaining_washes'], 2)
