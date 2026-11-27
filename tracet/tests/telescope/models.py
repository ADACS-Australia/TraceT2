import datetime
import traceback

from astropy.coordinates import SkyCoord

from django.db import models
from django.utils import timezone

from tracet.models.observation import Observation
from tracet.models.telescope import AbstractTelescope


class Telescope(AbstractTelescope):
    """Stub telescope for integration tests. Same total contract as the real ones."""

    OBSERVATORY = "TestObservatory"
    CONFIGURATION = "TestConfig"

    ra_path = models.CharField()
    dec_path = models.CharField()
    reject = models.BooleanField(
        default=False,
        help_text="If True, submit_observation returns SUBMIT_FAILED with a rejection text.",
    )
    secret = models.CharField(
        blank=True,
        max_length=500,
        help_text="Stand-in for a real API token; must never appear in stored logs.",
    )
    repointing_threshold = models.FloatField(
        default=5.0,
        help_text="Same-event update only goes through if the pointing moves by more than this. [degree]",
    )

    def secrets(self):
        return (self.secret,)

    def __str__(self):
        return f"TestTelescope(trigger={self.trigger.id})"

    def get_pointings(self, event, createdbefore=None):
        try:
            ra = float(event.querylatest(self.ra_path, createdbefore))
            dec = float(event.querylatest(self.dec_path, createdbefore))
            return [SkyCoord(ra, dec, unit="deg")]
        except ValueError, TypeError:
            return []

    def submit_observation(self, observation) -> tuple:
        try:
            coords = self.get_pointings(observation.event)
            if len(coords) != 1:
                raise self.PreparationException(
                    "Unable to parse a single RA,Dec pair from the event's notices"
                )
            if self.reject:
                raise self.RejectionException(
                    f"The test observatory rejected this request (auth: {self.secret})"
                )
        except Exception as e:  # totality: nothing escapes a primitive
            return (
                Observation.Status.SUBMIT_FAILED,
                None,
                "".join(traceback.format_exception(e)),
            )

        finish = timezone.now() + datetime.timedelta(minutes=10)
        observation.data = {
            self.namespace: {
                "configuration": self.CONFIGURATION,
                "finish": finish.isoformat(),
                "pointings": [[coords[0].ra.deg, coords[0].dec.deg]],
            }
        }
        params = {
            "ra": coords[0].ra.deg,
            "dec": coords[0].dec.deg,
            "pretend": observation.istest,
        }
        return (Observation.Status.SUBMIT_OK, params, '{"success": true}')

    def update_observation(self, observation) -> tuple:
        try:
            coords = self.get_pointings(observation.event)
            if len(coords) != 1:
                raise self.PreparationException(
                    "Unable to parse a single RA,Dec pair from the event's notices"
                )
            live_pointings = [
                SkyCoord(c[0], c[1], unit=("deg", "deg"))
                for c in observation.data.get(self.namespace, {}).get("pointings", [])
            ]
            maxsep = max(
                (min(c0.separation(c1).deg for c1 in live_pointings) for c0 in coords),
                default=0.0,
            )
            if maxsep < self.repointing_threshold:
                return (
                    Observation.Status.UPDATE_SKIPPED,
                    None,
                    f"The proposed pointing is at most {maxsep} degrees apart from the "
                    f"current pointing, which does not exceed the repointing threshold "
                    f"({self.repointing_threshold}); no update was sent",
                )
        except Exception as e:  # totality: nothing escapes a primitive
            return (
                Observation.Status.UPDATE_FAILED,
                None,
                "".join(traceback.format_exception(e)),
            )

        finish = timezone.now() + datetime.timedelta(minutes=10)
        observation.data = {
            self.namespace: {
                "configuration": self.CONFIGURATION,
                "finish": finish.isoformat(),
                "pointings": [[coords[0].ra.deg, coords[0].dec.deg]],
            }
        }
        params = {
            "ra": coords[0].ra.deg,
            "dec": coords[0].dec.deg,
            "pretend": observation.istest,
        }
        return (Observation.Status.UPDATE_OK, params, '{"success": true}')

    def is_complete(self, observation) -> bool:
        """Telescope-owned completion check (clock-derived, like the real ones).

        Core calls this on the live row after its own stale-PENDING check, so a
        fresh PENDING claim has no ``finish`` yet and must not be treated as
        complete.
        """
        if observation.status == Observation.Status.PENDING:
            return False

        finish = observation.data.get(self.namespace, {}).get("finish")
        if finish and timezone.now() > datetime.datetime.fromisoformat(finish):
            observation.status = Observation.Status.COMPLETE
            observation.save()

        return observation.status == Observation.Status.COMPLETE
