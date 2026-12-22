from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0006_two_step_pin"),
    ]

    operations = [
        migrations.AddField(
            model_name="businessendorsement",
            name="duration_hours",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="businessendorsement",
            name="feed_until",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
