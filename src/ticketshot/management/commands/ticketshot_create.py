"""Create a ticket for an unsolicited change from disk or new captures."""
import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.urls import reverse
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import conf, intake, states, submission, urltemplate, users
from ..arguments import add_text, text_value, view_path
from ..base import TicketShotCommand
from ..destination import check_yes, describe, require_yes
from .ticketshot_capture import add_capture_options, take

IMAGE_DEVICES = tuple(states.IMAGE_DEVICES)
# Command-line names of the priority levels.
PRIORITIES = {p.name.lower(): p for p in states.Priority}


def parse_image(raw, ticket_device):
    """Parse an optional device prefix and image path."""
    device, path = "", raw
    for prefix in IMAGE_DEVICES:
        if raw.startswith(prefix + "="):
            device, path = prefix, raw[len(prefix) + 1:]
    if not Path(path).is_file():
        raise CommandError(_("Image %(path)s does not exist.") % {"path": path})
    return path, device or (ticket_device if ticket_device in IMAGE_DEVICES else ""), ""


def parse_tag_args(raws):
    """Convert tag assignments to text for urltemplate."""
    return "\n".join(raw.replace("=", ":", 1) for raw in raws if "=" in raw)


def panel_url(ticket):
    review = conf.current().review_url.rstrip("/")
    return f"{review}{reverse('ticketshot:panel_detail', args=[ticket.key])}" if review else ""


class Command(TicketShotCommand):
    help = _lazy("Create a ticket so reviewers can check a change nobody requested.")

    def add_arguments(self, parser):
        parser.add_argument("--url", required=True, help=_("View path, for example /pos/search/."))
        parser.add_argument("--device", required=True, choices=list(states.Device.values),
                            help=_("Device for this change."))
        source = parser.add_mutually_exclusive_group()
        source.add_argument("--image", action="append", default=[], metavar="[DEVICE=]PATH",
                            help=_("Original capture. Repeatable. Prefix with desktop= or mobile=."))
        source.add_argument("--capture", action="store_true",
                            help=_("Capture the view now on the review site (before the change "
                                   "gets there)."))
        add_text(parser, "note", _("What changed and why, for the reviewer."))
        parser.add_argument("--implementation", default="", help=_("What was implemented or its keys."))
        parser.add_argument("--parent", default="", help=_("Ticket to chain to (TS-12)."))
        parser.add_argument("--template", default="", help=_("Reproducible URL with tags: /customers/{customer}/."))
        parser.add_argument("--tag", action="append", default=[], metavar="TAG=DESCRIPTION",
                            help=_("Source of each reproducible URL tag. Repeatable."))
        parser.add_argument("--author", default="skill", help=_("Who created the ticket."))
        add_capture_options(parser)
        parser.add_argument("--capture-out", default="", metavar="FOLDER",
                            help=_("With --capture, where to save the captures."))
        parser.add_argument("--commit", default="", help=_("Commit of the captured version."))
        parser.add_argument("--branch", default="", help=_("Branch of the captured version."))
        parser.add_argument("--status", default=states.Status.IN_PROGRESS,
                            choices=list(states.SKILL_START),
                            help=_("Initial status (defaults to In progress)."))
        parser.add_argument("--priority", default="normal", choices=list(PRIORITIES),
                            help=_("How soon the change matters (defaults to normal)."))
        parser.add_argument("--collection", action="append", default=[], metavar="KEY",
                            help=_("Collection the ticket starts in (its key). Repeatable."))
        parser.add_argument("--yes", action="store_true", help=_("Confirm writing to the shared database."))
        parser.add_argument("--dry-run", action="store_true", help=_("Validate without writing."))
        parser.add_argument("--json", action="store_true", help=_("JSON output."))

    def _captured(self, options, info):
        """Take the captures only when the ticket can be created."""
        submission.note(text_value(options, "note"))
        submission.parent(options["parent"])
        submission.collections(options["collection"])
        if not options["dry_run"]:
            check_yes(options["yes"], info)
        request, taken = take(options, options["capture_out"])
        return request.base_url, [f"{item['device']}={item['file']}" for item in taken]

    def _new_ticket(self, options, info):
        """Return the ticket to create and the images it takes."""
        base_url = options["base_url"] or conf.current().review_url
        raws = options["image"]
        if options["capture"]:
            base_url, raws = self._captured(options, info)
        revision = ({"commit": options["commit"], "branch": options["branch"]}
                    if options["commit"] else {})
        new = submission.from_files(
            note_text=text_value(options, "note"), url=options["url"], device=options["device"],
            images=[parse_image(raw, options["device"]) for raw in raws],
            actor=users.Actor.named(options["author"]), implementation=options["implementation"],
            parent_key=options["parent"], template=options["template"],
            tags=urltemplate.parse_tags(parse_tag_args(options["tag"])), status=options["status"],
            base_url=base_url, revision=revision,
            priority_level=PRIORITIES[options["priority"]], collection_keys=options["collection"])
        return new, raws

    def handle(self, *args, **options):
        options["url"] = view_path("--url", options["url"])
        options["template"] = view_path("--template", options["template"])
        info = describe()
        try:
            new, raws = self._new_ticket(options, info)
            if options["dry_run"]:
                self._preview(raws, options, info)
                return
            require_yes(self, options["yes"], info, self.stderr if options["json"] else None)
            ticket, _created = intake.create(new, users.Actor.named(options["author"]))
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        self._report(ticket, len(new.images), options["json"])

    def _preview(self, raws, options, info):
        # Captures taken now are kept: they are the originals to attach later.
        taken = raws if options["capture"] else []
        if options["json"]:
            self.stdout.write(json.dumps({"written": False, "images": len(raws),
                                          "captured": taken, "destination": info}))
            return
        self.stdout.write(_("Dry run. %(images)s captures; destination %(alias)s.") %
                          {"images": len(raws), "alias": info["alias"]})
        for raw in taken:
            self.stdout.write(f"  {raw}")

    def _report(self, ticket, images, as_json):
        panel = panel_url(ticket)
        if as_json:
            self.stdout.write(json.dumps({"key": ticket.key, "status": ticket.status,
                                          "images": images, "panel": panel}))
            return
        self.stdout.write(self.style.SUCCESS(
            _("%(key)s created as “%(status)s” with %(images)s captures.") %
            {"key": ticket.key, "status": ticket.get_status_display(), "images": images})
            + (_(" Panel: %(url)s") % {"url": panel} if panel else ""))
