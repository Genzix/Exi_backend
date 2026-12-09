from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('chats', '0010_group_calls'),
    ]

    operations = [
        migrations.AddField(
            model_name='message',
            name='album_id',
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name='message',
            name='album_index',
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='message',
            name='album_size',
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
    ]
