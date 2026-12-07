import django.forms as forms

import telescopes.murriyang.models as models
from tracet.models import Trigger


CAL_SIGNAL_CHOICES = (
    ("", "---------"),
    ("true", "On"),
    ("false", "Off"),
)


class CalSignalSelect(forms.Select):
    """Required on/off calibration select with a blank starting choice."""

    def __init__(self, attrs=None):
        forms.Select.__init__(self, attrs, CAL_SIGNAL_CHOICES)

    def format_value(self, value):
        return {
            True: "true",
            "true": "true",
            False: "false",
            "false": "false",
        }.get(value, "")


class MurriyangBaseForm(forms.ModelForm):
    cal_signal = forms.TypedChoiceField(
        choices=CAL_SIGNAL_CHOICES,
        coerce=lambda value: value == "true",
        empty_value=None,
        required=True,
        widget=CalSignalSelect,
        label="Calibration signal",
        help_text="Switch the calibration signal on or off.",
    )

    def __init__(self, *args, **kwargs):
        initial = kwargs.get("initial") or {}
        super().__init__(*args, **kwargs)

        if not self.instance.pk and "cal_signal" not in initial:
            self.initial["cal_signal"] = None


class MurriyangBaseInlineFormset(forms.BaseInlineFormSet):
    template_name = "murriyang/formset.html"


class UWLForm(MurriyangBaseForm):
    shortname = "murriyanguwl"
    name = "Murriyang UWL"
    template_name = "tracet/forms/base.html"

    class Meta:
        model = models.UWL
        fields = [
            "program",
            "api_token",
            "ra_path",
            "dec_path",
            "duration",
            "sky_frequency",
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

    class Meta:
        model = models.CryoPAF
        fields = [
            "program",
            "api_token",
            "ra_path",
            "dec_path",
            "duration",
            "filter_band",
            "stream",
            "sky_frequency",
            "cal_signal",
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
