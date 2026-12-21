from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chats', '0019_message_community_post'),
    ]

    operations = [
        migrations.AddField(
            model_name='call',
            name='upgraded_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
