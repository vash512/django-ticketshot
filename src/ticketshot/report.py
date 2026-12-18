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

from . import anonymize, pagecontext, states, timeline

K = states.EventKind
THREAD_KINDS = (K.REJECTED, K.COMMENT)
VALUE_LIMIT = 300
URL_LIMIT = 1000
# Recorded events a person did or saw; console and network stay in the panel.
STEP_TYPES = ("start", "stop", "page", "nav", "click", "input", "change", "submit", "dialog",
              "native", "open", "error", "capture")
STEP_KEYS = ("label", "target", "url", "status", "result")
STEP_LIMIT = 40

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


def _version(ticket):
    """App version, capture commit, and branch, when known."""
    revision = ticket.revision if isinstance(ticket.revision, dict) else {}
    parts = [one_line(ticket.app_version, 100)] if ticket.app_version else []
    if revision.get("commit"):
        parts.append(f"`{code(str(revision['commit'])[:10], 10)}`")
    if revision.get("branch"):
        parts.append(one_line(revision["branch"], 200))
    return " · ".join(parts)


def _origin(ticket):
    """Where, with which version, by whom, and when the capture was taken."""
    out = []
    site = anonymize.site(ticket.base_url)
    if site:
        out.append(_("- Site: `%(site)s`") % {"site": code(site, 300)})
    version = _version(ticket)
    if version:
        out.append(_("- Version: %(version)s") % {"version": version})
    who = one_line(ticket.author_label) or "—"
    out.append(_("- Requested by %(who)s on %(date)s") % {
        "who": who, "date": f"{ticket.created_at:%Y-%m-%d %H:%M}"})
    return out


def capture_texts(ticket):
    """`(position, texts)` for each capture whose image shows written text."""
    return [(position, image.annotation_texts)
            for position, image in enumerate(ticket.images.all(), 1) if image.annotation_texts]


def _texts(ticket):
    out = []
    for position, texts in capture_texts(ticket):
        out.append(_("- Text written on capture %(position)s:") % {"position": position})
        out += quote("\n".join(texts), "  ")
    return out


def missing_devices(ticket):
    """Notices for the devices the ticket names and no capture shows."""
    found = states.missing_devices(ticket.device, (image.device for image in ticket.images.all()))
    labels = {states.Device.DESKTOP: _("No desktop capture"),
              states.Device.MOBILE: _("No mobile capture")}
    return [labels[device] for device in found]


def steps(ticket):
    """Readable recorded steps a person did or saw, oldest first.

    Only fields that name where and what (no messages or values) leave the
    panel.
    """
    if ticket.kind != states.Kind.RECORDING:
        return []
    events = [_step(e) for e in ticket.events or [] if isinstance(e, dict) and e.get("type") in STEP_TYPES]
    return timeline.rows(events, STEP_KEYS)


def _step(event):
    """Plain values of the exported fields only, with URLs reduced to names.

    The server's view stays in the panel: tickets stored before 0.4.0 could
    carry one the browser wrote, so its origin cannot be shown here.
    """
    out = {"type": event["type"], "t": event.get("t"), "tab": event.get("tab")}
    for key in STEP_KEYS:
        value = event.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        out[key] = pagecontext.names_only(value) if key == "url" else value
    return out


def _step_line(row):
    head = f"  - {one_line(row['at'], 20)} · {one_line(row['label'], 60)}"
    return f"{head}: {one_line(row['detail'])}" if row["detail"] else head


def _steps(ticket):
    rows = steps(ticket)
    if not rows:
        return []
    out = [_("- Recorded steps: %(count)s") % {"count": len(rows)}]
    out += [_step_line(row) for row in rows[:STEP_LIMIT]]
    if len(rows) > STEP_LIMIT:
        out.append("  - " + _("%(count)s more in the panel") % {"count": len(rows) - STEP_LIMIT})
    return out


def _collections(ticket):
    """Each collection with its key, which commands take."""
    found = list(ticket.collections.all())
    if not found:
        return []
    names = ", ".join(f"{one_line(c.name, 120)} (`{code(c.slug, 40)}`)" for c in found)
    return [_("- Collections: %(names)s") % {"names": names}]


def collections_label(ticket):
    """The names of a ticket's collections, for a title line."""
    return ", ".join(one_line(c.name, 120) for c in ticket.collections.all())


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
    out += _collections(ticket)
    out += _origin(ticket)
    out.append(_("- Original captures: %(count)s") % {"count": len(ticket.images.all())})
    out += [f"  - `{code(path)}`" for path in files]
    out += _texts(ticket)
    out += [f"- {notice}" for notice in missing_devices(ticket)]
    return out + _steps(ticket) + _implementation(ticket)


def _entry(event, indent):
    head = f"- {event.get_kind_display()}, {one_line(event.actor_label)} ({event.created_at:%Y-%m-%d}):"
    if event.text:
        return [head, *quote(event.text, indent)]
    return [head + " " + _("see %(key)s") % {"key": one_line(other_ticket(event))}]


def conversation(ticket, indent=""):
    """The request and what reviewers said, oldest first."""
    out = [_("- Requested change:"), *quote(ticket.note, indent)]
    return out + [line for event in thread(ticket) for line in _entry(event, indent)]


def priority_label(ticket):
    """The priority's name when it is not Normal, which goes unsaid."""
    if ticket.priority == states.Priority.NORMAL:
        return ""
    return _("%(priority)s priority") % {"priority": ticket.get_priority_display()}


def markdown(ticket, files=()):
    parts = [ticket.key, str(ticket.get_status_display()), str(ticket.get_device_display()),
             priority_label(ticket), collections_label(ticket)]
    head = "## " + " · ".join(part for part in parts if part)
    return [head, *details(ticket, files), *conversation(ticket), ""]


def _json_steps(ticket):
    rows = steps(ticket)
    return {"steps": rows[:STEP_LIMIT], "more_steps": max(0, len(rows) - STEP_LIMIT)}


def as_json(ticket, files=()):
    return {
        "key": ticket.key, "status": ticket.status, "device": ticket.device, "kind": ticket.kind,
        "priority": states.Priority(ticket.priority).name.lower(),
        "collections": [{"key": c.slug, "name": c.name, "type": c.type.slug} for c in ticket.collections.all()],
        "source": ticket.source, "url": ticket.trigger_path, "template": ticket.url_template,
        "tags": ticket.url_tags, "view": ticket.view_name, "note": ticket.note,
        "implementation": ticket.implementation_note,
        "parent": ticket.parent.key if ticket.parent else "",
        "images": len(ticket.images.all()), "commit": ticket.implemented_commit,
        "files": [str(path) for path in files],
        "site": anonymize.site(ticket.base_url), "version": ticket.app_version,
        "revision": ticket.revision if isinstance(ticket.revision, dict) else {},
        "author": ticket.author_label, "created": ticket.created_at.isoformat(),
        **_json_steps(ticket),
        "capture_texts": [{"capture": position, "texts": texts}
                          for position, texts in capture_texts(ticket)],
        "missing_devices": list(states.missing_devices(
            ticket.device, (image.device for image in ticket.images.all()))),
        "thread": [{"kind": e.kind, "who": e.actor_label, "text": e.text,
                    "chained": other_ticket(e), "at": e.created_at.isoformat()}
                   for e in thread(ticket)],
    }
