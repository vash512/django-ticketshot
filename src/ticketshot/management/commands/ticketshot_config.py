"""Describe ticketshot project configuration without secrets."""
import json
from importlib.util import find_spec

from django.conf import settings
from django.shortcuts import resolve_url
from django.urls import reverse
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import conf, pendingsync, submission
from ..base import TicketShotCommand
from ..destination import describe, line


def snapshot():
    """Visible configuration without passwords or keys."""
    config = conf.current()
    try:
        login_url = resolve_url(settings.LOGIN_URL)
    except Exception:  # noqa: BLE001 - a named URL may not resolve
        login_url = str(settings.LOGIN_URL)
    return {
        "enabled": config.enabled,
        "installed": "ticketshot" in settings.INSTALLED_APPS,
        "project": config.project,
        "key_prefix": config.key_prefix,
        "review_branch": config.review_branch,
        "review_url": config.review_url.rstrip("/"),
        "panel_path": reverse("ticketshot:panel"),
        "login_url": login_url,
        "pending_file": str(pendingsync.default_path()),
        "capture": {"login_configured": bool(config.capture_login),
                    "playwright": find_spec("playwright") is not None},
        "destination": describe(),
        # The web server must allow request bodies of this size.
        "max_request_bytes": submission.request_budget(),
    }


class Command(TicketShotCommand):
    help = _lazy("Show project ticketshot configuration without secrets.")

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true")

    def handle(self, *args, **options):
        data = snapshot()
        if options["json"]:
            self.stdout.write(json.dumps(data))
            return
        self.stdout.write(line(data["destination"]))
        self.stdout.write(_("Bar: %(state)s") % {"state": _("on") if data["enabled"] else _("off")})
        self.stdout.write(_("Review branch: %(branch)s") % {"branch": data["review_branch"] or _("(empty)")})
        self.stdout.write(_("Review URL: %(url)s") % {"url": data["review_url"] or _("(empty)")})
        self.stdout.write(f"Login: {data['login_url']}")
        self.stdout.write(_("Pending file: %(path)s") % {"path": data["pending_file"]})
        self.stdout.write(_("Captures: Playwright %(playwright)s, login %(login)s") % {
            "playwright": _("installed") if data["capture"]["playwright"] else _("missing"),
            "login": _("configured") if data["capture"]["login_configured"] else _("(empty)")})
        budget = data["max_request_bytes"]
        self.stdout.write(_("Largest request: bar %(bar)s MiB, panel %(panel)s MiB "
                            "(allow it in the web server)") % {
            "bar": -(-budget["bar"] // 2**20), "panel": -(-budget["panel"] // 2**20)})
