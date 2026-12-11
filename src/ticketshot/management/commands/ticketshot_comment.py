"""Add a comment to a ticket's history."""
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import workflow
from ..arguments import actor, add_text, add_writer, dumps, text_value, tickets_by_key
from ..base import TicketShotCommand
from ..destination import describe, require_yes


class Command(TicketShotCommand):
    help = _lazy("Add a comment that reviewers can read to a ticket.")

    def add_arguments(self, parser):
        parser.add_argument("key", metavar="KEY", help=_("Ticket, for example TS-12."))
        add_text(parser, "text", _("The comment."))
        add_writer(parser)
        parser.add_argument("--json", action="store_true", help=_("JSON output."))

    def handle(self, *args, **options):
        ticket = tickets_by_key([options["key"]])[0]
        try:
            text = workflow.clean_text(text_value(options, "text"), required=True,
                                       missing=_("Write a comment."))
            require_yes(self, options["yes"], stream=self.stderr if options["json"] else None)
            workflow.comment(ticket, actor(options), text=text)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        if options["json"]:
            self.stdout.write(dumps({"destination": describe(), "key": ticket.key, "written": True}))
        else:
            self.stdout.write(self.style.SUCCESS(_("Comment added to %(key)s.") % {"key": ticket.key}))
