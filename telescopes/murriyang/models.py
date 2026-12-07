from aeonlib.atnf.murriyang.models import CryopafTrack, UwlTrack
from aeonlib.models import SiderealTarget

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from tracet.fields import EncryptedTextField
from tracet.models import AbstractTelescope, Observation


class MurriyangBase(AbstractTelescope):
    class Meta:
        abstract = True

    OBSERVATORY = "Murriyang"
    SUMMARY_TEMPLATE = "murriyang/summary.html"

    api_token = EncryptedTextField(
        null=True,
        verbose_name="API token",
        help_text=(
            "Token ATNF issued to this TraceT client for the Murriyang relay. "
            "This token is stored per trigger."
        ),
    )
    program = models.CharField(
        max_length=50,
        verbose_name="Observing program",
        help_text="ATNF observing program the time is charged to, e.g. P747.",
    )
    duration = models.FloatField(
        validators=[MinValueValidator(10)],
        verbose_name="Duration",
        help_text="Integration time. [second]",
    )
    sky_frequency = models.FloatField(
        null=True,
        blank=True,
        verbose_name="Sky frequency",
        help_text=(
            "Sky frequency at the centre of the band. Leave blank to use the "
            "observatory default. [MHz]"
        ),
    )
    cal_signal = models.BooleanField(
        default=False,
        verbose_name="Calibration signal",
        help_text="Switch the calibration signal on or off.",
    )

    @property
    def frequency_range(self) -> tuple[float, float]:
        raise NotImplementedError

    def clean(self):
        super().clean()
        errors = self.validation_errors()
        if errors:
            raise ValidationError(errors)

    def validation_errors(self) -> dict:
        errors = {}
        if self.sky_frequency is not None:
            low, high = self.frequency_range
            if not low <= self.sky_frequency <= high:
                errors["sky_frequency"] = (
                    f"Must be between {low:g} and {high:g} MHz for "
                    f"the {self.CONFIGURATION} receiver."
                )
        return errors

    def secrets(self) -> tuple:
        return (self.api_token,)

    def build_request(self, target: SiderealTarget) -> UwlTrack | CryopafTrack:
        raise NotImplementedError

    # Temporary submission guards. TrackSubmission will replace these when it
    # owns the request lifecycle; until then a configured trigger must fail
    # cleanly rather than raise from the shared routing machinery.
    def get_pointings(self, event, createdbefore=None) -> list:
        return []

    def submit_observation(self, observation) -> tuple:
        observation.data = {self.namespace: {"configuration": self.CONFIGURATION}}
        return (
            Observation.Status.SUBMIT_FAILED,
            None,
            "Murriyang track submission is not implemented yet.",
        )

    def update_observation(self, observation) -> tuple:
        return (
            Observation.Status.UPDATE_FAILED,
            None,
            "Murriyang track updates are not implemented yet.",
        )

    def is_complete(self, observation) -> bool:
        return False

    def __str__(self):
        return f"Murriyang ({self.CONFIGURATION})"


class UWL(MurriyangBase):
    CONFIGURATION = "UWL"
    FREQUENCY_RANGE = (704.0, 4032.0)

    @property
    def frequency_range(self) -> tuple[float, float]:
        return self.FREQUENCY_RANGE

    def build_request(self, target: SiderealTarget) -> UwlTrack:
        return UwlTrack(
            program=self.program,
            target=target,
            duration=self.duration,
            sky_frequency=self.sky_frequency,
            cal_signal=self.cal_signal,
        )


