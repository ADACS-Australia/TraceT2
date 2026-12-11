from aeonlib.atnf.murriyang.models import CryopafTrack, UwlTrack
from aeonlib.models import SiderealTarget

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from tracet.fields import EncryptedTextField
from tracet.models import AbstractTelescope, Observation, RaDecPointingMixin


class MurriyangBase(RaDecPointingMixin, AbstractTelescope):
    class Meta:
        abstract = True

    OBSERVATORY = "Murriyang"
    SUMMARY_TEMPLATE = "murriyang/summary.html"

    program = models.CharField(
        max_length=50,
        verbose_name="Observing program",
        help_text="ATNF observing program the time is charged to, e.g. P747.",
    )
    api_token = EncryptedTextField(
        null=True,
        verbose_name="API token",
        help_text=(
            "Token ATNF issued to this TraceT client for the Murriyang relay. "
            "This token is stored per trigger."
        ),
    )
    duration = models.FloatField(
        validators=[MinValueValidator(10)],
        verbose_name="Duration",
        help_text="Integration time. [second]",
    )
    cal_signal = models.BooleanField(
        null=True,
        blank=True,
        default=None,
        verbose_name="Calibration signal",
        help_text="Switch the calibration signal on or off. Leave blank to use the observatory default.",
    )
    fold_enabled = models.BooleanField(
        default=False,
        verbose_name="Fold mode",
        help_text="Record in fold mode with observatory default settings.",
    )
    search_enabled = models.BooleanField(
        default=False,
        verbose_name="Search mode",
        help_text="Record in search mode with observatory default settings.",
    )
    spectra_enabled = models.BooleanField(
        default=False,
        verbose_name="Spectra mode",
        help_text="Record in spectra mode with observatory default settings.",
    )

    @property
    def enabled_processing_modes(self) -> list[str]:
        modes = []
        if self.fold_enabled:
            modes.append("Fold")
        if self.search_enabled:
            modes.append("Search")
        if self.spectra_enabled:
            modes.append("Spectra")
        return modes

    def _enabled_block_kwargs(self) -> dict:
        kwargs = {}
        if self.fold_enabled:
            kwargs["fold"] = {}
        if self.search_enabled:
            kwargs["search"] = {}
        if self.spectra_enabled:
            kwargs["spectra"] = {}
        return kwargs

    def clean(self):
        super().clean()
        errors = self.validation_errors()
        if errors:
            raise ValidationError(errors)

    def validation_errors(self) -> dict:
        errors = {}
        if not self.enabled_processing_modes:
            errors["__all__"] = (
                "Select at least one processing mode (Fold, Search or Spectra)."
            )
        return errors

    def secrets(self) -> tuple:
        return (self.api_token,)

    def build_request(self, target: SiderealTarget) -> UwlTrack | CryopafTrack:
        raise NotImplementedError

    # Temporary submission guards. TrackSubmission will replace these when it
    # owns the request lifecycle; until then a configured trigger must fail
    # cleanly rather than raise from the shared routing machinery.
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

    def build_request(self, target: SiderealTarget) -> UwlTrack:
        kwargs = {
            "program": self.program,
            "target": target,
            "duration": self.duration,
            **self._enabled_block_kwargs(),
        }
        if self.cal_signal is not None:
            kwargs["cal_signal"] = self.cal_signal
        return UwlTrack(**kwargs)


class CryoPAF(MurriyangBase):
    CONFIGURATION = "CryoPAF"

    STREAM_BAND_RANGES = {
        "a": (652.0, 1266.4),
        "b": (1076.0, 1690.4),
        "c": (1300.0, 1914.4),
    }

    StreamBand = models.TextChoices(
        "StreamBand",
        {
            band.upper(): (band, f"{band} ({low:.1f}-{high:.1f} MHz)")
            for band, (low, high) in STREAM_BAND_RANGES.items()
        },
    )

    class Stream(models.TextChoices):
        A = "a", "a (search + spectra)"
        B = "b", "b (fold + search)"
        C = "c", "c (fold + search + spectra)"
        D = "d", "d (spectra)"

    class PolAxisMode(models.TextChoices):
        PA_AUTO = "pa_auto", "Continuous (pa_auto)"
        PA_FIXED = "pa_fixed", "Sky angle (pa_fixed)"
        PA_STEPPED = "pa_stepped", "Stepped (pa_stepped)"
        POL_FIXED = "pol_fixed", "Fixed angle (pol_fixed)"
        IGNORE = "ignore", "Off (ignore)"
        PA_CURRENT = "pa_current", "Current (pa_current)"

    class Footprint(models.TextChoices):
        HEXTILE72 = "hextile72", "hextile72 (72 beams, 0.162 deg pitch)"

    POL_AXIS_ANGLE_LIMITS = {
        PolAxisMode.PA_FIXED: (-180.0, 180.0),
        PolAxisMode.PA_STEPPED: (-180.0, 180.0),
        PolAxisMode.POL_FIXED: (-65.0, 65.0),
    }
    STREAM_MODES = {
        Stream.A: {"search", "spectra"},
        Stream.B: {"fold", "search"},
        Stream.C: {"fold", "search", "spectra"},
        Stream.D: {"spectra"},
    }

    stream_band = models.CharField(
        max_length=1,
        choices=StreamBand,
        null=True,
        blank=True,
        default=None,
        verbose_name="Stream band",
        help_text="Frequency stream band. Leave blank to use the observatory default.",
    )
    stream = models.CharField(
        max_length=1,
        choices=Stream,
        null=True,
        blank=True,
        default=None,
        verbose_name="Stream",
        help_text="Data stream. Leave blank to use the observatory default.",
    )
    pol_axis_mode = models.CharField(
        max_length=20,
        choices=PolAxisMode,
        null=True,
        blank=True,
        default=None,
        verbose_name="Feed rotation mode",
        help_text="Feed rotation mode. Leave blank to use the observatory default.",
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
        null=True,
        blank=True,
        default=None,
        verbose_name="Footprint",
        help_text="Beam footprint. Leave blank to use the observatory default.",
    )

    @property
    def pol_axis_uses_angle(self) -> bool:
        return self.pol_axis_mode in self.POL_AXIS_ANGLE_LIMITS

    def validation_errors(self) -> dict:
        errors = super().validation_errors()

        if self.stream:
            enabled = {
                mode
                for mode, enabled in (
                    ("fold", self.fold_enabled),
                    ("search", self.search_enabled),
                    ("spectra", self.spectra_enabled),
                )
                if enabled
            }
            carried = self.STREAM_MODES.get(self.stream, set())
            if not enabled <= carried:
                errors["stream"] = (
                    f"Stream {self.stream} does not carry "
                    f"{', '.join(sorted(enabled - carried))} mode(s); "
                    f"it carries {', '.join(sorted(carried))}."
                )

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
        kwargs = {
            "program": self.program,
            "target": target,
            "duration": self.duration,
            **self._enabled_block_kwargs(),
        }
        if self.cal_signal is not None:
            kwargs["cal_signal"] = self.cal_signal
        if self.stream_band:
            kwargs["stream_band"] = self.stream_band
        if self.stream:
            kwargs["stream"] = self.stream
        if self.pol_axis_mode:
            kwargs["pol_axis"] = (
                self.pol_axis_mode,
                self.pol_axis_angle if self.pol_axis_uses_angle else 0.0,
            )
        if self.footprint:
            kwargs["footprint"] = {"name": self.footprint}
        return CryopafTrack(**kwargs)
