from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('account', '0059_llmrequest_error_detail'),
    ]

    operations = [
        migrations.AddField(
            model_name='llmrequest',
            name='group_id',
            field=models.BigIntegerField(blank=True, default=None, null=True),
        ),
        migrations.AddField(
            model_name='llmrequest',
            name='user_id',
            field=models.BigIntegerField(blank=True, default=None, null=True),
        ),
        migrations.AddIndex(
            model_name='llmrequest',
            index=models.Index(
                condition=models.Q(group_id__isnull=False),
                fields=['group_id', 'feature', 'created'],
                name='account_llmr_group_idx'),
        ),
    ]
