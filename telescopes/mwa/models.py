from base64 import b64decode
import datetime
import hashlib
from io import BytesIO
import json
import logging
import traceback

from astropy.coordinates import AltAz, Angle, EarthLocation, ICRS, SkyCoord
from astropy.io import fits
from astropy.table import Table
import astropy.time
import astropy_healpix as ah
import numpy as np
import requests

from django.core.cache import cache
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import models
from django.utils import timezone
from django.utils.safestring import mark_safe

from tracet.fields import EncryptedTextField, JXPathField
from tracet.models import AbstractTelescope, Observation


logger = logging.getLogger(__name__)


class MWABase(AbstractTelescope):
    class Meta:
        abstract = True

    class TileSet(models.TextChoices):
        PHASE_ONE = "phase_one", "Phase 1"
        P1_HEXES = "p1+hexes", "Phase 1 + Hexes"
        P1_SOLAR = "p1+solar", "Phase 1 + Solar"
        P2_COMPACT = "p2_compact", "Phase 2 Compact"
        P2_EXTENDED = "p2_extended", "Phase 2 Extended"
        T256 = "256T", "256 tiles"

    OBSERVATORY = "MWA"
    SUMMARY_TEMPLATE = "mwa/mwabase-summary.html"

    TRIGGER_URL = ""  # set by concrete configs

    projectid = models.CharField(max_length=500)
    secure_key = EncryptedTextField(null=True)
    repointing_threshold = models.FloatField(
        help_text=(
            "In the case that an observation has already been requested, request a new observation "
            "only if the updated pointing coordinates differ by more than this threshold. [degree]"
        )
    )
    tileset = models.CharField(
        choices=TileSet,
        help_text="Select the set of tiles to use for this observation. More tiles gives better sensitivity but at the expense of larger data requirements.",
    )
    frequency = models.CharField(
        max_length=500,
        help_text=mark_safe(
            "A space separated list of MWA coarse channel specifications. The specification format "
            "is documented <a href='https://mwatelescope.atlassian.net/wiki/spaces/MP/pages/24972656/Triggering+web+services#Channel-selection-specifier-strings'>here.</a> "
            "For example: '145,24' will observe with 24 channels centered at channel 145; a space "
            "separated list like '121:24 145:160;165:170' will schedule two separate observations."
        ),
    )
    frequency_resolution = models.FloatField(
        default=10, help_text="Correlator frequency resolution. [kHz]"
    )
    time_resolution = models.FloatField(
        default=0.5, help_text="Correlator integration time. [second]"
    )
    exposure = models.FloatField(
        default=120,
        help_text="The duration of each observation (for each frequency range). [second]",
    )  # TODO: validate as modulo 8 second
    nobs = models.IntegerField(
        default=15,
        help_text="The total number of observations. The total time will equal: (nobs) * (number of frequency ranges) * (exposure time)",
    )

    def secrets(self) -> tuple:
        return (self.secure_key,)

    def build_params(self, observation, coords) -> dict:
        return dict(
            project_id=self.projectid,
            secure_key=self.secure_key,
            calibrator=True,  # Hard-coded to always make a calibrator observation.
            ra=coords[0].ra.deg,
            dec=coords[0].dec.deg,
            avoidsun=True,  # Hard-coded to always place sun in null.
            freqspecs=json.dumps(self.frequency.split()),
            tileset=self.tileset,
            pretend=observation.istest,
        )

    def _request(self, url, params) -> object:
        response = None
        try:
            response = requests.get(url, params=params, timeout=10)
            response.raise_for_status()
            return json.loads(response.text)
        except requests.RequestException as e:
            status_code = (
                e.response.status_code if e.response is not None else "unknown"
            )
            raise self.RequestException(
                f"An error occurred making the HTTP request to the MWA API (status code: {status_code})"
            ) from e
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise self.RequestException(
                f"The MWA API returned invalid JSON. Raw API response: {response.text}"
            ) from e

    def _fill_success(self, observation, coords):
        """
        Fill the observation's data payload on a successful trigger. The row's
        status is NOT set here — the primitive's return tuple carries it.
        """
        observation.data = {
            self.namespace: {
                "configuration": self.CONFIGURATION,
                "finish": (
                    timezone.now()
                    + datetime.timedelta(
                        seconds=self.nobs * len(self.frequency.split()) * self.exposure
                        + 120  # 120 is the default calibration time
                    )
                ).isoformat(),
                "pointings": [[c.ra.deg, c.dec.deg] for c in coords],
                "freqspecs": self.frequency.split(),
            }
        }

    def submit_observation(self, observation) -> tuple:
        """Total contract: returns (status, raw params-or-None, response text)."""
        try:
            coords = self.get_pointings(observation.event)
            if not self.coords_valid(coords):
                raise self.PreparationException(
                    "An error occurred attempting to parse RA,Dec values"
                )

            params = self.build_params(observation, coords)
            body = self._request(self.TRIGGER_URL, params)

            if isinstance(body, dict) and body.get("success", False):
                self._fill_success(observation, coords)
                return (
                    Observation.Status.SUBMIT_OK,
                    params,
                    json.dumps(body, indent=4),
                )

            raise self.RejectionException(
                body.get("error", "No reason given")
                if isinstance(body, dict)
                else "No reason given"
            )
        except Exception as e:  # totality: nothing escapes a primitive
            return (
                Observation.Status.SUBMIT_FAILED,
                None,
                "".join(traceback.format_exception(e)),
            )

    def update_observation(self, observation) -> tuple:
        # MWA doesn't have an API to modify observation, but it can attempt to trigger a new
        # obsrvation which will immediately replace the in-situ observation.
        try:
            coords = self.get_pointings(observation.event)
            if not self.coords_valid(coords):
                raise self.PreparationException(
                    "An error occurred attempting to parse RA,Dec values"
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

            params = self.build_params(observation, coords)
            body = self._request(self.TRIGGER_URL, params)

            if isinstance(body, dict) and body.get("success", False):
                self._fill_success(observation, coords)
                return (
                    Observation.Status.UPDATE_OK,
                    params,
                    json.dumps(body, indent=4),
                )

            raise self.RejectionException(
                body.get("error", "No reason given")
                if isinstance(body, dict)
                else "No reason given"
            )
        except Exception as e:  # totality: nothing escapes a primitive
            return (
                Observation.Status.UPDATE_FAILED,
                None,
                "".join(traceback.format_exception(e)),
            )

    def is_complete(self, observation: Observation) -> bool:
        # A fresh PENDING claim has no outcome (and no finish) yet.
        if observation.status == Observation.Status.PENDING:
            return False

        if timezone.now() > datetime.datetime.fromisoformat(
            observation.data[self.namespace]["finish"]
        ):
            observation.status = Observation.Status.COMPLETE
            observation.save()

        return observation.status == Observation.Status.COMPLETE


class MWACorrelator(MWABase):
    CONFIGURATION = "Correlator"
    TRIGGER_URL = "http://mro.mwa128t.org/trigger/triggerobs"

    ra_path = JXPathField(
        help_text="The (x|j)path to the Right Ascension. This value is set by the most recent matching notice.",
    )
    dec_path = JXPathField(
        help_text="The (x|j)path to the Declination. This value is set by the most recent matching notice.",
    )

    def __str__(self):
        return "MWA Correlator Configuration"

    def get_pointings(self, event, createdbefore=None):
        try:
            ra = event.querylatest(self.ra_path, createdbefore)
            dec = event.querylatest(self.dec_path, createdbefore)
            return [SkyCoord(float(ra), float(dec), unit=("deg", "deg"))]
        except TypeError, ValueError:
            return []


class MWAVCS(MWABase):
    CONFIGURATION = "VCS"
    TRIGGER_URL = "http://mro.mwa128t.org/trigger/triggervcs"

    ra_path = JXPathField(
        help_text="The (x|j)path to the Right Ascension. This value is set by the most recent matching notice.",
    )
    dec_path = JXPathField(
        help_text="The (x|j)path to the Declination. This value is set by the most recent matching notice.",
    )

    def __str__(self):
        return "MWA VCS Configuration"

    def get_pointings(self, event, createdbefore=None):
        try:
            ra = event.querylatest(self.ra_path, createdbefore)
            dec = event.querylatest(self.dec_path, createdbefore)
            return [SkyCoord(float(ra), float(dec), unit=("deg", "deg"))]
        except TypeError, ValueError:
            return []


class MWAGW(MWABase):
    CONFIGURATION = "GW"
    SUMMARY_TEMPLATE = "mwa/mwagw-summary.html"
    TRIGGER_URL = "http://mro.mwa128t.org/trigger/triggervcs"

    class SweetSpots:
        MWA = EarthLocation.from_geodetic(
            lat="-26:42:11.95", lon="116:40:14.93", height=377.8
        )

        def __init__(self, time):
            with open(settings.MWA_SWEET_SPOTS_PATH) as f:
                # SWEET SPOTS file has two line of header (which we skip)
                # and then 4 "|"-delineated columns:
                # ID | Azimuth [deg] | Eelevation [deg] | Delays
                # We are only interested in the direction of the sweet spots.
                try:
                    lines = f.readlines()[2:]
                    azs = [
                        Angle(float(line.split("|")[1]), unit="deg") for line in lines
                    ]
                    els = [
                        Angle(float(line.split("|")[2]), unit="deg") for line in lines
                    ]
                except Exception as e:
                    raise Exception(
                        "An error occurred reading or parsing the MWA sweet spots database"
                    ) from e

                self.sweetspots = AltAz(
                    az=azs, alt=els, location=self.MWA, obstime=time
                )

        def get_nearest(self, coord: SkyCoord) -> AltAz:
            return self.sweetspots[np.argmin(self.sweetspots.separation(coord))]

    # MWAGW uses a fixed set of 4 sub arrays and will ignore any tileset setting
    tileset = None

    skymap_path = JXPathField(
        help_text="The (x|j)path to either: a URL to a FITS image; or a FITS image embedded directly in the notice using a Base64 encoding. This value is set by the most recent matching notice.",
    )

    def __str__(self):
        return "MWA GW Configuration"

    def coords_valid(self, coords) -> bool:
        return len(coords) == 4

    def get_pointings(self, event, createdbefore=None):
        skymap = event.querylatest(self.skymap_path, createdbefore)
        if not skymap:
            logger.info("No skymap was found at the specified path.")
            return []

        cachekey = f"MWAGW-pointings-{hashlib.sha256(skymap.encode()).hexdigest()}"
        if (pointings := cache.get(cachekey)) is not None:
            return pointings

        # Skymap can be either a Base64 encoding of a fits image or a URL to a fits image
        try:
            url, index = skymap.split(",")
            URLValidator()(url)
            logger.info(
                f"Skymap looks like a URL; attempting to download skymap={url} index={index}"
            )
            skymap = fits.open(BytesIO(requests.get(url, timeout=10).content))[
                int(index)
            ].data
        except ValueError, ValidationError:
            logger.info(
                "Skymap isn't a URL; assuming it is an embedded FITS object encoded as Base64"
            )
            try:
                skymap = Table.read(BytesIO(b64decode(skymap)))
            except Exception:
                logger.warning(f"Unable to parse skymap: skymap={skymap[:250]}")
                return cache.get_or_set(cachekey, [], timeout=None)

        try:
            # Calculate 4 pointings that:
            # - are MWA sweetspots
            # - are chosen greedily in order of the skymap's probability density
            # - are separated by at least (minsep) degrees. Stop when we have 4.

            # First, list the SkyCoord values of the skymap _in order_ of probability
            # density (highest to lowest)
            uniqs = skymap[np.flip(np.argsort(skymap["PROBDENSITY"]))]["UNIQ"]
            levels, ipixs = ah.uniq_to_level_ipix(uniqs)
            ras, decs = ah.healpix_to_lonlat(
                ipixs, ah.level_to_nside(levels), order="nested"
            )
            coords = SkyCoord(ras, decs)

            # Then: iterate through this list and add a new sweetspot pointing so long as it
            # is separated from any existing pointings by at least (minsep). Stop when we have 4.
            sweetspots = self.SweetSpots(astropy.time.Time(timezone.now()))
            pointings: list[AltAz] = []
            for coord in coords:
                sweetspot = sweetspots.get_nearest(coord)
                separations = [sweetspot.separation(c) for c in pointings]

                if min(separations, default=Angle(180, unit="deg")) > Angle(
                    10, unit="deg"
                ):
                    pointings.append(sweetspot)

                if len(pointings) >= 4:
                    break
        except Exception:
            logger.warning(
                f"Unable to generate 4 sweetspot pointings: skymap={skymap[:250]}"
            )
            return cache.get_or_set(cachekey, [], timeout=None)

        # Convert from local to sky coordinates
        pointings = [p.transform_to(ICRS()) for p in pointings]
        return cache.get_or_set(cachekey, pointings, timeout=None)

    def build_params(self, observation, coords) -> dict:
        return dict(
            project_id=self.projectid,
            secure_key=self.secure_key,
            calibrator=True,  # Hard-coded to always make a calibrator observation.
            ra=[p.ra.deg for p in coords],
            dec=[p.dec.deg for p in coords],
            avoidsun=True,  # Hard-coded to always place sun in null.
            freqspecs=json.dumps(self.frequency.split()),
            subarrays=["all_ne", "all_nw", "all_se", "all_sw"],
            pretend=observation.istest,
        )

    def submit_observation(self, observation) -> tuple:
        """
        GW submit: always dumps the buffer, then triggers. (An update of the
        same event never dumps — it inherits MWABase.update_observation,
        which only re-triggers.)
        """
        try:
            coords = self.get_pointings(observation.event)
            if not self.coords_valid(coords):
                raise self.PreparationException(
                    "An error occurred attempting to parse GW skymap pointings"
                )

            try:
                buffer_response = requests.get(
                    "http://mro.mwa128t.org/trigger/triggerbuffer",
                    params=dict(
                        project_id=self.projectid,
                        secure_key=self.secure_key,
                        pretend=observation.istest,
                        start_time=0,  # 0 implies earliest available data
                        obstime=10,  # we will immediately trigger a VCS mode
                    ),
                    timeout=10,
                )
                buffer_response.raise_for_status()
                buffer_data = json.loads(buffer_response.text)
                buffer_text = json.dumps(buffer_data, indent=4)
            except requests.RequestException as e:
                status_code = (
                    e.response.status_code if e.response is not None else "unknown"
                )
                # Don't raise: still try to schedule a VCS observation
                buffer_text = f"(buffer dump failed; status code: {status_code})"
            except json.JSONDecodeError, UnicodeDecodeError:
                buffer_text = "(buffer dump failed; invalid JSON response)"

            params = self.build_params(observation, coords)
            body = self._request(self.TRIGGER_URL, params)

            if isinstance(body, dict) and body.get("success", False):
                self._fill_success(observation, coords)
                return (
                    Observation.Status.SUBMIT_OK,
                    params,
                    f"Buffer dump:\n{buffer_text}\n\nVCS trigger:\n{json.dumps(body, indent=4)}",
                )

            raise self.RejectionException(
                body.get("error", "No reason given")
                if isinstance(body, dict)
                else "No reason given"
            )
        except Exception as e:  # totality: nothing escapes a primitive
            return (
                Observation.Status.SUBMIT_FAILED,
                None,
                "".join(traceback.format_exception(e)),
            )
