from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("dashboard_reports", "0005_jobdata_launch_type"),
    ]

    operations = [
        migrations.AddField(
            model_name="jobdata",
            name="organization_ansible_id",
            field=models.UUIDField(
                blank=True,
                db_index=True,
                help_text="AWX organization ansible_id (UUID), when collected from the Controller",
                null=True,
            ),
        ),
    ]
