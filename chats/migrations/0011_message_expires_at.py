from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chats', '0010_group_calls'),
    ]

    operations = [
        migrations.AddField(
            model_name='message',
            name='expires_at',
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
