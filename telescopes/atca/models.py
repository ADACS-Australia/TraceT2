import datetime
import json
import logging
import traceback

from astropy.coordinates import SkyCoord
from astropy.units import hourangle
from astropy.time import Time
import requests

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.safestring import mark_safe

from tracet.fields import EncryptedTextField, JXPathField
from tracet.models import AbstractTelescope, Observation
from telescopes.atca.frequencyconfiguration import FrequencyConfigurationField


logger = logging.getLogger(__name__)

ATCA_API_URL = (
    "https://www.narrabri.atnf.csiro.au/cgi-bin/obstools/rapid_response/"
    "rapidresponse_web_service.py"
)


class ATCA(AbstractTelescope):
    OBSERVATORY = "ATCA"
    CONFIGURATION = ""
    SUMMARY_TEMPLATE = "atca/summary.html"

    project_code = models.CharField(max_length=500)
    authentication_token = EncryptedTextField(null=True)
    ra_path = JXPathField(
        help_text="The (x|j)path to the Right Ascension. This value is set by the most recent matching notice.",
    )
    dec_path = JXPathField(
        help_text="The (x|j)path to the Declination. This value is set by the most recent matching notice.",
    )
    frequency_configuration = FrequencyConfigurationField(
        help_text=mark_safe(
            "The observation frequency configuration provided: central frequency [MHz] "
            "and 4 channel offsets. e.g. '8128 MHz, 160, 160, 480, 480'. More information is available "
            "<a href='https://www.narrabri.atnf.csiro.au/observing/bigcat/bigcat_rf.html'>here</a>."
        ),
    )
    maximum_lag = models.FloatField(
        help_text="The maximum delay allowed for scheduling this observation. If the observation cannot be scheduled to start within this time, it will not be scheduled at all. [minute]",
        validators=[MinValueValidator(0)],
    )
    minimum_integration = models.FloatField(
        help_text="The minimum exposure time required for this trigger. The trigger will be rejected if ATCA cannot schedule a total exposure of at least this time. [minute]",
        validators=[MinValueValidator(0)],
    )
    maximum_integration = models.FloatField(
        help_text="The maximum exposure time required for this trigger. [minute]",
        validators=[MinValueValidator(0)],
    )
    minimum_elevation = models.FloatField(
        help_text="Ensure scheduled observations have a local elevation angle no smaller than this value. [degree]"
    )
    calibration_integration = models.FloatField(
        help_text="The integration time for each calibrator visit (does not apply to flux density calibrators). [minute]",
        validators=[MinValueValidator(0)],
    )
    calibration_gap = models.FloatField(
        help_text="The maximum time spent on-source between calibrator visits. [minute]",
        validators=[MinValueValidator(0)],
    )

    def __str__(self):
        return "ATCA Configuration"

    def clean(self):
        super().clean()

        # Lodge a dummy test request and report any errors back
        self.api_params = self.make_params(
            "Test", SkyCoord(0, 0, unit=("deg", "deg")), True
        )

        try:
            self._do_request(self.api_params)
        except self.RejectionException as e:
            raise ValidationError("The ATCA API returned an error: " + str(e), "atca")
        except Exception:
            # If the request fails for other reasons (e.g. the API is down)
            # silently ignore the failure.
            logger.warning(
                "The ATCA API could not be reached to perform telescope configuration validation"
            )

    def get_pointings(self, event, createdbefore=None):
        try:
            ra = event.querylatest(self.ra_path, createdbefore)
            dec = event.querylatest(self.dec_path, createdbefore)
            return [SkyCoord(float(ra), float(dec), unit=("deg", "deg"))]
        except TypeError, ValueError:
            return []

    def make_params(self, name: str, radec: SkyCoord, istest: bool) -> dict:
        return {
            "projectCode": self.project_code,
            "authToken": self.authentication_token,
            "requestType": "request_observations",
            "test": istest,
            "validTo": (
                Time(timezone.now()) + datetime.timedelta(minutes=self.maximum_lag)
            ).mjd,
            "targetList": [
                {
                    "name": name,
                    "ra": radec.ra.to_string(unit=hourangle, sep=":"),
                    "dec": radec.dec.to_string(sep=":"),
                    "correlator_setting": "Continuum",
                    "frequency_configuration": {
                        "centreFreq": self.frequency_configuration.freq,
                        "offset_setting": self.frequency_configuration.offsets,
                        "band_setting": "midlow",  # TODO: Temp fix just to get the API working
                    },
                    "integration_time_min": self.maximum_integration,
                    "minimum_integration_time_min": self.minimum_integration,
                    "min_elevation_deg": self.minimum_elevation,
                    "calibrator_integration_min": self.calibration_integration,
                    "max_calibrator_integration_gap_min": self.calibration_gap,
                }
            ],
        }

    def secrets(self) -> tuple:
        return (self.authentication_token,)

    def submit_observation(self, observation) -> tuple:
        """
        Total contract: returns (status, raw params-or-None, response text).

        ATCA has no real lifecycle yet, so the stand-in clock is MWA's: assume
        immediate start and count forward from maximum_integration (lag
        assumed 0) — see telescope-plan.md §2.5.
        """
        try:
            coords = self.get_pointings(observation.event)
            if len(coords) != 1:
                raise self.PreparationException(
                    "An error occurred attempting to parse RA,Dec values"
                )

            params = self.make_params(
                str(observation.event), coords[0], observation.istest
            )
            body = self._do_request(params)

            if isinstance(body, dict) and body.get("accepted", False):
                observation.data = {
                    self.namespace: {
                        "request_id": body.get("requestId"),
                        "target_id": body.get("targetId"),
                        "pointings": [[coords[0].ra.deg, coords[0].dec.deg]],
                        "finish": (
                            timezone.now()
                            + datetime.timedelta(minutes=self.maximum_integration)
                        ).isoformat(),
                    }
                }
                return (
                    Observation.Status.SUBMIT_OK,
                    params,
                    json.dumps(body, indent=4),
                )

            if isinstance(body, dict):
                raise self.RejectionException(body.get("error", "No reason given"))
            raise TypeError(
                f"Unexpected (non-dict) response from the ATCA API: {str(body)[:500]}"
            )
        except Exception as e:  # totality: nothing escapes a primitive
            return (
                Observation.Status.SUBMIT_FAILED,
                None,
                "".join(traceback.format_exception(e)),
            )

    def update_observation(self, observation) -> tuple:
        # TODO: To replace with a call to modfiy observation one the API is available.
        return (
            Observation.Status.UPDATE_FAILED,
            None,
            "ATCA cannot yet modify a scheduled observation: modify_target is "
            "unimplemented (telescope-plan.md Phase 3). The live observation "
            "keeps its current pointings.",
        )

    def _do_request(self, params) -> object:
        response = None
        try:
            response = requests.post(ATCA_API_URL, json=params, timeout=10)
            response.raise_for_status()

            return json.loads(response.text)
        except requests.RequestException as e:
            status_code = (
                e.response.status_code if e.response is not None else "unknown"
            )
            raise self.RequestException(
                f"An error occurred making the HTTP request to the ATCA API (status code: {status_code})"
            ) from e
        except json.JSONDecodeError as e:
            raise self.RequestException(
                f"The ATCA API returned invalid JSON. Raw API response: {response.text}"
            ) from e

    def is_complete(self, observation: Observation) -> bool:
        # A fresh PENDING claim has no outcome (and no finish) yet.
        if observation.status == Observation.Status.PENDING:
            return False

        # TODO: To be replaced with a status query once the API is available
        if timezone.now() > datetime.datetime.fromisoformat(
            observation.data[self.namespace]["finish"]
        ):
            observation.status = Observation.Status.COMPLETE
            observation.save()

        return observation.status == Observation.Status.COMPLETE