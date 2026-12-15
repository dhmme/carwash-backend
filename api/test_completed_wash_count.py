from datetime import date, datetime, timezone as dt_timezone
from unittest.mock import patch
from django.contrib.auth.models import User
from django.test import override_settings
from rest_framework.test import APITestCase
from .models import Booking, Service, ServiceGroup


@override_settings(SECURE_SSL_REDIRECT=False)
class CompletedCarWashCountTests(APITestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser('wash-counter-manager', password='local-test-password')
        self.customer = User.objects.create_user('wash-counter-customer')
        self.cars = ServiceGroup.objects.get(key='car_wash')
        self.furniture = ServiceGroup.objects.get(key='furniture_wash')
        self.service = Service.objects.create(group=self.cars, name='غسيل كامل للعدّاد', price=34)
        self.client.force_authenticate(self.manager)
        self.index = 0

    def booking(self, day=date(2026,12,15), status='completed', **extra):
        self.index += 1
        values = dict(customer=self.customer, service_group=self.cars, service=self.service,
            date=day, time_slot=f'counter-{self.index}', total_price=34,
            status=status, payment_method='cash')
        values.update(extra)
        return Booking.objects.create(**values)

    def dashboard(self, day=date(2026,12,15)):
        with patch('api.views.timezone.localdate',return_value=day):
            response=self.client.get('/api/manager/dashboard/')
        self.assertEqual(response.status_code,200,response.data)
        return response.data

    def test_counts_completed_car_washes_only_not_customers_or_payment_totals(self):
        self.booking()
        self.booking(payment_method='package',total_price=0,package_wash_used=True)
        self.booking(payment_method='online')
        # Old records may predate the service_group field.
        self.booking(service_group=None)
        for state in ['pending','accepted','on_the_way','in_progress','canceled','refund_pending']:
            self.booking(status=state)
        self.booking(service_group=self.furniture,service=None,service_items=[{'name':'كنب','quantity':5}])
        self.booking(service_group=None,service=None)
        before=list(Booking.objects.values())
        data=self.dashboard()
        self.assertEqual(data['month_completed_car_washes'],4)
        self.assertEqual(list(Booking.objects.values()),before)

    def test_month_boundaries_follow_booking_date_and_do_not_count_other_months(self):
        self.booking(day=date(2026,11,30))
        self.booking(day=date(2026,12,1))
        self.booking(day=date(2026,12,31))
        self.booking(day=date(2027,1,1))
        self.assertEqual(self.dashboard()['month_completed_car_washes'],2)
        self.assertEqual(self.dashboard(date(2027,1,1))['month_completed_car_washes'],1)
        self.assertEqual(self.dashboard(date(2027,2,1))['month_completed_car_washes'],0)

    def test_riyadh_month_starts_before_utc_month_changes(self):
        self.booking(day=date(2026,12,31))
        self.booking(day=date(2027,1,1))
        self.booking(day=date(2027,1,2))
        with patch('django.utils.timezone.now',return_value=datetime(2026,12,31,21,30,tzinfo=dt_timezone.utc)):
            response=self.client.get('/api/manager/dashboard/')
        self.assertEqual(response.data['month_completed_car_washes'],2)

    def test_counter_remains_manager_only(self):
        self.client.force_authenticate(self.customer)
        self.assertEqual(self.client.get('/api/manager/dashboard/').status_code,403)
