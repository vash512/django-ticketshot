"""Move the tickets whose checkbox changed in the pending file."""
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import pendingsync, states
from ..arguments import actor, add_writer, dumps
from ..base import TicketShotCommand
from ..destination import describe, line, require_yes


class Command(TicketShotCommand):
    help = _lazy("Move the tickets whose checkbox changed in the pending file.")

    def add_arguments(self, parser):
        parser.add_argument("--file", default="",
                            help=_("Markdown file (defaults to TICKETSHOT['PENDING_FILE'])."))
        parser.add_argument("--apply", action="store_true", help=_("Write changes."))
        parser.add_argument("--force", action="store_true",
                            help=_("Discard edits made outside the notes areas."))
        add_writer(parser)
        parser.add_argument("--json", action="store_true", help=_("JSON output."))

    def handle(self, *args, **options):
        path = options["file"] or pendingsync.default_path()
        try:
            moves, problems = pendingsync.plan(path, force=options["force"])
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        planned = [{"key": m.ticket.key, "from": m.ticket.status, "to": str(m.target),
                    "done": m.done} for m in moves]
        moved = []
        if options["apply"] and (moves or problems):
            moved, failed = self._apply(path, moves, options)
            problems += failed
        self._report(planned, moved, problems, options)
        if options["apply"] and problems:
            raise CommandError(_("%(count)s tickets could not be moved.") % {"count": len(problems)})

    def _apply(self, path, moves, options):
        if moves:
            require_yes(self, options["yes"], stream=self.stderr if options["json"] else None)
        moved, failed = pendingsync.apply(moves, actor(options))
        try:
            # Show the new statuses; cancelled checkboxes are reset.
            pendingsync.pull(path, pendingsync.PullOptions(force=options["force"]))
        except ValidationError as exc:
            self.stderr.write(_("The file was not updated: %(error)s") %
                              {"error": " ".join(exc.messages)})
        return moved, failed

    def _report(self, planned, moved, problems, options):
        if options["json"]:
            self.stdout.write(dumps({"destination": describe(), "planned": planned, "moved": moved,
                                     "problems": problems, "applied": options["apply"]}))
            return
        if not options["apply"]:
            self.stdout.write(line())
        if not planned and not problems:
            self.stdout.write(_("No checkbox asks for a change."))
        for move in planned:
            self.stdout.write(_("%(key)s “%(status)s” → “%(target)s”") % {
                "key": move["key"], "status": states.Status(move["from"]).label,
                "target": states.Status(move["to"]).label})
        for problem in problems:
            self.stderr.write(problem)
        if planned and not options["apply"]:
            self.stdout.write(_("Without --apply, nothing was written."))
        elif options["apply"]:
            self.stdout.write(self.style.SUCCESS(_("%(count)s tickets moved.") % {"count": len(moved)}))
