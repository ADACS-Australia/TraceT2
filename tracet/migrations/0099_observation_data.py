import json
from datetime import datetime, timezone as dt_timezone

from django.db import migrations


def _parse_utc(value):
    """Stored legacy timestamps are naive UTC strings; make them aware."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=dt_timezone.utc)


def migrate_legacy_rows(apps, schema_editor):
    """Rebuild each legacy observation as Observation + ObservationLog rows.

    Raw SQL over the frozen legacy table: the new-model ORM would apply the
    new field semantics we are deliberately mapping across here.

    Owner ruling: the legacy table is ASSUMED to contain no live rows at
    cutover. api_ok rows therefore migrate to COMPLETE; the count of api_ok
    rows whose finish is still in the future is printed so any straggler is
    fixed by hand before cutover — it is not something this migration handles.
    """
    cursor = schema_editor.connection.cursor()

    cursor.execute(
        """
        SELECT id, decision_id, created, finish, observatory, configuration,
               _pointings, priority, status, istest, log
        FROM tracet_observation_legacy
        ORDER BY id
        """
    )
    rows = cursor.fetchall()

    now = datetime.now(dt_timezone.utc)
    migrated = migrated_clash = dropped_no_decision = live_stragglers = 0

    for (
        _old_id,
        decision_id,
        created,
        finish,
        observatory,
        configuration,
        pointings,
        _priority,
        status,
        istest,
        log,
    ) in rows:
        if decision_id is None:
            # New Observation requires a non-null creator decision; without
            # one we cannot even know the event.
            dropped_no_decision += 1
            continue

        cursor.execute(
            "SELECT event_id FROM tracet_decision WHERE id = ?", [decision_id]
        )
        event_id = cursor.fetchone()[0]

        if status == "clash":
            # A clash was exactly the first BLOCKED record: it migrates as one
            # (decision carried to both FKs, the old blob → log response).
            cursor.execute(
                """
                INSERT INTO tracet_observation (event_id, created, observatory,
                                                istest, status, data, decision_id)
                VALUES (?, ?, ?, ?, 'blocked', '{}', ?)
                """,
                [
                    event_id,
                    _parse_utc(created).isoformat(sep=" "),
                    observatory,
                    istest,
                    decision_id,
                ],
            )
            blocked_id = cursor.lastrowid
            cursor.execute(
                """
                INSERT INTO tracet_observationlog (observation_id, decision_id,
                                                   created, status, request, response)
                VALUES (?, ?, ?, 'blocked', NULL, ?)
                """,
                [blocked_id, decision_id, _parse_utc(created).isoformat(sep=" "), log],
            )
            migrated_clash += 1
            continue

        finish_dt = _parse_utc(finish) if finish else None
        if finish_dt is not None and finish_dt > now:
            live_stragglers += 1
            # Cutover assumption violated for this row — reported, not handled.

        if status == "api_ok":
            new_status = "complete"
            payload = {"pointings": json.loads(pointings) if pointings else []}
            if configuration:
                payload["configuration"] = configuration
            if finish_dt is not None:
                # Store the aware form so refresh_observation's comparison works.
                payload["finish"] = finish_dt.isoformat()
        else:
            new_status = "submit_failed"
            payload = {}

        ns = (observatory or "").lower()
        data = json.dumps({ns: payload}) if ns or payload else json.dumps({})

        cursor.execute(
            """
            INSERT INTO tracet_observation (event_id, created, observatory, istest,
                                            status, data, decision_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                event_id,
                _parse_utc(created).isoformat(sep=" "),
                observatory,
                istest,
                new_status,
                data,
                decision_id,
            ],
        )
        new_id = cursor.lastrowid

        cursor.execute(
            """
            INSERT INTO tracet_observationlog (observation_id, decision_id, created,
                                               status, request, response)
            VALUES (?, ?, ?, ?, NULL, ?)
            """,
            [
                new_id,
                decision_id,
                _parse_utc(created).isoformat(sep=" "),
                new_status,
                log,
            ],
        )
        migrated += 1

    print(
        f"[0099] migrated {migrated} legacy observations "
        f"({migrated_clash} of them clash rows, now BLOCKED; "
        f"{dropped_no_decision} decision-less rows dropped; "
        f"{live_stragglers} migrated rows were still live at cutover "
        f"(live rows are a MANUAL FIX — see telescope-plan.md §2.7))"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("tracet", "0098_observation_split"),
    ]

    operations = [
        migrations.RunPython(migrate_legacy_rows, migrations.RunPython.noop),
    ]
