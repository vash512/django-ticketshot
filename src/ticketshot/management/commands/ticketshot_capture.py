"""Take captures of a view on the review site."""
from django.core.management.base import CommandError
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import capture, states
from ..arguments import dumps, view_path
from ..base import TicketShotCommand


def add_capture_options(parser):
    """Options shared with `ticketshot_create --capture`."""
    parser.add_argument("--base-url", default="", help=_("Capture location (defaults to REVIEW_URL)."))
    parser.add_argument("--login-path", default="", help=_("Login page (defaults to LOGIN_URL)."))
    parser.add_argument("--no-login", action="store_true",
                        help=_("Capture without the CAPTURE_LOGIN user."))


def take(options, folder):
    """Capture the view of the options into `folder` (default if empty)."""
    url = view_path("--url", options["url"])
    login_path = view_path("--login-path", options["login_path"])
    try:
        request = capture.prepare(
            url, options["device"], base_url=options["base_url"], folder=folder,
            login_path=login_path, use_login=not options["no_login"])
        return request, capture.run(request)
    except capture.CaptureError as exc:
        raise CommandError(str(exc)) from exc


class Command(TicketShotCommand):
    help = _lazy("Capture a view on the review site, as the original of a future ticket.")

    def add_arguments(self, parser):
        parser.add_argument("--url", required=True, help=_("View path, for example /pos/search/."))
        parser.add_argument("--device", required=True, choices=list(states.Device.values),
                            help=_("Device for this change."))
        parser.add_argument("--out", default="", metavar="FOLDER",
                            help=_("Where to save them (defaults to .ticketshot/captures/)."))
        add_capture_options(parser)
        parser.add_argument("--json", action="store_true", help=_("JSON output."))

    def handle(self, *args, **options):
        request, taken = take(options, options["out"])
        if options["json"]:
            self.stdout.write(dumps({"base_url": request.base_url, "path": request.path,
                                     "captures": taken}))
            return
        self.stdout.write(_("Captured %(path)s at %(base)s:") %
                          {"path": request.path, "base": request.base_url})
        for item in taken:
            self.stdout.write(f"  {item['device']}={item['file']}")
