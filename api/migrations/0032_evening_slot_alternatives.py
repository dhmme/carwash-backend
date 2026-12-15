"""Add choices without changing any existing slot or reservation."""
from datetime import time
from django.db import migrations


def add_alternatives(apps, schema_editor):
    Slot = apps.get_model('api', 'BookingTimeSlot')
    Group = apps.get_model('api', 'ServiceGroup')
    alias = schema_editor.connection.alias
    groups = Group.objects.using(alias).filter(key__in=['car_wash', 'furniture_wash'])
    for group in groups:
        for hour in (16, 18, 20, 22):
            anchors = Slot.objects.using(alias).filter(group_id=group.pk, start_time=time(hour))
            for anchor in anchors:
                for minute in (10, 20):
                    label = f'{hour - 12}:{minute:02d} مساءً'
                    # Never overwrite a previously customized label, clock or
                    # activation state. Existing slots and bookings stay intact.
                    if Slot.objects.using(alias).filter(group_id=group.pk, label=label).exists():
                        continue
                    Slot.objects.using(alias).get_or_create(
                        group_id=group.pk, start_time=time(hour, minute), day_offset=anchor.day_offset,
                        defaults={'label': label, 'is_active': anchor.is_active},
                    )


class Migration(migrations.Migration):
    dependencies = [('api', '0031_worker_monthly_bonus')]
    operations = [migrations.RunPython(add_alternatives, migrations.RunPython.noop)]
