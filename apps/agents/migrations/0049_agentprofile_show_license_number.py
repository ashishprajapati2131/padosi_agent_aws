from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("agents", "0048_artha_hire_trial_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentprofile",
            name="show_license_number",
            field=models.BooleanField(default=True),
        ),
    ]
