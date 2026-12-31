from django.db import migrations
from django.db.models import Min


def remove_duplicates(apps, schema_editor):
    """Keep the oldest copy of each delegate + workshop pair."""
    Registration = apps.get_model("registration", "Registration")
    keep = (
        Registration.objects.order_by()
        .values("delegate_id", "workshop_id")
        .annotate(first=Min("pk"))
        .values_list("first", flat=True)
    )
    Registration.objects.exclude(pk__in=list(keep)).delete()


class Migration(migrations.Migration):
    dependencies = [("registration", "0025_mark_existing_setups")]

    # Not reversible in effect: the removed rows were exact copies.
    operations = [migrations.RunPython(remove_duplicates, migrations.RunPython.noop)]
