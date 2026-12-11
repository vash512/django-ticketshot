"""Base class of ticketshot's commands."""
import sys

from django.core.management.base import BaseCommand


def _utf8(stream):
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None and not stream.isatty():
        reconfigure(encoding="utf-8")


class TicketShotCommand(BaseCommand):
    """Write UTF-8 when the output goes to a pipe or a file.

    On Windows such output uses the ANSI code page, which cannot hold every
    character reviewers write, and assistants read UTF-8.
    """

    def create_parser(self, prog_name, subcommand, **kwargs):
        # argparse cannot format a lazy translation; --help would crash.
        self.help = str(self.help)
        return super().create_parser(prog_name, subcommand, **kwargs)

    def execute(self, *args, **options):
        if not options.get("stdout"):
            _utf8(sys.stdout)
        if not options.get("stderr"):
            _utf8(sys.stderr)
        return super().execute(*args, **options)
