"""Validate bar, panel, or skill input into a NewTicket."""
import hashlib
import json
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from . import (anonymize, conf, grouping, imaging, pagecontext, permissions, queries, states, urltemplate,
               users, workflow)
from .debuglog import VALID_ID
from .intake import NewImage, NewTicket

MAX_LOGS = 500
MAX_CLIENT_BYTES = 32 * 1024
MAX_VISITED = 50
MAX_REDACTIONS = 999
# Text marks per capture and characters per mark.
MAX_TEXTS = 20
# The attached JSON lists a bar submission may carry, besides its images.
JSON_FIELDS = ("logs", "events")
# Room for the multipart boundaries, headers, and text fields.
MULTIPART_MARGIN = 1024 * 1024
MAX_TEXT_LENGTH = 500
NAV_EVENTS = ("page", "nav", "submit")


# coercion

def text(value, limit):
    return str(value if value is not None else "")[:limit]


def whole(value, *, low=0, high=None):
    """Return an integer in range or None for unusual input types."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = int(value)
    if number < low or (high is not None and number > high):
        return None
    return number


def choice(value, options, default):
    return value if value in options else default


def moment(value):
    """Parse a browser ISO date into a Django-aware datetime."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if settings.USE_TZ:
        return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)
    # Without time zones, Django stores naive local time.
    return timezone.make_naive(parsed) if timezone.is_aware(parsed) else parsed


def priority(value):
    """A known priority level, as a whole number; anything else is Normal."""
    if isinstance(value, str):
        digits = value.strip()
        value = int(digits) if digits.isascii() and digits.isdigit() and len(digits) <= 2 else None
    if isinstance(value, bool) or not isinstance(value, int):
        return states.Priority.NORMAL
    return value if value in states.Priority.values else states.Priority.NORMAL


def collections(values, user=None):
    """The collections a new ticket starts in, from their keys.

    `user` is whoever creates it from the bar or the panel; a command
    passes none, because it already writes as the team.
    """
    if values in (None, "", []):
        return ()
    if not isinstance(values, (list, tuple)):
        raise ValidationError(_("Collections must be a list of keys."))
    if user is not None and not permissions.can_collect(user):
        raise ValidationError(_("Your account cannot choose collections."))
    chosen = grouping.resolve(values)
    grouping.check_exclusive(chosen)
    grouping.check_open(chosen)
    return tuple(chosen)


def note(value):
    return workflow.clean_text(value, required=True, missing=_("Describe what you want to change and where."))


def parent(key):
    if not key:
        return None
    found = workflow.find(key)
    if found is None:
        raise ValidationError(_("Ticket %(key)s does not exist.") % {"key": key})
    if found.status == states.Status.DISCARDED:
        raise ValidationError(_("%(key)s is discarded; create a new ticket.") % {"key": found.key})
    return found


# Only content-defining fields belong in the submission fingerprint.
# Ignore changing retry details such as time, scroll, and context.
HASHED_FIELDS = ("kind", "device", "note", "trigger_url", "visited_urls", "logs", "events",
                 "duration_ms", "recording_id")


def _hashed_fields(fields):
    hashed = {name: fields.get(name) for name in HASHED_FIELDS}
    # Only a chosen priority counts, so a retry of a submission sent before
    # priorities existed keeps its fingerprint.
    if fields.get("priority", states.Priority.NORMAL) != states.Priority.NORMAL:
        hashed["priority"] = int(fields["priority"])
    return hashed


def _hashed_image(image, texts):
    # Same reason: an image without texts hashes as it did before them.
    fields = {name: value for name, value in image.fields.items()
              if name != "annotation_texts" or (texts and value)}
    return {"sha256": image.clean.sha256, **fields}


def submission_hash(fields, images, parent_key, reject_parent, *, texts=True, chosen=()):
    """Fingerprint identical draft content identically across retries.

    With `texts=False` it is the fingerprint 0.3.0 gave the same draft.
    `chosen` collections count only when there are some, like priority.
    """
    canonical = {
        "fields": _hashed_fields(fields),
        "parent": parent_key or "",
        "reject": reject_parent,
        "images": [_hashed_image(i, texts) for i in images],
    }
    if chosen:
        canonical["collections"] = sorted(c.slug for c in chosen)
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# bar

def parse_payload(raw):
    try:
        payload = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ValidationError(_("The submission is not valid JSON.")) from exc
    if not isinstance(payload, dict):
        raise ValidationError(_("The submission must be an object."))
    return payload


