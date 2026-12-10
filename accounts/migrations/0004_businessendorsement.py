import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0003_userdevice_rich_push'),
    ]

    operations = [
        migrations.CreateModel(
            name='BusinessEndorsement',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('rating', models.PositiveSmallIntegerField(default=0)),
                ('tags', models.JSONField(blank=True, default=list)),
                ('note', models.CharField(blank=True, max_length=140)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('business', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='endorsements_received', to=settings.AUTH_USER_MODEL)),
                ('recommender', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='endorsements_given', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'indexes': [
                    models.Index(fields=['recommender', '-updated_at'], name='accounts_bu_recomme_bd9348_idx'),
                    models.Index(fields=['business', '-updated_at'], name='accounts_bu_busines_68ef15_idx'),
                ],
                'constraints': [
                    models.UniqueConstraint(fields=('recommender', 'business'), name='unique_endorsement_per_business'),
                ],
            },
        ),
    ]
