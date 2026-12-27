from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('account', '0061_revokedsession'),
    ]

    operations = [
        migrations.AddField(
            model_name='groupmember',
            name='invite_status',
            field=models.CharField(blank=True, db_index=True, default='', max_length=16),
        ),
    ]
