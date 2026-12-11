"""Arguments shared by the commands that read or change tickets."""
import json
import re
from pathlib import Path

from django.core.management.base import CommandError
from django.utils.translation import gettext as _

from .. import users, workflow

_DRIVE = re.compile(r"[A-Za-z]:[\\/]")


def view_path(option, value):
    """A view's address from the command line; "pos/" becomes "/pos/".

    Git Bash on Windows rewrites an argument such as /pos/ into
    C:/Program Files/Git/pos/, which would silently point nowhere.
    """
    if _DRIVE.match(value):
        raise CommandError(
            _("%(option)s arrived as a Windows path (%(value)s). Git Bash rewrites arguments "
              "that start with '/': set MSYS_NO_PATHCONV=1 or drop the leading slash.") %
            {"option": option, "value": value})
    if value and "://" not in value and not value.startswith("/"):
        return "/" + value
    return value


def add_writer(parser):
    """Options of a command that writes to the tickets database."""
    parser.add_argument("--author", default="skill", help=_("Who is writing."))
    parser.add_argument("--yes", action="store_true", help=_("Confirm writing to the shared database."))


def actor(options):
    return users.Actor.named(options["author"])


def add_text(parser, name, help_text):
    """`--<name>` text, or `--<name>-file` with a UTF-8 file."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(f"--{name}", default="", help=help_text)
    group.add_argument(f"--{name}-file", default="", help=_("File with that text (UTF-8)."))


def text_value(options, name):
    path = options[f"{name.replace('-', '_')}_file"]
    if not path:
        return options[name.replace("-", "_")]
    try:
        return Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise CommandError(_("Cannot read %(path)s: %(error)s") % {"path": path, "error": exc}) from exc


def tickets_by_key(raw_keys):
    """Return each ticket once, in order; fail if any key is unknown."""
    found = {}
    for key in raw_keys:
        ticket = workflow.find(key)
        if ticket is None:
            raise CommandError(_("Ticket %(key)s does not exist.") % {"key": key})
        found.setdefault(ticket.pk, ticket)
    return list(found.values())


def dumps(data):
    return json.dumps(data, ensure_ascii=False, indent=2)
