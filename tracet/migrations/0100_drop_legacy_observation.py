from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracet", "0099_observation_data"),
    ]

    operations = [
        migrations.RunSQL(
            sql="DROP TABLE tracet_observation_legacy",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
