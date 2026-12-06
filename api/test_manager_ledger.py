from decimal import Decimal
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from .models import Booking, Service, ServiceGroup


@override_settings(SECURE_SSL_REDIRECT=False)
class ManagerLedgerRegressionTests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser('ledger-manager', password='local-test-password')
        self.customer = User.objects.create_user('ledger-customer')
        self.group = ServiceGroup.objects.get(key='furniture_wash')
        self.client.force_authenticate(self.manager)

    def test_completed_multi_item_booking_without_single_service_loads_ledger(self):
        booking = Booking.objects.create(customer=self.customer, service_group=self.group,
            service=None, service_items=[{'name': 'كنب', 'quantity': 2}, {'name': 'سجاد', 'quantity': 3}],
            date=timezone.localdate(), time_slot='4 مساءً', total_price=Decimal('175'),
            status='completed', payment_method='cash')
        before = list(Booking.objects.values())
        response = self.client.get('/api/manager/ledger/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['total_receipts'], Decimal('175'))
        description = response.data['movements'][0]['description']
        self.assertIn('كنب', description)
        self.assertIn('سجاد', description)
        self.assertEqual(list(Booking.objects.values()), before)

    def test_legacy_single_service_and_empty_service_booking_preserve_totals(self):
        service = Service.objects.create(group=self.group, name='غسيل كنب', price=50)
        for index, (svc, amount) in enumerate([(service, 50), (None, 25)]):
            Booking.objects.create(customer=self.customer, service_group=self.group,
                service=svc, date=timezone.localdate(), time_slot=f'{4+index} مساءً', total_price=amount,
                status='completed', payment_method='online')
        response = self.client.get('/api/manager/ledger/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['total_receipts'], 75)
        descriptions = ' '.join(m['description'] for m in response.data['movements'])
        self.assertIn(service.name, descriptions)
        self.assertIn(self.group.name, descriptions)
