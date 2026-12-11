"""Download open tickets into the team's pending file."""
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import pendingsync
from ..arguments import dumps
from ..base import TicketShotCommand
from ..destination import describe, line

CHANGES = (("added", _lazy("New")), ("moved", _lazy("Status changed")),
           ("activity", _lazy("New activity")), ("removed", _lazy("Removed")),
           ("missing", _lazy("Not in this database")))


class Command(TicketShotCommand):
    help = _lazy("Download open tickets into the pending file, keeping what the file already has.")

    def add_arguments(self, parser):
        parser.add_argument("--file", default="",
                            help=_("Markdown file (defaults to TICKETSHOT['PENDING_FILE'])."))
        images = parser.add_mutually_exclusive_group()
        images.add_argument("--images", default=None, metavar="FOLDER",
                            help=_("Also download the captures there (remembered in the file)."))
        images.add_argument("--no-images", dest="images", action="store_const", const="",
                            help=_("Stop downloading captures."))
        parser.add_argument("--prune", action="store_true",
                            help=_("Remove approved and discarded entries without notes."))
        parser.add_argument("--force", action="store_true",
                            help=_("Discard edits made outside the notes areas."))
        parser.add_argument("--dry-run", action="store_true", help=_("Show the result without writing."))
        parser.add_argument("--json", action="store_true", help=_("JSON output."))

    def handle(self, *args, **options):
        path = options["file"] or pendingsync.default_path()
        try:
            result = pendingsync.pull(path, pendingsync.PullOptions(
                images=options["images"], prune=options["prune"], force=options["force"],
                write=not options["dry_run"]))
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        if options["json"]:
            self._json(result, options["dry_run"])
        else:
            self._report(result, options["dry_run"])

    def _json(self, result, dry_run):
        data = {"destination": describe(), "file": str(result.path), "created": result.created,
                "changed": result.changed, "written": not dry_run, "tickets": result.tickets,
                "reset": result.reset, "failed": result.failed}
        if dry_run:
            data["preview"] = result.text
        self.stdout.write(dumps(data))

    def _report(self, result, dry_run):
        self.stdout.write(line())
        if dry_run:
            self.stdout.write(result.text)
        state = _("would change") if dry_run else _("written")
        if not result.changed:
            state = _("unchanged")
        self.stdout.write(_("Pending file %(path)s: %(state)s.") % {"path": result.path, "state": state})
        for change, label in CHANGES:
            found = [t["key"] for t in result.tickets if t["change"] == change]
            if found:
                self.stdout.write(f"{label}: {', '.join(found)}")
        if result.reset:
            self.stdout.write(self.style.WARNING(
                _("Checkboxes reset because the ticket changed: %(keys)s") %
                {"keys": ", ".join(result.reset)}))
        for failure in result.failed:
            self.stderr.write(_("Capture not downloaded: %(error)s") % {"error": failure})
