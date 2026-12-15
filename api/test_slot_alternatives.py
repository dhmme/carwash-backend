from datetime import time, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework import serializers
from rest_framework.test import APITestCase
from . import test_shared_availability as fixtures
from .booking_availability import shared_booked_labels
from .models import Booking, BookingTimeSlot, PaymentTransaction, Invoice
from .serializers import BookingSerializer, past_booking_slots
from .payment_services import expire_stale_payments


@override_settings(SECURE_SSL_REDIRECT=False)
class SlotAlternativeTests(APITestCase):
    setUp = fixtures.SharedAvailabilityTests.setUp
    reserve = fixtures.SharedAvailabilityTests.reserve
    car_payload = fixtures.SharedAvailabilityTests.car_payload
    furniture_payload = fixtures.SharedAvailabilityTests.furniture_payload

    def labels(self, group, hour=16):
        return list(BookingTimeSlot.objects.filter(group=group, start_time__in=[time(hour),time(hour,10),time(hour,20)]).values_list('label', flat=True))

    def test_all_four_windows_each_allow_only_one_booking_across_services(self):
        self.client.force_authenticate(self.other)
        for hour in (16, 18, 20, 22):
            label = BookingTimeSlot.objects.get(group=self.cars,start_time=time(hour,10)).label
            booking = self.reserve(time_slot=label)
            before = list(Booking.objects.values())
            for group in (self.cars, self.furniture):
                occupied = shared_booked_labels(self.day, group)
                self.assertTrue(set(self.labels(group,hour)).issubset(occupied))
                self.assertFalse(set(self.labels(group, 18 if hour==16 else 16)) & set(occupied))
            payload = self.furniture_payload()
            for alt in self.labels(self.furniture,hour):
                response = self.client.post('/api/bookings/', {**payload,'time_slot':alt},format='json')
                self.assertEqual(response.status_code,400,response.data)
            self.assertEqual(list(Booking.objects.values()), before)
            booking.status='canceled';booking.save(update_fields=['status'])

    def test_old_current_and_future_bookings_are_unchanged_and_hide_alternatives(self):
        for offset in (0,1,2):
            self.reserve(date=timezone.localdate()+timedelta(days=offset))
        before=list(Booking.objects.values())
        for booking in Booking.objects.all():
            for group in (self.cars,self.furniture):
                self.assertTrue(set(self.labels(group)).issubset(shared_booked_labels(booking.date,group)))
        self.assertEqual(list(Booking.objects.values()),before)

    def test_interleaved_different_alternatives_are_rechecked_under_team_lock(self):
        car=BookingSerializer(data={**self.car_payload(),'time_slot':'4:10 مساءً'}, context={'request':SimpleNamespace(user=self.user)})
        furniture=BookingSerializer(data={**self.furniture_payload(),'time_slot':'4:20 مساءً'}, context={'request':SimpleNamespace(user=self.other)})
        self.assertTrue(car.is_valid(),car.errors);self.assertTrue(furniture.is_valid(),furniture.errors)
        car.save()
        with self.assertRaises(serializers.ValidationError): furniture.save()
        self.assertEqual(Booking.objects.count(),1)
        self.assertEqual(Invoice.objects.count(),1)

    def test_cancel_and_expired_five_minute_hold_release_whole_window(self):
        booking=self.reserve(status='pending',payment_method='online',time_slot='4:20 مساءً')
        payment=PaymentTransaction.objects.create(booking=booking,amount=34,expires_at=timezone.now()+timedelta(minutes=5))
        self.assertTrue(set(self.labels(self.furniture)).issubset(shared_booked_labels(self.day,self.furniture)))
        PaymentTransaction.objects.filter(pk=payment.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        expire_stale_payments()
        self.assertFalse(set(self.labels(self.cars)) & set(shared_booked_labels(self.day,self.cars)))
        booking.refresh_from_db();self.assertEqual(booking.status,'canceled')
        booking=self.reserve(time_slot='4:10 مساءً')
        self.client.force_authenticate(self.user)
        self.assertEqual(self.client.post(f'/api/bookings/{booking.pk}/cancel/').status_code,200)
        self.assertFalse(set(self.labels(self.furniture)) & set(shared_booked_labels(self.day,self.furniture)))

    def test_after_four_only_future_choices_remain_and_other_days_stay_open(self):
        now=timezone.make_aware(timezone.datetime.combine(self.day,time(16,5)))
        self.assertIn('4 مساءً',past_booking_slots(self.day,self.cars,now))
        self.assertNotIn('4:10 مساءً',past_booking_slots(self.day,self.cars,now))
        self.assertNotIn('4:20 مساءً',past_booking_slots(self.day,self.cars,now))
        self.reserve(time_slot='4:10 مساءً')
        self.assertFalse(shared_booked_labels(self.day+timedelta(days=1),self.furniture))

    def test_disabled_or_deleted_anchor_does_not_free_existing_reservation(self):
        self.reserve()
        self.car_slot.is_active=False;self.car_slot.save(update_fields=['is_active'])
        self.assertTrue(set(self.labels(self.furniture)).issubset(shared_booked_labels(self.day,self.furniture)))
        self.car_slot.delete()
        self.assertTrue(set(self.labels(self.furniture)).issubset(shared_booked_labels(self.day,self.furniture)))

    def test_seeding_is_additive_idempotent_and_preserves_disabled_slots(self):
        custom=BookingTimeSlot.objects.get(group=self.cars,start_time=time(16,10))
        custom.is_active=False;custom.label='وقت مخصص';custom.save()
        self.reserve()
        before=list(Booking.objects.values());slots=list(BookingTimeSlot.objects.values())
        seed=import_module('api.migrations.0032_evening_slot_alternatives').add_alternatives
        seed(apps,SimpleNamespace(connection=connection));seed(apps,SimpleNamespace(connection=connection))
        self.assertEqual(list(Booking.objects.values()),before)
        self.assertEqual(list(BookingTimeSlot.objects.values()),slots)

    def test_seed_adds_only_missing_choices_and_never_rewrites_bookings(self):
        BookingTimeSlot.objects.filter(start_time__minute__in=[10,20]).delete()
        booking=self.reserve()
        invoice=Invoice.objects.create(booking=booking)
        before=list(Booking.objects.values());invoices=list(Invoice.objects.values())
        original_slots=list(BookingTimeSlot.objects.values())
        seed=import_module('api.migrations.0032_evening_slot_alternatives').add_alternatives
        seed(apps,SimpleNamespace(connection=connection))
        self.assertEqual(list(Booking.objects.values()),before)
        self.assertEqual(list(Invoice.objects.values()),invoices)
        for row in original_slots:
            self.assertEqual(BookingTimeSlot.objects.values().get(pk=row['id']),row)
        self.assertEqual(len(self.labels(self.cars)),3)
        self.assertTrue(set(self.labels(self.furniture)).issubset(shared_booked_labels(self.day,self.furniture)))

    def test_seed_respects_disabled_anchors_and_absent_service_windows(self):
        BookingTimeSlot.objects.filter(group=self.cars,start_time__minute__in=[10,20]).delete()
        BookingTimeSlot.objects.filter(group=self.furniture,start_time__hour=18).delete()
        self.car_slot.is_active=False;self.car_slot.save(update_fields=['is_active'])
        seed=import_module('api.migrations.0032_evening_slot_alternatives').add_alternatives
        seed(apps,SimpleNamespace(connection=connection))
        self.assertFalse(BookingTimeSlot.objects.filter(group=self.cars,start_time__hour=16,is_active=True).exists())
        self.assertFalse(BookingTimeSlot.objects.filter(group=self.furniture,start_time__hour=18).exists())
