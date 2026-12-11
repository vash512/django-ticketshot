"""Change the status of tickets as the team."""
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import transaction
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import conf, states, workflow
from ..arguments import actor, add_text, add_writer, dumps, text_value, tickets_by_key
from ..base import TicketShotCommand
from ..destination import describe, require_yes

S = states.Status
# Approving and rejecting belong to the reviewer, in the app.
TARGETS = tuple(sorted({str(to) for targets in states.TEAM_MOVES.values() for to in targets}))


class Command(TicketShotCommand):
    help = _lazy("Change the status of tickets, for example to “In review” when a task is done.")

    def add_arguments(self, parser):
        parser.add_argument("keys", nargs="+", metavar="KEY", help=_("Tickets, for example TS-12."))
        parser.add_argument("--to", required=True, choices=TARGETS, help=_("New status."))
        add_text(parser, "note", _("History note; when moving to “In review” it is also "
                                   "shown to the reviewer as what was implemented."))
        add_writer(parser)
        parser.add_argument("--dry-run", action="store_true", help=_("Validate without writing."))
        parser.add_argument("--json", action="store_true", help=_("JSON output."))

    def handle(self, *args, **options):
        found = tickets_by_key(options["keys"])
        to = options["to"]
        note = text_value(options, "note")
        self._validate(found, to, note)
        planned = [{"key": t.key, "from": t.status, "to": to} for t in found]
        if not options["dry_run"]:
            self._confirm(to, options)
            self._apply(found, to, note, options)
        self._report(planned, options)

    def _validate(self, found, to, note):
        """Check every ticket before changing any."""
        errors = []
        for ticket in found:
            try:
                states.next_status(ticket.status, states.Action.MOVE, to)
                workflow.clean_text(note, required=False)
            except ValidationError as exc:
                errors.append(f"{ticket.key}: {' '.join(exc.messages)}")
        if errors:
            raise CommandError(" ".join(errors))

    def _confirm(self, to, options):
        require_yes(self, options["yes"], stream=self.stderr if options["json"] else None)
        if to == S.DISCARDED and not options["yes"]:
            raise CommandError(_("Discarded tickets cannot be reopened; repeat with --yes."))

    def _apply(self, found, to, note, options):
        implementation = note if to == S.IN_REVIEW else ""
        try:
            with transaction.atomic(using=conf.database()):
                for ticket in found:
                    workflow.set_status(ticket, to, actor(options), text=note,
                                        implementation=implementation)
        except ValidationError as exc:
            raise CommandError(_("Nothing was changed: %(error)s") %
                               {"error": " ".join(exc.messages)}) from exc

    def _report(self, planned, options):
        if options["json"]:
            self.stdout.write(dumps({"destination": describe(), "moves": planned,
                                     "written": not options["dry_run"]}))
            return
        for move in planned:
            self.stdout.write(_("%(key)s “%(status)s” → “%(target)s”") % {
                "key": move["key"], "status": S(move["from"]).label, "target": S(move["to"]).label})
        if options["dry_run"]:
            self.stdout.write(_("Dry run: nothing was written."))
