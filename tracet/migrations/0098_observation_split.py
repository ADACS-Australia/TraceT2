import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


def copy_legacy_table(apps, schema_editor):
    schema_editor.execute(
        """
        CREATE TABLE tracet_observation_legacy AS
        SELECT id, decision_id, created, finish, observatory, configuration,
               _pointings, priority, status, istest, log
        FROM tracet_observation
        """
    )


STATUS_CHOICES = [
    ("pending", "Claimed; outcome not yet recorded"),
    ("submit_ok", "Accepted and observing"),
    ("update_ok", "Re-pointed; still observing"),
    ("update_skipped", "Update declined (below threshold); still observing"),
    ("update_failed", "Update attempt failed; still observing"),
    ("submit_failed", "Could not be filed / result never recorded (retry allowed)"),
    ("complete", "Observation window elapsed (gates its event forever)"),
    ("blocked", "Alert refused; nothing was filed (gates nothing)"),
]


class Migration(migrations.Migration):
    dependencies = [
        ("tracet", "0097_alter_trigger_created_alter_trigger_expiry"),
    ]

    operations = [
        # Preserve the old rows before the table is rebuilt with a new schema.
        migrations.RunPython(copy_legacy_table, migrations.RunPython.noop),
        migrations.DeleteModel(name="Observation"),
        migrations.CreateModel(
            name="Observation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created", models.DateTimeField(default=django.utils.timezone.now)),
                ("observatory", models.CharField(max_length=500)),
                ("istest", models.BooleanField()),
                ("status", models.CharField(choices=STATUS_CHOICES)),
                (
                    "data",
                    models.JSONField(
                        default=dict,
                        help_text=(
                            "A storage space that a particular telescope may use to record observation values "
                            "(pointings, request IDs, etc.), namespaced by observatory shortname. "
                            "Core never reads it; telescope code does."
                        ),
                    ),
                ),
                (
                    "event",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="observations",
                        to="tracet.event",
                    ),
                ),
                (
                    "decision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="created_observations",
                        to="tracet.decision",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ObservationLog",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("created", models.DateTimeField(default=django.utils.timezone.now)),
                ("status", models.CharField(choices=STATUS_CHOICES)),
                (
                    "request",
                    models.JSONField(
                        help_text=(
                            "Params sent (None if the request was never constructed). "
                            "Scrubbed by the core at write time."
                        ),
                        null=True,
                    ),
                ),
                (
                    "response",
                    models.TextField(
                        help_text=(
                            "Raw body / full traceback — scrubbed by the core at write time."
                        ),
                        null=True,
                    ),
                ),
                (
                    "observation",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="logs",
                        to="tracet.observation",
                    ),
                ),
                (
                    "decision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="observationlogs",
                        to="tracet.decision",
                    ),
                ),
            ],
            options={"ordering": ["created", "id"]},
        ),
    ]
