import datetime
import logging

from astropy.coordinates import SkyCoord

from django.db import models, transaction
from django.template.loader import render_to_string
from django.utils import timezone

import tracet.models
from tracet.fields import JXPathField
from tracet.models.observation import Observation, ObservationLog, PENDING_TIMEOUT


logger = logging.getLogger(__name__)


class AbstractTelescope(models.Model):
    """
    Base class for telescope integrations.

    Concrete subclasses (ATCA, MWACorrelator, etc.) are linked to a Trigger
    via a one-to-one relationship. When a Decision concludes, the shared
    `handle_decision` routes the decision; the concrete telescopes, meanwhile,
    implement the primitives (``get_pointings``/``submit_observation``/``update_observation``).

    Choreography rules:

    1. A decision is immediately created inside of a transaction (and before
       anything else) with the status PENDING. This essentially blocks any
       other observations with this telescope occurring.
    2. A log row is only ever written after its Observation has a PK.
    3. handle_decision catches nothing. Totality is achieved by the
       primitives being total: they convert every exception they can cause
       (HTTP timeouts included) into *_FAILED + text.
    4. There can be at most one live Observation (live == not failed or complete).
       This is enforced by write serialization (SQLite WAL + IMMEDIATE).
    """

    class Meta:
        abstract = True

    class PreparationException(Exception):
        pass

    class RequestException(Exception):
        pass

    class RejectionException(Exception):
        pass

    OBSERVATORY = ""
    CONFIGURATION = ""
    SUMMARY_TEMPLATE = ""

    trigger = models.OneToOneField(
        "tracet.Trigger", related_name="%(class)s", on_delete=models.CASCADE
    )

    @property
    def namespace(self) -> str:
        """The key under which this telescope stores its payloads in Observation.data."""
        return self.OBSERVATORY.lower()

    def secrets(self) -> tuple:
        """Secret values to scrub from anything stored at log-write time."""
        return ()

    def redact(self, payload):
        """
        Walks the request JSON and replaces any value equal to an entry of
        ``secrets()`` with "HIDDEN"; on plain text (the response) it
        substring-replaces. This is to protect against leaking private keys
        into ObservationLog rows and formalises it here to avoid ad-hoc sanitising
        per Telescope.
        """
        secrets = [str(secret) for secret in self.secrets() if secret]

        def scrub(value):
            if isinstance(value, dict):
                return {k: scrub(v) for k, v in value.items()}
            if isinstance(value, list):
                return [scrub(v) for v in value]
            if isinstance(value, str):
                for secret in secrets:
                    value = value.replace(secret, "HIDDEN")
            return value

        return scrub(payload)

    def get_pointings(
        self, event: tracet.models.Event, createdbefore=None
    ) -> list[SkyCoord]:
        """Notice payload → coordinates. Pure (still used by SIMULATED display)."""
        raise NotImplementedError

    def coords_valid(self, coords: list[SkyCoord]) -> bool:
        """Whether these pointings can form this telescope's request."""
        return len(coords) == 1

    def submit_observation(self, observation: Observation) -> tuple:
        """
        Submit the observation request to the telescope.

        Returns:   ``(Observation.Status, params_or_None, response_text)``

        A telescope may use Observation.data to store stateful information.
        This method must never raise an exception: every exception it can cause
        must become a SUBMIT_FAILED + text.
        """
        raise NotImplementedError

    def update_observation(self, observation: Observation) -> tuple:
        """
        Modify the live observation.

        Return ``(UPDATE_OK | UPDATE_FAILED | UPDATE_SKIPPED, params_or_None,
        response_text)``. UPDATE_OK may also update observation.data if needed.
        """
        raise NotImplementedError

    def is_complete(self, observation: Observation) -> bool:
        """
        Check the status of a live observation.

        If complete, mark as complete and save the new status. Return boolean value.
        """
        raise NotImplementedError

    def handle_decision(self, decision) -> Observation:
        # Create a PENDING observation only if there are no other
        # live observations.
        with transaction.atomic():
            live = (
                Observation.objects.filter(
                    observatory=self.OBSERVATORY,
                    istest=(not self.trigger.active),
                    status__in=Observation.LIVE_STATUSES,
                )
                .order_by("-created", "-id")
                .first()
            )

            # Mark pending observations as failed if they have expired
            if (
                live
                and live.status == Observation.Status.PENDING
                and timezone.now()
                >= live.created + datetime.timedelta(seconds=PENDING_TIMEOUT)
            ):
                live.status = Observation.Status.SUBMIT_FAILED
                live.save()
                live = None

            # Check whether status is actually completed (ie. it's stale)
            if live is not None and self.is_complete(live):
                live = None

            if live is not None:
                # It looks like we have a real live observation in progress.
                # Three options:
                #   1. This decision relates to a different event: BLOCK
                #   2. It's ours and the observation request is still pending: BLOCK
                #   3. It's ours and its in progress: UPDATE
                if live.event_id != decision.event_id:
                    return self._block(
                        decision,
                        f"refused: occupied by observation {live.id} "
                        f"(live as {live.get_status_display()})",
                    )
                if live.status == Observation.Status.PENDING:
                    return self._block(
                        decision,
                        f"refused: prior request for this event is still pending "
                        f"(observation {live.id})",
                    )
                mode, target = "update", live
            else:
                # There's no observation in progress.
                # Two options:
                #   1. We've already completed an observation. In which case: BLOCK
                #   2. It's time to observe! Create a PENDING observation as a placeholder.
                #
                # A MANUAL retrigger deliberately bypasses the completed-event
                # gate: a human may re-observe an event that already completed.
                # The gate is istest-scoped, like the live-row query above, so
                # test and real observations never gate each other.
                if decision.source != tracet.models.Decision.Source.MANUAL:
                    gate = Observation.objects.filter(
                        event=decision.event,
                        istest=(not self.trigger.active),
                        status=Observation.Status.COMPLETE,
                    ).first()
                    if gate is not None:
                        return self._block(
                            decision,
                            f"refused: event already observed (observation {gate.id})",
                        )
                target = Observation(
                    event=decision.event,
                    observatory=self.OBSERVATORY,
                    istest=(not self.trigger.active),
                    decision=decision,
                    status=Observation.Status.PENDING,
                    data={},
                )
                target.save()
                mode = "submit"

        # Either: create a new observation if none currently exists
        # OR update and modify an existing observation if it belongs to
        # our event.
        if mode == "submit":
            status, request, response = self.submit_observation(target)
        else:
            status, request, response = self.update_observation(target)

        # Save out the results to Observation as well as ObservationLog.
        with transaction.atomic():
            current = Observation.objects.get(pk=target.pk)
            if current.status not in Observation.LIVE_STATUSES or (
                mode == "submit" and current.status != Observation.Status.PENDING
            ):
                # The row was retired or timed out while the telescope API was in
                # flight — the outcome is too late to apply.
                logger.warning(
                    f"Late outcome dropped for observation {target.id}: {status}"
                )
                return current

            # Save any changes to data
            current.data = target.data
            current.status = status
            current.save()

            # And log the request
            ObservationLog.objects.create(
                observation=current,
                decision=decision,
                status=status,
                request=self.redact(request),
                response=self.redact(response),
            )
            return current

    def _block(self, decision, reason) -> Observation:
        """Refusals are recorded. Called inside the claim transaction."""
        blocked = Observation(
            event=decision.event,
            observatory=self.OBSERVATORY,
            istest=(not self.trigger.active),
            decision=decision,
            status=Observation.Status.BLOCKED,
            data={},
        )
        blocked.save()
        ObservationLog.objects.create(
            observation=blocked,
            decision=decision,
            status=Observation.Status.BLOCKED,
            request=None,
            response=self.redact(reason),
        )
        return blocked

    def summary(self) -> str:
        return render_to_string(self.SUMMARY_TEMPLATE, {"telescope": self})


class RaDecPointingMixin(models.Model):
    """Shared pointing configuration for telescopes that observe a single RA/Dec pair."""

    class Meta:
        abstract = True

    ra_path = JXPathField(
        help_text="The (x|j)path to the Right Ascension. This value is set by the most recent matching notice.",
    )
    dec_path = JXPathField(
        help_text="The (x|j)path to the Declination. This value is set by the most recent matching notice.",
    )

    def get_pointings(self, event, createdbefore=None):
        try:
            results = event.querylatest([self.ra_path, self.dec_path], createdbefore)
            if results is None:
                return []

            ra, dec = results
            return [SkyCoord(float(ra), float(dec), unit=("deg", "deg"))]
        except TypeError, ValueError:
            return []
