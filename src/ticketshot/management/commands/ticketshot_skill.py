"""Print or install the AI assistant skill that drives these commands."""
import hashlib
import re
from pathlib import Path

from django.core.management.base import CommandError
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import exports
from ..base import TicketShotCommand

SOURCE = Path(__file__).resolve().parents[2] / "skill" / "SKILL.md"
# Claude Code and compatible assistants read skills from this folder.
SKILLS = Path(".claude") / "skills" / "ticketshot"
# The last line of an installed skill, to tell whether someone edited it.
STAMP = re.compile(r"<!-- ticketshot:skill sum=(\w+) -->\n?\Z")


def _sum(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def stamped(text):
    return f"{text}<!-- ticketshot:skill sum={_sum(text)} -->\n"


def untouched(installed):
    """True for a skill this command wrote and nobody changed."""
    found = STAMP.search(installed)
    return bool(found) and _sum(installed[:found.start()]) == found.group(1)


class Command(TicketShotCommand):
    help = _lazy("Print or install the ticketshot skill for AI coding assistants.")

    def add_arguments(self, parser):
        parser.add_argument("--install", action="store_true",
                            help=_("Install it, or update it, instead of printing it."))
        where = parser.add_mutually_exclusive_group()
        where.add_argument("--user", action="store_true",
                           help=_("Install for every project (~/.claude/skills)."))
        where.add_argument("--dir", default="", metavar="FOLDER",
                           help=_("Folder that will hold SKILL.md."))
        parser.add_argument("--force", action="store_true",
                            help=_("Replace a SKILL.md that was edited."))

    def _target(self, options):
        if options["dir"]:
            return Path(options["dir"]).absolute() / SOURCE.name
        base = Path.home() if options["user"] else exports.project_path(".")
        return base / SKILLS / SOURCE.name

    def handle(self, *args, **options):
        text = SOURCE.read_text(encoding="utf-8")
        if not (options["install"] or options["user"] or options["dir"]):
            self.stdout.write(text, ending="")
            return
        target = self._target(options)
        installed = target.read_text(encoding="utf-8") if target.is_file() else None
        new = stamped(text)
        if installed not in (None, new) and not (untouched(installed) or options["force"]):
            raise CommandError(_("%(path)s was edited; use --force to replace it.") % {"path": target})
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(new, encoding="utf-8", newline="\n")
        self.stdout.write(self.style.SUCCESS(_("Skill installed in %(path)s.") % {"path": target}))
