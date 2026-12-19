from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chats', '0018_message_shared_media_index'),
    ]

    operations = [
        migrations.AddField(
            model_name='message',
            name='community_post',
            field=models.JSONField(blank=True, null=True),
        ),
    ]
