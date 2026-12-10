from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0002_userdevice_voip_token'),
    ]

    operations = [
        migrations.AddField(
            model_name='userdevice',
            name='rich_push',
            field=models.BooleanField(default=False),
        ),
    ]
