import django.forms as forms

import telescopes.murriyang.models as models
from tracet.models import Trigger


CAL_SIGNAL_CHOICES = (
    ("", "Observatory default"),
    ("true", "On"),
    ("false", "Off"),
)


class CalSignalSelect(forms.Select):
    """Optional on/off calibration select with an observatory-default choice."""

    def __init__(self, attrs=None):
        forms.Select.__init__(self, attrs, CAL_SIGNAL_CHOICES)

    def format_value(self, value):
        return [
            {
                True: "true",
                "true": "true",
                False: "false",
                "false": "false",
            }.get(value, "")
        ]


PROCESSING_MODE_CHOICES = (
    ("fold", "Fold"),
    ("search", "Search"),
    ("spectra", "Spectra"),
)
PROCESSING_MODE_FIELDS = {
    "fold": "fold_enabled",
    "search": "search_enabled",
    "spectra": "spectra_enabled",
}


class MurriyangBaseForm(forms.ModelForm):
    cal_signal = forms.TypedChoiceField(
        choices=CAL_SIGNAL_CHOICES,
        coerce=lambda value: value == "true",
        empty_value=None,
        required=False,
        widget=CalSignalSelect,
        label="Calibration signal",
        help_text="Switch the calibration signal on or off. Leave blank to use the observatory default.",
    )
    processing_modes = forms.MultipleChoiceField(
        choices=PROCESSING_MODE_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label="Processing modes",
        help_text="Select at least one processing mode to record with observatory default settings.",
    )

    def __init__(self, *args, **kwargs):
        initial = kwargs.get("initial") or {}
        super().__init__(*args, **kwargs)

        if not self.instance.pk and "cal_signal" not in initial:
            self.initial["cal_signal"] = None

        if "processing_modes" not in self.initial:
            self.initial["processing_modes"] = [
                mode
                for mode, field_name in PROCESSING_MODE_FIELDS.items()
                if getattr(self.instance, field_name, False)
            ]

        for name in ("stream_band", "stream", "pol_axis_mode", "footprint"):
            if name not in self.fields:
                continue
            field = self.fields[name]
            choices = list(field.choices)
            if choices and choices[0][0] == "":
                choices[0] = ("", "Observatory default")
                field.choices = choices

    def _sync_processing_modes(self):
        if not hasattr(self, "cleaned_data"):
            return
        if "processing_modes" not in self.cleaned_data:
            return

        modes = set(self.cleaned_data["processing_modes"])
        for mode, field_name in PROCESSING_MODE_FIELDS.items():
            setattr(self.instance, field_name, mode in modes)

    def clean(self):
        cleaned_data = super().clean()
        self._sync_processing_modes()
        return cleaned_data

    def save(self, commit=True):
        self._sync_processing_modes()
        return super().save(commit=commit)


class MurriyangBaseInlineFormset(forms.BaseInlineFormSet):
    template_name = "murriyang/formset.html"


class UWLForm(MurriyangBaseForm):
    shortname = "murriyanguwl"
    name = "Murriyang UWL"
    template_name = "tracet/forms/base.html"
    field_order = [
        "program",
        "api_token",
        "ra_path",
        "dec_path",
        "duration",
        "cal_signal",
        "processing_modes",
    ]

    class Meta:
        model = models.UWL
        fields = [
            "program",
            "api_token",
            "ra_path",
            "dec_path",
            "duration",
            "cal_signal",
        ]
        widgets = {
            "cal_signal": CalSignalSelect,
        }


UWLForm.Meta.error_messages = {
    field: {
        "required": f"{getattr(models.UWL, field).field.verbose_name.capitalize()} is required"
    }
    for field in UWLForm.Meta.fields
}


UWLFormset: type[forms.BaseInlineFormSet] = forms.inlineformset_factory(
    Trigger,
    models.UWL,
    form=UWLForm,
    formset=MurriyangBaseInlineFormset,
    extra=0,
    max_num=1,
)


class CryoPAFForm(MurriyangBaseForm):
    shortname = "murriyangcryopaf"
    name = "Murriyang CryoPAF"
    template_name = "tracet/forms/base.html"
    field_order = [
        "program",
        "api_token",
        "ra_path",
        "dec_path",
        "duration",
        "cal_signal",
        "processing_modes",
        "stream_band",
        "stream",
        "pol_axis_mode",
        "pol_axis_angle",
        "footprint",
    ]

    class Meta:
        model = models.CryoPAF
        fields = [
            "program",
            "api_token",
            "ra_path",
            "dec_path",
            "duration",
            "cal_signal",
            "stream_band",
            "stream",
            "pol_axis_mode",
            "pol_axis_angle",
            "footprint",
        ]
        widgets = {
            "cal_signal": CalSignalSelect,
        }


CryoPAFForm.Meta.error_messages = {
    field: {
        "required": f"{getattr(models.CryoPAF, field).field.verbose_name.capitalize()} is required"
    }
    for field in CryoPAFForm.Meta.fields
}


CryoPAFFormset: type[forms.BaseInlineFormSet] = forms.inlineformset_factory(
    Trigger,
    models.CryoPAF,
    form=CryoPAFForm,
    formset=MurriyangBaseInlineFormset,
    extra=0,
    max_num=1,
)