def _json_file(files, name):
    """Parse a bounded attached JSON list, defaulting to empty."""
    upload = files.get(name)
    if upload is None:
        return []
    if upload.size > conf.current().max_json_bytes:
        raise ValidationError(_("“%(name)s” is too large.") % {"name": name})
    try:
        value = json.loads(upload.read().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError(_("“%(name)s” is not valid JSON.") % {"name": name}) from exc
    return value if isinstance(value, list) else []


def _kind(payload):
    kind = payload.get("kind") or states.Kind.NOTE
    if kind not in states.Kind.values:
        raise ValidationError(_("Unknown ticket type."))
    return kind


def _image_limit(kind):
    config = conf.current()
    # Recording consists of start, steps, and end.
    return config.recording_max_steps + 2 if kind == states.Kind.RECORDING else config.max_images


def _image_metas(payload, files, kind):
    metas = payload.get("images") or []
    if not isinstance(metas, list):
        raise ValidationError(_("The image list is invalid."))
    if not metas:
        raise ValidationError(_("A ticket needs at least one capture."))
    if len(metas) > _image_limit(kind):
        raise ValidationError(_("A ticket allows up to %(limit)s images.") % {"limit": _image_limit(kind)})
    fields = [m.get("field") if isinstance(m, dict) else None for m in metas]
    if any(not isinstance(field, str) or field not in files for field in fields):
        raise ValidationError(_("One of the listed images is missing."))
    # Those names carry the JSON lists, which are read as such.
    if any(field in JSON_FIELDS for field in fields):
        raise ValidationError(_("The image list is invalid."))
    if len(set(fields)) != len(fields):
        raise ValidationError(_("One image is listed twice."))
    _only_listed_files(files, fields)
    return metas


def _only_listed_files(files, fields):
    """Refuse files the submission does not list, or sends twice, before reading any."""
    repeated = getattr(files, "getlist", lambda name: [files[name]])
    if any(name not in fields and name not in JSON_FIELDS for name in files) \
            or any(len(repeated(name)) > 1 for name in files):
        raise ValidationError(_("The submission carries files it does not list."))


def request_budget():
    """The largest request body each form sends, for the web server's limit.

    Django reads a POST's whole body before any view (the CSRF check does),
    so only the web server can refuse a larger one.
    """
    config = conf.current()
    images = max(config.max_images, config.recording_max_steps + 2)
    return {
        "bar": images * config.max_image_bytes + len(JSON_FIELDS) * config.max_json_bytes
        + MULTIPART_MARGIN,
        "panel": config.max_images * config.max_image_bytes + MULTIPART_MARGIN,
    }


def _client(payload):
    client = payload.get("client")
    if not isinstance(client, dict) or len(json.dumps(client)) > MAX_CLIENT_BYTES:
        return {}
    return client


def _device(value, client):
    if value in states.Device.values:
        return value
    viewport = client.get("viewport")
    width = whole(viewport.get("width")) if isinstance(viewport, dict) else None
    if width and width < conf.current().device_breakpoint:
        return states.Device.MOBILE
    return states.Device.DESKTOP


def _verified_events(events):
    """Replace each page token with its verified summary."""
    clean = []
    for event in events[: conf.current().recording_max_events]:
        if not isinstance(event, dict):
            continue
        event = dict(event)
        # Only a verified signature may say what the server saw.
        event.pop("server", None)
        event.pop("verified", None)
        if "url" in event:
            event["url"] = anonymize.url(event["url"])
        if event.get("type") == "network" and "target" in event:
            event["target"] = anonymize.url(event["target"])
        token = event.pop("token", None)
        if token:
            context, ok = pagecontext.unsign(token)
            event["server"] = pagecontext.summary(context) if ok else {}
            event["verified"] = ok
        clean.append(event)
    return clean


def _visited(metas, events):
    """Return visited URLs in order without duplicates."""
    candidates = [m.get("pageUrl") for m in metas]
    candidates += [e.get("url") for e in events if e.get("type") in NAV_EVENTS]
    ordered = dict.fromkeys(urltemplate.relative(anonymize.url(url)) for url in candidates if url)
    return list(ordered)[:MAX_VISITED]


def _image_device(value, ticket_device, method=None):
    if value in states.IMAGE_DEVICES:
        return value
    # Nobody said which device an uploaded image shows: it stays unknown.
    if method == states.ImageMethod.UPLOAD:
        return ""
    return ticket_device if ticket_device in states.IMAGE_DEVICES else ""


def annotation_texts(value):
    """The texts written on a capture: strings, trimmed, cut, and counted."""
    if value is None:
        # A bar older than texts sent none: stored as unknown, like 0.3.0
        # did, so a newer bar retrying the same draft still matches it.
        return None
    if not isinstance(value, list):
        return []
    # Trimmed before cutting, so leading spaces do not use up the room.
    found = (text(item.strip(), MAX_TEXT_LENGTH).strip() for item in value if isinstance(item, str))
    return [item for item in found if item][:MAX_TEXTS]


def _bar_image(meta, files, device):
    image_context, _ok = pagecontext.unsign(meta.get("pageToken"))
    method = choice(meta.get("method"), (states.ImageMethod.DOM, states.ImageMethod.DISPLAY,
                                         states.ImageMethod.UPLOAD), states.ImageMethod.DOM)
    return NewImage(imaging.normalize_upload(files[meta["field"]]), {
        "role": choice(meta.get("role"), states.ImageRole.values, states.ImageRole.MANUAL),
        "method": method,
        "device": _image_device(meta.get("device"), device, method),
        "edited": bool(meta.get("edited")),
        "redactions": whole(meta.get("redactions"), high=MAX_REDACTIONS) or 0,
        "caption": text(meta.get("caption"), 500),
        "annotation_texts": annotation_texts(meta.get("texts")),
        "page_url": text(anonymize.url(meta.get("pageUrl")), 4000),
        "page_title": text(meta.get("pageTitle"), 300),
        "view_name": text(image_context.get("view", {}).get("name"), 200),
        "captured_at": moment(meta.get("capturedAt")),
        "offset_ms": whole(meta.get("offsetMs")),
    })


def _client_id(payload):
    value = payload.get("clientId")
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not VALID_ID.fullmatch(value):
        raise ValidationError(_("The draft ID is invalid."))
    return value


def _recording_id(payload, kind):
    value = payload.get("recordingId") if kind == states.Kind.RECORDING else None
    return value if isinstance(value, str) and VALID_ID.fullmatch(value) else ""


def _server_fields(server, trigger_path):
    """Return server page details such as view, route, and version."""
    view = server.get("view", {})
    app = server.get("app") or {}
    suggested = urltemplate.suggest(view.get("route", ""), view.get("kwargs") or {}, trigger_path)
    return {
        "view_name": text(view.get("name"), 200),
        "route": text(view.get("route"), 300),
        "route_kwargs": view.get("kwargs") or {},
        "url_template": suggested.template,
        "url_tags": suggested.tags,
        "app_version": text(app.get("version"), 100),
        "revision": app.get("revision") if isinstance(app.get("revision"), dict) else {},
    }


def _author_fields(request):
    actor = users.Actor.from_user(request.user)
    return {
        "author_username": actor.username,
        "author_label": actor.label,
        "author_groups": users.group_names(request.user),
        "base_url": request.build_absolute_uri("/").rstrip("/")[:300],
    }


def _recording_fields(payload, kind, files):
    events = _verified_events(_json_file(files, "events"))
    recording = kind == states.Kind.RECORDING
    return {
        "events": events,
        "duration_ms": whole(payload.get("durationMs")) if recording else None,
        "recording_id": _recording_id(payload, kind),
    }


# Bar logs may contain URLs for request, page, and error source.
LOG_URL_KEYS = ("url", "page", "source")


def _masked_log(entry):
    if not isinstance(entry, dict):
        return entry
    return {**entry, **{key: anonymize.url(entry[key]) for key in LOG_URL_KEYS if key in entry}}


def _masked_logs(files):
    """Copy logs with all stored URLs masked."""
    return [_masked_log(entry) for entry in _json_file(files, "logs")[:MAX_LOGS]]


def from_bar(request, payload, files):
    """Convert a bar submission to NewTicket or raise ValidationError."""
    note_text = note(payload.get("note"))
    kind = _kind(payload)
    metas = _image_metas(payload, files, kind)
    client = dict(_client(payload))
    for key in ("url", "referrer"):
        if key in client:
            client[key] = anonymize.url(client[key])
    device = _device(payload.get("device"), client)
    parent_ticket = parent(payload.get("parent"))
    recording = _recording_fields(payload, kind, files)
    # Validate and re-encode every image before storing any.
    images = tuple(_bar_image(meta, files, device) for meta in metas)
    server, verified = pagecontext.unsign(payload.get("pageToken"))
    trigger = text(anonymize.url(payload.get("pageUrl")), 4000) or \
        text(anonymize.url(metas[0].get("pageUrl")), 4000)
    trigger_path = urltemplate.relative(trigger)[:1000]
    fields = {
        "kind": kind,
        "status": states.Status.REQUESTED,
        "device": device,
        "source": states.Source.BAR,
        "priority": priority(payload.get("priority")),
        "note": note_text,
        "client_id": _client_id(payload),
        "trigger_url": trigger,
        "trigger_path": trigger_path,
        "page_title": text(payload.get("pageTitle"), 300),
        "visited_urls": _visited(metas, recording["events"]),
        "server_context": server,
        "context_verified": verified,
        "client_context": client,
        "logs": _masked_logs(files),
        "storage_mode": conf.current().storage,
        **_server_fields(server, trigger_path),
        **_author_fields(request),
        **recording,
    }
    reject = bool(payload.get("rejectParent")) and parent_ticket is not None \
        and permissions.can_approve(request.user)
    chosen = collections(payload.get("collections"), request.user)
    fields["submission_hash"] = submission_hash(fields, images, payload.get("parent"), reject,
                                                chosen=chosen)
    # A draft 0.3.0 stored, retried now with its texts, is still the same.
    older = submission_hash(fields, images, payload.get("parent"), reject, texts=False,
                            chosen=chosen)
    return NewTicket(fields, images, parent=parent_ticket, reject_parent=reject,
                     older_hash=older if older != fields["submission_hash"] else "",
                     collections=chosen)


# skill

def _check_skill_args(device, status, images):
    if device not in states.Device.values:
        raise ValidationError(_("Device must be desktop, mobile, or both."))
    if status not in states.SKILL_START:
        raise ValidationError(_("A skill ticket starts In progress or Change requested."))
    if not images:
        raise ValidationError(_("The skill must attach at least one capture."))
    if len(images) > conf.current().max_images:
        raise ValidationError(_("A ticket allows up to %(limit)s images.") % {"limit": conf.current().max_images})


def _skill_images(images, url):
    """Validate images from disk with path, device, and caption."""
    now = timezone.now()
    return tuple(NewImage(imaging.normalize(Path(path).read_bytes()), {
        "role": states.ImageRole.MANUAL,
        "method": states.ImageMethod.AUTOMATED,
        "device": image_device if image_device in states.IMAGE_DEVICES else "",
        "caption": text(caption, 500),
        "page_url": text(url, 4000),
        "captured_at": now,
    }) for path, image_device, caption in images)


def from_files(*, note_text, url, images, device, actor, implementation="", parent_key="",
               template="", tags=None, status=states.Status.IN_PROGRESS, base_url="",
               revision=None, app_version="", priority_level=states.Priority.NORMAL,
               collection_keys=()):
    """Create a NewTicket from an unsolicited change and disk captures."""
    note_text = note(note_text)
    chosen = collections(list(collection_keys))
    if priority_level not in states.Priority.values:
        raise ValidationError(_("Priority must be low, normal, high, or urgent."))
    _check_skill_args(device, status, images)
    parent_ticket = parent(parent_key)
    url = anonymize.url(url)
    trigger_path = urltemplate.relative(url)[:1000]
    built = urltemplate.build(template or urltemplate.suggest("", {}, trigger_path).template,
                              tags or {})
    fields = {
        "kind": states.Kind.NOTE,
        "status": status,
        "device": device,
        "source": states.Source.SKILL,
        "priority": priority_level,
        "note": note_text,
        "trigger_url": text(url, 4000),
        "trigger_path": trigger_path,
        "view_name": text(queries.resolve_view(trigger_path), 200),
        "url_template": built.template,
        "url_tags": built.tags,
        "visited_urls": [trigger_path],
        "author_username": actor.username,
        "author_label": actor.label,
        # The site, not a page: paths and logins stay out.
        "base_url": text(anonymize.site(base_url), 300),
        "app_version": text(app_version, 100),
        "revision": revision or {},
        "implementation_note": text(implementation, conf.current().max_note_length),
        "storage_mode": conf.current().storage,
    }
    return NewTicket(fields, _skill_images(images, url), parent=parent_ticket, collections=chosen)


# ------------------------------------------------------------------ panel

# Each file input of the panel's form, and the device its images show.
PANEL_IMAGE_FIELDS = {"images_desktop": states.Device.DESKTOP, "images_mobile": states.Device.MOBILE}
DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin(scheme, netloc):
    """(scheme, host, port) with the scheme's port when none is written."""
    parts = urlsplit(f"{scheme}://{netloc}")
    port = parts.port
    return scheme, (parts.hostname or "").lower(), DEFAULT_PORTS.get(scheme) if port is None else port


def page(value, request):
    """A page of this site as an absolute URL, or "" when none is given.

    Only a path that starts with one "/", or a URL with this request's
    scheme, host, and port: the panel opens it on its own site.
    """
    value = str(value or "").strip()
    if not value:
        return ""
    refused = ValidationError(_("The page must be on this site: write its path, like /orders/."))
    try:
        parts = urlsplit(value)
        if parts.scheme or parts.netloc:
            if parts.scheme not in DEFAULT_PORTS or parts.username or parts.password \
                    or _origin(parts.scheme, parts.netloc) != _origin(request.scheme, request.get_host()):
                raise refused
        elif not value.startswith("/") or value[1:2] in ("/", "\\"):
            raise refused
    except ValueError as exc:  # An invalid port.
        raise refused from exc
    local = parts.path or "/"
    if parts.query:
        local += "?" + parts.query
    if not url_has_allowed_host_and_scheme(local, allowed_hosts={request.get_host()}):
        raise refused
    return text(anonymize.url(request.build_absolute_uri(local)), 4000)


def _panel_uploads(files):
    """(upload, device) for each attached image, after counting them."""
    if any(name not in PANEL_IMAGE_FIELDS for name in files):
        raise ValidationError(_("The submission carries files it does not list."))
    uploads = [(upload, device) for name, device in PANEL_IMAGE_FIELDS.items()
               for upload in files.getlist(name)]
    limit = conf.current().max_images
    if len(uploads) > limit:
        raise ValidationError(_("A ticket allows up to %(limit)s images.") % {"limit": limit})
    return uploads


def _panel_image(upload, device):
    try:
        clean = imaging.normalize_upload(upload)
    except ValidationError as exc:
        raise ValidationError(_("“%(name)s”: %(error)s") % {
            "name": text(upload.name, 100), "error": " ".join(exc.messages)}) from exc
    # Unknown where text was drawn, and when it was taken: left empty, so the
    # same files give the same fingerprint on a retry.
    return NewImage(clean, {
        "role": states.ImageRole.MANUAL, "method": states.ImageMethod.UPLOAD, "device": device,
        "edited": False, "redactions": 0, "caption": "", "annotation_texts": None,
        "page_url": "", "page_title": "", "view_name": "", "captured_at": None, "offset_ms": None,
    })


def from_panel(request, data, files):
    """Convert the panel's new-ticket form to NewTicket or raise ValidationError."""
    note_text = note(data.get("note"))
    device = data.get("device")
    if device not in states.Device.values:
        raise ValidationError(_("Device must be desktop, mobile, or both."))
    level = data.get("priority")
    if str(level) not in {str(value) for value in states.Priority.values}:
        raise ValidationError(_("Priority must be low, normal, high, or urgent."))
    # The form always carries one: without it, a resend would be a second ticket.
    client_id = _client_id({"clientId": data.get("client_id")})
    if client_id is None:
        raise ValidationError(_("The form is incomplete: send it again."))
    trigger = page(data.get("page"), request)
    uploads = _panel_uploads(files)
    images = tuple(_panel_image(upload, image_device) for upload, image_device in uploads)
    trigger_path = urltemplate.relative(trigger)[:1000] if trigger else ""
    # Only a path: its template is the path itself, with no tags.
    built = urltemplate.suggest("", {}, trigger_path) if trigger_path else urltemplate.UrlTemplate("", {})
    fields = {
        "kind": states.Kind.NOTE,
        "status": states.Status.REQUESTED,
        "device": device,
        "source": states.Source.PANEL,
        "priority": int(level),
        "note": note_text,
        "client_id": client_id,
        "trigger_url": trigger,
        "trigger_path": trigger_path,
        "view_name": text(queries.resolve_view(trigger_path), 200) if trigger_path else "",
        "url_template": built.template,
        "url_tags": built.tags,
        "visited_urls": [trigger_path] if trigger_path else [],
        "storage_mode": conf.current().storage,
        **_author_fields(request),
    }
    chosen = collections([key for key in data.getlist("collections") if key], request.user)
    fields["submission_hash"] = submission_hash(fields, images, "", False, chosen=chosen)
    return NewTicket(fields, images, collections=chosen)
