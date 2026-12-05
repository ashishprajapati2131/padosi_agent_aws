from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("agents", "0049_agentprofile_show_license_number"),
    ]

    operations = [
        migrations.AddField(
            model_name="arthaagenthire",
            name="api_key_enc",
            field=models.TextField(blank=True, default=""),
        ),
    ]
