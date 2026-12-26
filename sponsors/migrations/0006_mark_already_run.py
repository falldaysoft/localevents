"""Placements that ran before anything was counted.

Without this, the first housekeeping after a deploy would send every past
buyer a summary full of zeros, and their pages would say nobody ever saw it.
"""

from django.db import migrations
from django.utils import timezone


def mark(apps, schema_editor):
    SponsorOrder = apps.get_model("sponsors", "SponsorOrder")
    today = timezone.localdate()
    ran = SponsorOrder.objects.filter(
        status__in=["approved", "stopped", "refunded"], starts_on__lte=today
    )
    ran.update(measured_from=today)
    ran.filter(ends_on__lt=today).update(results_sent_at=timezone.now())


class Migration(migrations.Migration):

    dependencies = [("sponsors", "0005_weekly_products_and_results")]

    operations = [migrations.RunPython(mark, migrations.RunPython.noop)]
