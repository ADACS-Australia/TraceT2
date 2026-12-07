from django.apps import AppConfig


class MurriyangConfig(AppConfig):
    name = "telescopes.murriyang"

    def ready(self):
        from telescopes.murriyang.forms import CryoPAFFormset, UWLFormset
        from telescopes.murriyang.models import CryoPAF, UWL
        from tracet.telescope_registry import telescope_registry

        telescope_registry.register("murriyanguwl", "Murriyang UWL", UWL, UWLFormset)
        telescope_registry.register(
            "murriyangcryopaf", "Murriyang CryoPAF", CryoPAF, CryoPAFFormset
        )
