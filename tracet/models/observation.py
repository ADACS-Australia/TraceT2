from django.db import models
from django.urls import reverse
from django.utils import timezone


# A PENDING row older than this is assumed failed;
# the flip happens lazily — at the next handling of that
# observatory+mode — and writes no log row.
PENDING_TIMEOUT = 60  # seconds


class Observation(models.Model):
    """
    Observation represents an observation request to an upstream
    telescope and tracks the lifecyle of the request.

    One live row per (observatory, istest) at a time; a COMPLETE row
    additionally gates *its event* for automatic decisions forever (later
    automatic decisions on that event are BLOCKED too). MANUAL decisions
    bypass that gate — a human may re-observe a completed event — but still
    respect live occupancy. Test and real observations are separate worlds:
    every routing check is scoped by ``istest``. SUBMIT_FAILED does not gate
    (retry allowed); BLOCKED gates nothing. A live row is a job in effect: an
    allowed modification mutates THIS row (the wire job behind it may
    physically be replaced — that is a primitive implementation detail,
    invisible to the model).

    Every Observation was created by exactly one Decision (the non-null
    creator FK); a Decision may have at most one Observation (FAIL and
    un-promoted MAYBE decisions have none).

    ``data`` is telescope-managed and namespaced by observatory shortname
    (e.g. ``data["atca"]``, ``data["mwa"]``); pointings and per-telescope
    request handles live inside it. Core never reads it.
    """

    class Status(models.TextChoices):
        # Live (in effect) — blocks everything else for (observatory, istest):
        PENDING = "pending", "Claimed; outcome not yet recorded"
        SUBMIT_OK = "submit_ok", "Accepted and observing"
        UPDATE_OK = "update_ok", "Updated; still observing"
        UPDATE_SKIPPED = (
            "update_skipped",
            "Update skipped; still observing",
        )
        UPDATE_FAILED = "update_failed", "Update attempt failed; still observing"
        # Terminal:
        SUBMIT_FAILED = (
            "submit_failed",
            "Submit failed; no observation made.",
        )
        COMPLETE = "complete", "Observation complete"
        BLOCKED = "blocked", "Observation blocked"
        # MONITOR_* variants are reserved for Phase 3's real status API.

    # Live (in effect) statuses — a row in any of these blocks new filings
    # for its (observatory, istest).
    LIVE_STATUSES = (
        Status.PENDING,
        Status.SUBMIT_OK,
        Status.UPDATE_OK,
        Status.UPDATE_SKIPPED,
        Status.UPDATE_FAILED,
    )

    # Statuses representing a *successful* observation (live or completed).
    # PENDING is not a success; BLOCKED never appears here.
    SUCCESS_STATUSES = (
        Status.SUBMIT_OK,
        Status.UPDATE_OK,
        Status.UPDATE_SKIPPED,
        Status.UPDATE_FAILED,
        Status.COMPLETE,
    )

    event = models.ForeignKey(
        "Event", related_name="observations", on_delete=models.CASCADE
    )
    decision = models.ForeignKey(
        "Decision",
        related_name="created_observations",
        on_delete=models.CASCADE,
    )  # the Decision that CREATED this row (submit or block)
    created = models.DateTimeField(default=timezone.now)
    observatory = models.CharField(max_length=500)
    istest = models.BooleanField()
    status = models.CharField(choices=Status)
    data = models.JSONField(
        default=dict,
        help_text=(
            "A storage space that a particular telescope may use to record observation values "
            "(pointings, request IDs, etc.), namespaced by observatory shortname. "
            "Core never reads it; telescope code does."
        ),
    )

    @property
    def is_live(self) -> bool:
        return self.status in self.LIVE_STATUSES

    @property
    def is_success(self) -> bool:
        return self.status in self.SUCCESS_STATUSES

    @property
    def configuration(self) -> str:
        # The telescope snapshotted its configuration into its own namespace
        # in `data`; surface it for display without core parsing semantics.
        for payload in self.data.values():
            if isinstance(payload, dict) and payload.get("configuration"):
                return payload["configuration"]
        return ""

    @property
    def observatory_label(self) -> str:
        configuration = f" ({self.configuration})" if self.configuration else ""
        return self.observatory + configuration

    def get_absolute_url(self):
        return reverse("observationview", args=[self.id])

    def get_istest_display(self):
        return "Test" if self.istest else "Active"


class ObservationLog(models.Model):
    """
    One real API interaction, per row. Append-only: a row is never updated
    after insert.

    Clock-derived state changes write NOTHING — nothing was exchanged; only
    the Observation row's status moves.
    """

    observation = models.ForeignKey(
        Observation, related_name="logs", on_delete=models.CASCADE
    )
    decision = models.ForeignKey(
        "Decision",
        related_name="observationlogs",
        null=True,
        on_delete=models.CASCADE,
    )  # None only ever for Phase-3 monitor rows
    created = models.DateTimeField(default=timezone.now)
    # The same prefixed enum the Observation uses — the status prefix carries
    # what a `kind` column used to (no `kind`, no `ok`, no `error_kind`).
    status = models.CharField(choices=Observation.Status)
    request = models.JSONField(
        null=True,
        help_text=(
            "Params sent (None if the request was never constructed). "
            "Scrubbed by the core at write time."
        ),
    )
    response = models.TextField(
        null=True,
        help_text="Raw body / full traceback — scrubbed by the core at write time.",
    )

    class Meta:
        ordering = ["created", "id"]  # deterministic tie-break within one second
