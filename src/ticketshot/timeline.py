"""Readable recording events for admin and panel."""
from django.utils.translation import gettext as _

EVENT_LABELS = {
    "start": "Recording start",
    "stop": "Recording end",
    "page": "Page load",
    "nav": "Navigation",
    "click": "Click",
    "input": "Input",
    "change": "Value change",
    "submit": "Form submission",
    "key": "Key",
    "scroll": "Scroll",
    "resize": "Resize",
    "dialog": "Page dialog",
    "native": "Browser dialog",
    "open": "New window",
    "leave": "Left the page",
    "visibility": "Tab visibility",
    "console": "Console",
    "network": "Network",
    "error": "JavaScript error",
    "capture": "Capture",
    "print": "Print",
    "limit": "Limit reached",
}

_DETAIL_KEYS = ("label", "target", "message", "url", "status", "result", "value", "y", "size")
# How each field is named in the detail, translated when shown.
KEY_LABELS = {"label": "label", "target": "target", "message": "message", "url": "URL",
              "status": "status", "result": "result", "value": "value", "y": "y", "size": "size"}


# Over a day of recording is not a time a recording can have.
MAX_MS = 10 ** 12


def clock(ms):
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return ""
    # Compared before converting: a huge integer cannot become a float.
    if not -MAX_MS <= ms <= MAX_MS:
        return ""
    seconds = ms / 1000
    return f"{int(seconds // 60):02d}:{seconds % 60:04.1f}"


def detail(event, keys=_DETAIL_KEYS):
    parts = [f"{_(KEY_LABELS.get(key, key))}: {event[key]}" for key in keys
             if event.get(key) not in (None, "")]
    server = event.get("server")
    if isinstance(server, dict) and server.get("view"):
        parts.append(f"{_('view')}: {server['view']}")
    return " · ".join(parts)[:400]


def rows(events, keys=_DETAIL_KEYS):
    """`keys` are the event fields shown in the detail."""
    return [{
        "at": clock(event.get("t")),
        "label": _(EVENT_LABELS[event["type"]]) if event.get("type") in EVENT_LABELS else event.get("type"),
        "detail": detail(event, keys),
        "tab": event["tab"][:4] if isinstance(event.get("tab"), str) else "",
    } for event in events or [] if isinstance(event, dict)]
