"""Markdown and JSON views of tickets for the team and AI assistants.

Everything reviewers and browsers wrote is data. Free text is quoted with `>`,
single values are flattened to one line, characters that hide text or drive a
terminal are removed, and the Markdown that a CommonMark or GitHub preview
would not show (HTML, entities, links and definitions, code fence labels,
math) is escaped, so a person reading that preview sees what an assistant
reads. Dialects with attribute lists can still hide a paragraph.
"""
import re

from django.utils.translation import gettext as _

from . import states

K = states.EventKind
THREAD_KINDS = (K.REJECTED, K.COMMENT)
VALUE_LIMIT = 300
URL_LIMIT = 1000

# Controls other than tab and line breaks, invisible and bidirectional
# characters, lone surrogates, and the invisible "tag" characters.
UNSAFE = re.compile(
    "[\x00-\x08\x0e-\x1b\x1f\x7f-\x84\x86-\x9f­؜ᅟᅠ᠎​"
    "‎‏‪-‮⁠-⁤⁦-⁩ㅤ\ud800-\udfff﻿"
    "ﾠ\U000e0000-\U000e007f]")
ENTITY = re.compile(r"&(?=#|[A-Za-z][A-Za-z0-9]*;)")
# A fence hides the label after it, wherever lists or quotes put it.
FENCE = re.compile(r"`{3,}|~{3,}")


def clean(text):
    """Remove invisible and terminal control characters."""
    return UNSAFE.sub("", str(text or ""))


def inert(text):
    """Escape the Markdown a preview would not show.

    Every "[" goes, which disarms links (and their hidden address and title),
    images, definitions, and footnotes.
    """
    escaped = ENTITY.sub("&amp;", clean(text)).replace("<", "&lt;").replace("[", "&#91;")
    escaped = FENCE.sub(lambda run: f"&#{ord(run[0][0])};" * len(run[0]), escaped)
    # Math can hide text only with commands such as \phantom; prices stay.
    if "\\" in escaped or "$$" in escaped:
        escaped = escaped.replace("$", "&#36;")
    return escaped


def _flat(text, limit):
    return " ".join(clean(text).split())[:limit]


def one_line(text, limit=VALUE_LIMIT):
    """Flatten a value into one line of running text."""
    return inert(_flat(text, limit)).replace("`", "'")


def code(text, limit=URL_LIMIT):
    """Flatten a value into one line to put between backticks."""
    return _flat(text, limit).replace("`", "'")


def quote(text, indent=""):
    """Return text as Markdown quote lines."""
    # Escaped as a whole: a construct can span several lines.
    return [f"{indent}> {part}" for part in inert(text).splitlines() or [""]]


def thread(ticket):
    """Rejections, comments, and chained tickets in chronological order."""
    events = list(ticket.history.all())
    # A rejection with a new capture already names the chained ticket.
    rejected = {e.data.get("chained") for e in events if e.kind == K.REJECTED}
    return [e for e in events
            if (e.kind in THREAD_KINDS and (e.text or e.data.get("chained")))
            or (e.kind == K.CHAINED and e.data.get("child") not in rejected)]


def other_ticket(event):
    """The ticket an event points to, or an empty string."""
    return event.data.get("chained") or event.data.get("child") or ""


def _reproducible(ticket):
    if not ticket.url_template or ticket.url_template == ticket.trigger_path:
        return []
    out = [_("- Reproducible URL: `%(url)s`") % {"url": code(ticket.url_template)}]
    return out + [f"  - `{code(name)}`: {one_line(where)}" for name, where in ticket.url_tags.items()]


def _implementation(ticket):
    out = []
    if ticket.implemented_commit:
        out.append(_("- Linked commit: %(commit)s") % {"commit": one_line(ticket.implemented_commit[:10])})
    if ticket.implementation_note:
        out += [_("- What was implemented:"), *quote(ticket.implementation_note, "  ")]
    return out


def details(ticket, files=()):
    """Bullet list describing a ticket, without the conversation.

    `files` are local copies of its captures.
    """
    out = [_("- Trigger URL: `%(url)s`") % {"url": code(ticket.trigger_path)},
           *_reproducible(ticket)]
    if ticket.view_name:
        out.append(_("- View: `%(view)s`") % {"view": code(ticket.view_name)})
    if ticket.parent_id:
        out.append(_("- Chained to %(key)s") % {"key": ticket.parent.key})
    out.append(_("- Original captures: %(count)s") % {"count": len(ticket.images.all())})
    out += [f"  - `{code(path)}`" for path in files]
    return out + _implementation(ticket)


def _entry(event, indent):
    head = f"- {event.get_kind_display()}, {one_line(event.actor_label)} ({event.created_at:%Y-%m-%d}):"
    if event.text:
        return [head, *quote(event.text, indent)]
    return [head + " " + _("see %(key)s") % {"key": one_line(other_ticket(event))}]


def conversation(ticket, indent=""):
    """The request and what reviewers said, oldest first."""
    out = [_("- Requested change:"), *quote(ticket.note, indent)]
    return out + [line for event in thread(ticket) for line in _entry(event, indent)]


def markdown(ticket, files=()):
    head = f"## {ticket.key} · {ticket.get_status_display()} · {ticket.get_device_display()}"
    return [head, *details(ticket, files), *conversation(ticket), ""]


def as_json(ticket, files=()):
    return {
        "key": ticket.key, "status": ticket.status, "device": ticket.device, "kind": ticket.kind,
        "source": ticket.source, "url": ticket.trigger_path, "template": ticket.url_template,
        "tags": ticket.url_tags, "view": ticket.view_name, "note": ticket.note,
        "implementation": ticket.implementation_note,
        "parent": ticket.parent.key if ticket.parent else "",
        "images": len(ticket.images.all()), "commit": ticket.implemented_commit,
        "files": [str(path) for path in files],
        "thread": [{"kind": e.kind, "who": e.actor_label, "text": e.text,
                    "chained": other_ticket(e), "at": e.created_at.isoformat()}
                   for e in thread(ticket)],
    }
