from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('alerts', '0002_intake_ledger'),
    ]

    operations = [
        migrations.AddField(
            model_name='receivedevent',
            name='error_event_id',
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='receivedevent',
            name='forwarded_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
