from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from .models import GiftOrder, CustomerPackage, PackagePlan, Service, ServiceGroup, Booking, BookingTimeSlot
from .payment_services import verify_moyasar_transaction, PaymentVerificationError


@override_settings(SECURE_SSL_REDIRECT=False, MOYASAR_PUBLISHABLE_KEY='pk_test_example', MOYASAR_SECRET_KEY='sk_test_example')
class GiftTests(APITestCase):
    def setUp(self):
        self.sender = User.objects.create_user(username='gift-sender', password='test-pass-123')
        self.recipient = User.objects.create_user(username='gift-recipient', password='test-pass-123')
        self.other = User.objects.create_user(username='gift-other', password='test-pass-123')
        self.service = Service.objects.create(group=ServiceGroup.objects.get(key='car_wash'), name='Full wash', price=34)
        self.plan = PackagePlan.objects.create(name='Four washes', included_service=self.service, washes_count=4, price=99, validity_days=60)
        self.client.force_authenticate(self.sender)

    def create_gift(self, kind='package', **extra):
        data = {'reference': str(uuid4()), 'kind': kind, 'item_id': self.plan.pk if kind == 'package' else self.service.pk, 'sender_name': 'Sender', 'recipient_name': 'Friend', 'message': 'Enjoy your gift'}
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
        gift.purchase.refresh_from_db()
        return payload

    def claim(self, gift, user=None):
        self.client.force_authenticate(user or self.recipient)
        return self.client.post(f'/api/gifts/{gift.token}/claim/')

    def test_unpaid_gift_has_no_share_link_or_usable_balance(self):
        gift, data = self.create_gift()
        self.assertFalse(gift.purchase.usable)
        sent = self.client.get('/api/gifts/').data[0]
        self.assertEqual(sent['share_url'], '')
        self.assertTrue(sent['checkout_url'].startswith('https://www.codecare.sa/pay/'))
        self.assertEqual(self.client.get('/api/customer-packages/').data, [])
        self.assertEqual(self.claim(gift).status_code, 400)
        self.assertEqual(Booking.objects.count(), 0)

    def test_paid_package_can_be_claimed_only_once_and_cannot_be_used_by_sender(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        self.assertEqual(gift.purchase.status, 'gift_ready')
        self.assertEqual(gift.purchase.remaining_washes, 0)
        self.assertEqual(self.claim(gift).status_code, 200)
        self.assertEqual(self.claim(gift).status_code, 200)
        self.assertEqual(self.claim(gift, self.other).status_code, 409)
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.customer_id, self.recipient.pk)
        self.assertEqual(gift.purchase.remaining_washes, 4)
        self.assertTrue(gift.purchase.usable)
        self.client.force_authenticate(self.sender)
        self.assertEqual(self.client.get('/api/customer-packages/').data, [])
        self.client.force_authenticate(self.recipient)
        self.assertTrue(self.client.get('/api/customer-packages/').data[0]['is_gift'])
        self.assertEqual(Booking.objects.count(), 0)

    def test_gift_wash_uses_current_server_price_and_hidden_plan(self):
        gift, _ = self.create_gift('wash', amount='0.01', washes_count=50)
        self.assertEqual(gift.purchase.payment.amount, 34)
        self.assertEqual(gift.purchase.purchase_terms['washes_count'], 1)
        self.assertTrue(gift.purchase.plan.gift_only)
        self.assertNotIn(gift.purchase.plan_id, [p['id'] for p in self.client.get('/api/packages/').data])
        self.assertEqual(self.claim(gift).status_code, 400)
        self.pay(gift)
        self.assertEqual(self.claim(gift).status_code, 200)
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 1)
        self.assertEqual(gift.purchase.purchased_service_id, self.service.pk)

    def test_terms_and_expiry_are_frozen_from_purchase_and_payment(self):
        gift, _ = self.create_gift()
        self.plan.washes_count = 6
        self.plan.price = 129
        self.plan.validity_days = 90
        self.plan.save()
        payload = self.pay(gift)
        expires = gift.purchase.expires_at
        self.claim(gift)
        gift.purchase.remaining_washes = 2
        gift.purchase.save()
        with patch('api.payment_services.fetch_moyasar_payment', return_value=payload):
            verify_moyasar_transaction(gift.purchase.payment.public_token, payload['id'])
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 2)
        self.assertEqual(gift.purchase.expires_at, expires)
        self.assertEqual(gift.purchase.purchase_terms['price'], '99.00')

    def test_wrong_payment_amount_never_releases_gift(self):
        gift, _ = self.create_gift()
        with self.assertRaises(PaymentVerificationError):
            self.pay(gift, amount=1)
        self.assertEqual(self.claim(gift).status_code, 400)

    def test_duplicate_creation_is_idempotent_and_other_user_cannot_reuse_reference(self):
        gift, data = self.create_gift()
        self.assertEqual(self.client.post('/api/gifts/', data, format='json').status_code, 200)
        self.assertEqual(GiftOrder.objects.count(), 1)
        self.client.force_authenticate(self.other)
        self.assertEqual(self.client.post('/api/gifts/', data, format='json').status_code, 409)

    def test_expired_or_revoked_gift_cannot_be_claimed(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        gift.purchase.expires_at = timezone.now() - timedelta(seconds=1)
        gift.purchase.save()
        self.assertEqual(self.claim(gift).status_code, 400)
        gift.purchase.expires_at = timezone.now() + timedelta(days=1)
        gift.purchase.status = 'revoked'
        gift.purchase.save()
        self.assertEqual(self.claim(gift).status_code, 400)

    def test_recipient_cannot_refund_payment_and_sender_can_after_claim(self):
        gift, _ = self.create_gift()
        payload = self.pay(gift)
        self.claim(gift)
        url = f'/api/customer-packages/{gift.purchase_id}/refund/'
        self.assertEqual(self.client.post(url).status_code, 400)
        self.assertEqual(self.client.post(f'/api/gifts/{gift.pk}/refund/').status_code, 404)
        self.client.force_authenticate(self.sender)
        refunded = dict(payload, refunded=9900)
        with patch('api.refunds.fetch_moyasar_payment', return_value=refunded):
            response = self.client.post(f'/api/gifts/{gift.pk}/refund/')
        self.assertEqual(response.status_code, 200, response.data)
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.status, 'revoked')
        self.assertEqual(gift.purchase.remaining_washes, 0)

    def test_unclaimed_paid_gift_can_be_refunded_and_never_claimed_afterward(self):
        gift, _ = self.create_gift()
        payload = self.pay(gift)
        with patch('api.refunds.fetch_moyasar_payment', return_value=dict(payload, refunded=9900)):
            response = self.client.post(f'/api/gifts/{gift.pk}/refund/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.claim(gift).status_code, 400)

    def test_checkout_and_callback_reuse_verified_wallet_flow(self):
        gift, _ = self.create_gift()
        response = self.client.get(f'/api/payments/{gift.purchase.payment.public_token}/checkout/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('applepay', response.context['payment_config']['methods'])
        payload = self.pay(gift)
        with patch('api.payment_services.fetch_moyasar_payment', return_value=payload):
            response = self.client.get(f'/api/payments/{gift.purchase.payment.public_token}/callback/?id={payload["id"]}')
        self.assertContains(response, 'تم شراء الهدية بنجاح')

    def test_catalog_excludes_archived_inactive_and_non_car_services(self):
        self.plan.is_archived = True
        self.plan.save()
        catalog = self.client.get('/api/gifts/catalog/').data
        self.assertNotIn(self.plan.pk, [p['id'] for p in catalog['packages']])
        self.assertIn(self.service.pk, [p['id'] for p in catalog['washes']])
        self.assertEqual(self.client.post('/api/gifts/', {'reference': str(uuid4()), 'kind': 'package', 'item_id': self.plan.pk, 'sender_name': 'x'}, format='json').status_code, 404)

    def test_preview_does_not_disclose_payer_or_payment_details(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        self.client.force_authenticate(None)
        data = self.client.get(f'/api/gifts/{gift.token}/').data
        for key in ['checkout_url', 'share_url', 'amount', 'customer', 'sender_id', 'recipient_id']:
            self.assertNotIn(key, data)
        self.assertEqual(self.client.post(f'/api/gifts/{gift.token}/claim/').status_code, 401)

    def test_redeemed_wash_uses_normal_booking_and_cancellation_rules(self):
        gift, _ = self.create_gift('wash')
        self.pay(gift)
        self.claim(gift)
        gift.purchase.refresh_from_db()
        expiry = gift.purchase.expires_at
        slot = BookingTimeSlot.objects.filter(group=self.service.group, is_active=True).first()
        data = {'service': self.service.pk, 'service_group': self.service.group_id,
                'date': str(timezone.localdate() + timedelta(days=1)), 'time_slot': slot.label,
                'customer_name': 'Recipient', 'customer_phone': '0551234567',
                'address_text': 'Unaizah', 'payment_method': 'cash', 'customer_package': gift.purchase_id}
        response = self.client.post('/api/bookings/', data, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        booking_id = response.data['id']
        self.assertEqual(response.data['total_price'], '0.00')
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 0)
        self.client.force_authenticate(self.sender)
        with patch('api.refunds.post_refund') as post:
            self.assertEqual(self.client.post(f'/api/gifts/{gift.pk}/refund/').status_code, 400)
            post.assert_not_called()
        self.client.force_authenticate(self.recipient)
        response = self.client.post(f'/api/bookings/{booking_id}/cancel/')
        self.assertEqual(response.status_code, 200, response.data)
        gift.purchase.refresh_from_db()
        self.assertEqual(gift.purchase.remaining_washes, 1)
        self.assertEqual(gift.purchase.expires_at, expiry)

    def test_paid_gift_payer_deletion_preserves_financial_history_after_claim(self):
        gift, _ = self.create_gift()
        self.pay(gift)
        self.claim(gift)
        manager = User.objects.create_superuser('gift-manager', password='test-pass-123')
        self.client.force_authenticate(manager)
        response = self.client.post(f'/api/manager/customers/{self.sender.pk}/delete/', {'confirm_phone': self.sender.username, 'reason': 'Requested deletion'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['history_preserved'])
        gift.refresh_from_db()
        self.assertEqual(gift.claimed_by_id, self.recipient.pk)

    def test_gift_catalog_is_public_but_creation_requires_login(self):
        self.client.force_authenticate(None)
        response = self.client.get('/api/gifts/catalog/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['version'], 1)
        self.assertEqual(self.client.post('/api/gifts/', {}, format='json').status_code, 401)
