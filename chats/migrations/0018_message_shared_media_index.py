from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chats', '0017_private_notes'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='message',
            index=models.Index(
                fields=['conversation', 'message_type', '-created_at'],
                name='msg_conv_type_created_idx',
            ),
        ),
    ]
