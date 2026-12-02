from django.db import migrations, models


class Migration(migrations.Migration):
    """Choices only (no database change): hires an admin gives as a free trial."""

    dependencies = [
        ('agents', '0047_artha_ai_agents'),
    ]

    operations = [
        migrations.AlterField(
            model_name='arthaagenthire',
            name='source',
            field=models.CharField(choices=[('purchase', 'Purchase'), ('growth_plan', 'Growth plan'), ('admin', 'Admin'), ('trial', 'Free trial')], max_length=20),
        ),
    ]
