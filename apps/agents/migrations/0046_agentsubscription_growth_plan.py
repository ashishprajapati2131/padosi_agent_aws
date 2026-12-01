from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("agents", "0045_invoice_payment_id_unique"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentsubscription",
            name="growth_plan",
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
    ]
