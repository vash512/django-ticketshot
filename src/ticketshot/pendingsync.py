"""Keep the pending file and the tickets in step.

`pull` writes the tickets into the file; `plan` and `apply` move the tickets
whose checkbox the team changed. A checkbox only counts while the ticket is
as the team saw it: a status change, or a message or chained ticket from
someone in the app, cancels it.
"""
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.translation import gettext as _

from . import conf, exports, keys, pendingfile, report, states, textfile, workflow

S = states.Status
# History events that carry what someone in the app says.
APP_KINDS = (*report.THREAD_KINDS, states.EventKind.CHAINED)
# The keyword of a note line for the reviewer, in each catalog the package
# ships: the file keeps the language it was written in.
DONE_WORDS = ("done", "hecho")
DONE_LINE = re.compile(rf"^\s*(?:[-*+]\s+)?(?:{'|'.join(DONE_WORDS)})\s*:\s*(.*\S)", re.I)


def default_path():
    return exports.project_path(conf.current().pending_file)


def fingerprint(ticket):
    """Change when the status changes or someone in the app writes."""
    seen = sorted(e.pk for e in ticket.history.all()
                  if e.to_status or (e.kind in APP_KINDS and e.actor_username))
    return hashlib.sha256(",".join(map(str, seen)).encode("ascii")).hexdigest()[:12]


def _tickets(listed):
    """Open tickets plus the `listed` keys, by key."""
    numbers = [n for n in map(keys.parse, listed) if n is not None]
    rows = (workflow.tickets().filter(Q(status__in=states.OPEN) | Q(number__in=numbers))
            .select_related("parent").prefetch_related("history", "images", "collections__type"))
    return {ticket.key: ticket for ticket in rows}


def _open_file(path, force):
    """Read the file and refuse to continue over edits an update would lose."""
    source = textfile.read(path)
    document = pendingfile.parse(source.text, conf.current().project)
    found = pendingfile.problems(document.block) if document.block and not force else []
    if found:
        raise ValidationError(
            _("The ticket block was edited (%(what)s). Move your text to a notes area, or "
              "run again with --force to discard those edits.") % {"what": "; ".join(found)})
    return source, document


# ------------------------------------------------------------------ pull

@dataclass(frozen=True)
class PullOptions:
    # Folder for the captures; None keeps the file's one, "" downloads none.
    images: object = None
    # Remove approved and discarded entries that have no notes.
    prune: bool = False
    # Discard edits outside the notes areas.
    force: bool = False
    write: bool = True


@dataclass
class Pull:
    path: Path
    text: str = ""
    created: bool = False
    changed: bool = False
    # One `{"key", "status", "change"}` per ticket.
    tickets: list = field(default_factory=list)
    # Keys whose checkbox no longer counts.
    reset: list = field(default_factory=list)
    failed: list = field(default_factory=list)


def _relative(path, start):
    try:
        return Path(os.path.relpath(path, start)).as_posix()
    except ValueError:  # Windows: another drive
        return Path(path).as_posix()


def _images_folder(images, block, file_path):
    if images is None:
        return file_path.parent / block.images if block and block.images else None
    return Path(images).absolute() if images else None


def _carried_mark(ticket, previous, mark):
    """Return the checkbox to write and whether the team's one was dropped."""
    current = pendingfile.STATUS_MARK[ticket.status]
    if previous is None or not previous.marked:
        return current, False
    if ticket.is_open and previous.mark == mark and previous.box:
        return previous.box, False
    return current, previous.box != current


def _title(ticket):
    parts = [f"**{ticket.key}**", str(ticket.get_device_display()),
             f"`{report.code(ticket.trigger_path, 200)}`"]
    if report.priority_label(ticket):
        parts.insert(1, report.priority_label(ticket))
    if report.collections_label(ticket):
        parts.append(report.collections_label(ticket))
    if ticket.kind == states.Kind.RECORDING:
        parts.append(str(ticket.get_kind_display()))
    if ticket.source == states.Source.SKILL:
        parts.append(str(ticket.get_source_display()))
    if states.is_closed(ticket.status):
        parts.append(str(ticket.get_status_display()))
    return " · ".join(parts)


def _change(ticket, previous, mark):
    if previous is None:
        return "added"
    if previous.status != ticket.status:
        return "moved"
    return "activity" if previous.mark != mark else ""


def _download(ticket, folder, result, options):
    """Copy the captures and return their links; a preview only links them."""
    if folder is None or not ticket.is_open:
        return []
    copied, failed = exports.captures(ticket, folder, copy=options.write)
    result.failed += failed
    return [_relative(path, result.path.parent) for path in copied]


