from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _lazy


class TicketShotConfig(AppConfig):
    name = "ticketshot"
    # Lazy, so the admin shows it in the active language.
    verbose_name = _lazy("Review tickets")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import autoconfig, checks  # noqa: F401  (checks registers system checks)
        from .debuglog import install_signal_receivers
        from .pagecontext import install_template_tracking

        autoconfig.install()
        install_template_tracking()
        install_signal_receivers()
