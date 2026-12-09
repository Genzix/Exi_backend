from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chats', '0011_message_expires_at'),
        ('chats', '0012_message_expires_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='message',
            name='status_reply',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