def _current(ticket, previous, folder, result, options):
    """Return the entry of a ticket in the database, or None to remove it."""
    if options.prune and states.is_closed(ticket.status) and not (previous and previous.has_notes):
        if previous:
            result.tickets.append({"key": ticket.key, "status": ticket.status, "change": "removed"})
        return None
    mark = fingerprint(ticket)
    box, dropped = _carried_mark(ticket, previous, mark)
    if dropped:
        result.reset.append(ticket.key)
    result.tickets.append({"key": ticket.key, "status": ticket.status,
                           "change": _change(ticket, previous, mark)})
    files = _download(ticket, folder, result, options)
    body = report.details(ticket, files) + report.conversation(ticket, "  ")
    return pendingfile.entry(ticket.key, ticket.status, mark, _title(ticket), body, box,
                             previous.notes if previous else ())


def _missing(previous, result):
    """Keep an entry whose ticket is gone, with its notes, as closed."""
    result.tickets.append({"key": previous.key, "status": pendingfile.MISSING, "change": "missing"})
    lines = [line for line in previous.lines if line.strip()]
    if lines and pendingfile.CHECKBOX.match(lines[0]):
        lines[0] = pendingfile.CHECKBOX.sub("- [-] ", lines[0], count=1)
    else:
        # A forced update over edited lines: write a checkbox again.
        lines.insert(0, f"- [-] **{previous.key}**")
    return pendingfile.Item(previous.key, pendingfile.MISSING, previous.mark, lines,
                            previous.notes, pendingfile.checksum(lines))


def pull(path, options=PullOptions()):
    """Create the file or merge the project's tickets into it."""
    source, document = _open_file(path, options.force)
    block = document.block
    previous = block.items if block else {}
    folder = _images_folder(options.images, block, source.path)
    found = _tickets(previous)
    result = Pull(source.path, created=source.raw is None)
    entries = []
    for key in {**previous, **found}:
        if key in found:
            entry = _current(found[key], previous.get(key), folder, result, options)
        else:
            entry = _missing(previous[key], result)
        if entry:
            entries.append(entry)
    stored = _relative(folder, source.path.parent) if folder else ""
    lines = pendingfile.render(conf.current().project, entries, stored)
    result.text = pendingfile.merge(document, lines)
    result.changed = result.text != source.text
    if options.write:
        textfile.write(source, result.text)
    return result


# ------------------------------------------------------------------ push

@dataclass(frozen=True)
class Move:
    ticket: object
    target: str
    # What the team wrote in `Done:` lines.
    done: str
    mark: str


def done_note(notes, sent=()):
    """The `Done:` lines that have not been sent to the reviewer."""
    found = (DONE_LINE.match(line) for line in notes)
    lines = (match.group(1).strip() for match in found if match)
    return "\n".join(line for line in lines if line not in sent)


def _sent(ticket):
    """Lines the reviewer already received with a move to "In review"."""
    return {line for event in ticket.history.all() if event.to_status == S.IN_REVIEW
            for line in event.text.splitlines()}


def _move_for(item, ticket):
    """Return the move a changed checkbox asks for, or None if already done."""
    if ticket is None:
        raise ValidationError(_("It is not in this database."))
    if item.mark != fingerprint(ticket):
        raise ValidationError(_("It changed since it was pulled; pull again and check it."))
    if item.box == "dropped":
        raise ValidationError(_("Discard it with ticketshot_move, not from the file."))
    target = pendingfile.MARK_TARGET.get(item.box)
    if target is None:
        raise ValidationError(_("Unknown checkbox; use [ ], [/] or [x]."))
    if target == ticket.status:
        return None
    states.next_status(ticket.status, states.Action.MOVE, target)
    done = done_note(item.notes, _sent(ticket)) if target == S.IN_REVIEW else ""
    workflow.clean_text(done, required=False)
    return Move(ticket, target, done, item.mark)


def _problem(key, error):
    return f"{key}: {' '.join(error.messages)}"


def plan(path, force=False):
    """Return the moves the file asks for and the ones that cannot be made."""
    source, document = _open_file(path, force)
    if document.block is None:
        raise ValidationError(
            _("%(path)s has no tickets of project “%(project)s”; run ticketshot_pull first.") %
            {"path": source.path, "project": conf.current().project})
    marked = [item for item in document.block.items.values() if item.marked]
    found = _tickets([item.key for item in marked])
    moves, problems = [], []
    for item in marked:
        try:
            move = _move_for(item, found.get(item.key))
        except ValidationError as exc:
            problems.append(_problem(item.key, exc))
        else:
            if move:
                moves.append(move)
    return moves, problems


def _unchanged(mark):
    """Check, with the row locked, that the ticket is still as planned."""
    def guard(row):
        if fingerprint(row) != mark:
            raise ValidationError(_("It changed since it was pulled; pull again and check it."))
    return guard


def apply(moves, actor):
    """Make each move on its own; return the moved keys and the problems."""
    moved, problems = [], []
    for move in moves:
        try:
            workflow.set_status(move.ticket, move.target, actor, text=move.done,
                                implementation=move.done, guard=_unchanged(move.mark))
        except ValidationError as exc:
            problems.append(_problem(move.ticket.key, exc))
        else:
            moved.append(move.ticket.key)
    return moved, problems
