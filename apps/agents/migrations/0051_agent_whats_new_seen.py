from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("agents", "0050_arthaagenthire_api_key_enc"),
    ]

    operations = [
        migrations.AddField(
            model_name="agent",
            name="whats_new_seen",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
    ]