class CryoPAF(MurriyangBase):
    CONFIGURATION = "CryoPAF"

    FILTER_BAND_RANGES = {
        "a": (652.0, 1266.4),
        "b": (1076.0, 1690.4),
        "c": (1300.0, 1914.4),
    }

    FilterBand = models.TextChoices(
        "FilterBand",
        {
            band.upper(): (band, f"{band} ({low:.1f}-{high:.1f} MHz)")
            for band, (low, high) in FILTER_BAND_RANGES.items()
        },
    )

    class Stream(models.TextChoices):
        A = "a", "a (search + spectra)"
        B = "b", "b (fold + search + VLBI)"
        C = "c", "c (fold + search + spectra)"
        D = "d", "d (VLBI + spectra)"

    class PolAxisMode(models.TextChoices):
        PA_AUTO = "pa_auto", "Continuous (pa_auto)"
        PA_FIXED = "pa_fixed", "Sky angle (pa_fixed)"
        PA_STEPPED = "pa_stepped", "Stepped (pa_stepped)"
        POL_FIXED = "pol_fixed", "Fixed angle (pol_fixed)"
        IGNORE = "ignore", "Off (ignore)"
        PA_CURRENT = "pa_current", "Current (pa_current)"

    class Footprint(models.TextChoices):
        HEXTILE72 = "hextile72", "hextile72 (72 beams, 0.162 deg pitch)"

    FOOTPRINT_PITCH = {"hextile72": 0.162}
    POL_AXIS_ANGLE_LIMITS = {
        PolAxisMode.PA_FIXED: (-180.0, 180.0),
        PolAxisMode.PA_STEPPED: (-180.0, 180.0),
        PolAxisMode.POL_FIXED: (-65.0, 65.0),
    }

    filter_band = models.CharField(
        max_length=1,
        choices=FilterBand,
        verbose_name="Filter band",
        help_text="Frequency filter band.",
    )
    stream = models.CharField(
        max_length=1,
        choices=Stream,
        verbose_name="Stream",
        help_text="Data stream.",
    )
    pol_axis_mode = models.CharField(
        max_length=20,
        choices=PolAxisMode,
        verbose_name="Feed rotation mode",
        help_text="Feed rotation mode.",
    )
    pol_axis_angle = models.FloatField(
        null=True,
        blank=True,
        verbose_name="Feed rotation angle",
        help_text=(
            "Angle for pa_fixed/pa_stepped (-180 to 180) or pol_fixed "
            "(-65 to 65). [degree]"
        ),
    )
    footprint = models.CharField(
        max_length=20,
        choices=Footprint,
        verbose_name="Footprint",
        help_text="Beam footprint.",
    )

    @property
    def frequency_range(self) -> tuple[float, float]:
        return self.FILTER_BAND_RANGES.get(self.filter_band, (652.0, 1914.4))

    @property
    def pol_axis_uses_angle(self) -> bool:
        return self.pol_axis_mode in self.POL_AXIS_ANGLE_LIMITS

    def validation_errors(self) -> dict:
        errors = super().validation_errors()
        mode, angle = self.pol_axis_mode, self.pol_axis_angle
        limits = self.POL_AXIS_ANGLE_LIMITS.get(mode)

        if limits is not None:
            if angle is None:
                errors["pol_axis_angle"] = "An angle is required for this mode."
            elif not limits[0] <= angle <= limits[1]:
                errors["pol_axis_angle"] = (
                    f"The angle must be between {limits[0]:g} and "
                    f"{limits[1]:g} degrees for this mode."
                )
        elif angle is not None and not mode:
            errors["pol_axis_mode"] = (
                "Select a feed rotation mode when an angle is set."
            )

        return errors

    def build_request(self, target: SiderealTarget) -> CryopafTrack:
        return CryopafTrack(
            program=self.program,
            target=target,
            duration=self.duration,
            sky_frequency=self.sky_frequency,
            cal_signal=self.cal_signal,
            filter_band=self.filter_band or None,
            stream=self.stream or None,
            pol_axis=(
                (
                    self.pol_axis_mode,
                    self.pol_axis_angle if self.pol_axis_uses_angle else 0.0,
                )
                if self.pol_axis_mode
                else None
            ),
            footprint=(
                {
                    "name": self.footprint,
                    "pitch": self.FOOTPRINT_PITCH[self.footprint],
                }
                if self.footprint
                else None
            ),
        )
