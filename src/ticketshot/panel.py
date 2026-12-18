"""Review panel, with tickets awaiting review first."""
import json
import uuid
from urllib.parse import urlencode

from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import (Case, Count, DateTimeField, F, OuterRef, Q, Subquery, Value, When,
                              prefetch_related_objects)
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _, gettext_lazy as _lazy
from django.views.decorators.http import require_GET, require_http_methods

from . import (assets, conf, grouping, intake, keys, permissions, queries, report, states, submission,
               timeline, users)
from .api import own_transaction, require_enabled, ticket_or_404
from .debuglog import VALID_ID
from .models import DebugRecord, TicketEvent, TicketImage, TicketSeen
from .workflow import tickets

S = states.Status
DEFAULT_FILTER = "open"
FILTERS = {
    "open": (_lazy("Open tickets"), states.OPEN),
    "in-review": (_lazy("In review"), (S.IN_REVIEW,)),
    "requested": (_lazy("Requested"), (S.REQUESTED,)),
    "in-progress": (_lazy("In progress"), (S.IN_PROGRESS,)),
    "approved": (_lazy("Approved tickets"), (S.APPROVED,)),
    "discarded": (_lazy("Discarded tickets"), (S.DISCARDED,)),
    "all": (_lazy("All"), tuple(S)),
}


def _guard(request):
    """Return None when access is allowed, otherwise login or 403 response."""
    require_enabled()
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not permissions.can_view(request.user):
        raise PermissionDenied(_("Your account cannot view tickets."))
    return None


def _base_context(request):
    config = conf.current()
    return {
        "css": assets.url(assets.PANEL_CSS),
        "project": config.project,
        "language": conf.language(),
        "can": permissions.flags(request.user),
        "user_label": users.label(request.user),
        "review_url": config.review_url,
        "review_branch": config.review_branch,
        "board_js": assets.url(f"{assets.BAR_DIR}/board.js"),
        "review_count": tickets().filter(status=S.IN_REVIEW).count(),
    }


def _search(rows, query):
    condition = (Q(note__icontains=query) | Q(trigger_path__icontains=query)
                 | Q(author_label__icontains=query) | Q(view_name__icontains=query))
    number = keys.parse(query)
    if number is not None:
        condition |= Q(number=number)
    return rows.filter(condition)


def _priority(request):
    """The priority filter as a known level, or None for all."""
    value = request.GET.get("priority", "")
    return int(value) if value in {str(p) for p in states.Priority.values} else None


def _collection(request):
    """The collection filter, or None for all; an unknown key filters nothing."""
    slug = request.GET.get("collection", "")
    return grouping.find(slug) if slug else None


def _filter_context(request):
    """Priority and collection filters, shared by the board and the list."""
    return {"priority": _priority(request), "priorities": states.Priority.choices,
            "collection": _collection(request), "collection_menu": grouping.menu(archived=True)}


def _filtered(rows, context):
    if context["priority"] is not None:
        rows = rows.filter(priority=context["priority"])
    if context["collection"] is not None:
        rows = rows.filter(memberships__collection=context["collection"])
    return rows


def _tabs(current):
    counts = dict(tickets().order_by().values_list("status").annotate(n=Count("id")))
    return [{"slug": slug, "label": label, "active": slug == current,
             "count": sum(counts.get(s, 0) for s in statuses)}
            for slug, (label, statuses) in FILTERS.items()]


@require_GET
def panel(request):
    denied = _guard(request)
    if denied:
        return denied
    if request.GET.get("view") != "list":
        return _board(request)
    return _list(request)


def _list(request):
    selected_filter = request.GET.get("status")
    current = selected_filter if selected_filter in FILTERS else DEFAULT_FILTER
    query = (request.GET.get("q") or "").strip()[:200]
    device = request.GET.get("device", "")
    filters = _filter_context(request)

    rows = _filtered(tickets().filter(status__in=FILTERS[current][1]), filters)
    if device in states.Device.values:
        rows = rows.filter(device=device)
    if query:
        rows = _search(rows, query)
    rows = (rows.annotate(image_count=Count("images"), order=queries.review_order())
            .select_related("parent").prefetch_related("collections")
            .order_by("order", "-priority", "-updated_at", "-id"))
    page = Paginator(rows, conf.current().panel_page_size).get_page(
        request.GET.get("page"))
    fresh = queries.news(page.object_list, request.user.get_username())
    for ticket in page.object_list:
        ticket.is_new = fresh.get(ticket.pk, False)

    context = _base_context(request)
    context.update({
        "page": page, "tabs": _tabs(current), "current": current, "query": query,
        "device": device, "devices": states.Device.choices, **filters,
    })
    return render(request, "ticketshot/panel/list.html", context)


def _board_rows(request, filters):
    """Board filters, including unread state before column limits."""
    query = (request.GET.get("q") or "").strip()[:200]
    device = request.GET.get("device", "")
    rows = _filtered(tickets(), filters)
    if query:
        rows = _search(rows, query)
    if device in states.Device.values:
        rows = rows.filter(device=device)
    if request.GET.get("recordings") == "1":
        rows = rows.filter(kind=states.Kind.RECORDING)
    if request.GET.get("unsolicited") == "1":
        rows = rows.filter(source=states.Source.SKILL)
    username = request.user.get_username()
    if username:
        alias = conf.database()
        last_other = (TicketEvent.objects.using(alias).filter(ticket_id=OuterRef("pk"))
                      .exclude(actor_username=username).order_by("-created_at", "-pk")
                      .values("created_at")[:1])
        last_seen = (TicketSeen.objects.using(alias).filter(ticket_id=OuterRef("pk"), username=username)
                     .values("seen_at")[:1])
        rows = rows.annotate(last_other=Subquery(last_other, output_field=DateTimeField()),
                             last_seen=Subquery(last_seen, output_field=DateTimeField()))
        rows = rows.annotate(is_new=Case(
            When(Q(last_other__isnull=False) &
                 (Q(last_seen__isnull=True) | Q(last_other__gt=F("last_seen"))),
                 then=Value(True)), default=Value(False)))
    else:
        rows = rows.annotate(is_new=Value(False))
    if request.GET.get("unread") == "1":
        rows = rows.filter(is_new=True)
    return rows, query, device


def _board(request):
    filters = _filter_context(request)
    rows, query, device = _board_rows(request, filters)
    counts = dict(rows.order_by().values("status").annotate(total=Count("pk"))
                  .values_list("status", "total"))
    image_id = (TicketImage.objects.using(conf.database()).filter(ticket_id=OuterRef("pk"))
                .order_by("position", "pk").values("pk")[:1])
    can = permissions.flags(request.user)
    target_map = {}
    labels = dict(states.BOARD_COLUMNS)
    for status, _ in states.BOARD_COLUMNS:
        targets = list(states.team_targets(status)) if can["work"] else []
        if can["approve"] and status == S.IN_REVIEW:
            targets.extend((S.APPROVED, S.REQUESTED))
        target_map[status] = [{"status": candidate, "label": str(labels[candidate])}
                              for candidate, _ in states.BOARD_COLUMNS if candidate in targets]
    columns = []
    for status, title in states.BOARD_COLUMNS:
        column_rows = (rows.filter(status=status).select_related("parent")
                       .annotate(first_image_id=Subquery(image_id))
                       .order_by("-priority", "-updated_at", "-pk"))
        if status in states.CLOSED:
            column_rows = column_rows[:10]
        cards = list(column_rows)
        for ticket in cards:
            ticket.board_targets = target_map[ticket.status]
            ticket.board_target_values = ",".join(t["status"] for t in ticket.board_targets)
        columns.append({"status": status, "title": str(title), "count": counts.get(status, 0),
                        "cards": cards, "more": status in states.CLOSED and counts.get(status, 0) > 0,
                        "list_filter": "approved" if status == S.APPROVED else "discarded"})
    # One query for every card's collections.
    prefetch_related_objects([card for column in columns for card in column["cards"]], "collections")
    context = _base_context(request)
    context.update({"columns": columns, "target_map": target_map, "query": query, "device": device,
                    "devices": states.Device.choices, **filters,
                    "only_news": request.GET.get("unread") == "1",
                    "only_flows": request.GET.get("recordings") == "1",
                    "only_skill": request.GET.get("unsolicited") == "1"})
    return render(request, "ticketshot/panel/board.html", context)


@require_GET
def panel_queue(request):
    denied = _guard(request)
    if denied:
        return denied
    pending = tickets().filter(status=S.IN_REVIEW)
    total = pending.count()
    selected = request.GET.get("ticket")
    if selected:
        number = keys.parse(selected)
        ticket = pending.filter(number=number).first() if number is not None else None
        if ticket is None:
            raise Http404(_("That ticket is not in the queue."))
    else:
        ticket = pending.order_by("created_at", "pk").first()
    position = 0
    next_key = ""
    if ticket:
        position = pending.filter(Q(created_at__lt=ticket.created_at) |
                                  Q(created_at=ticket.created_at, pk__lte=ticket.pk)).count()
        if total > 1:
            later = pending.filter(Q(created_at__gt=ticket.created_at) |
                                   Q(created_at=ticket.created_at, pk__gt=ticket.pk))
            next_ticket = later.order_by("created_at", "pk").first()
            if next_ticket is None:
                next_ticket = pending.order_by("created_at", "pk").first()
            next_key = next_ticket.key
    context = _base_context(request)
    context.update({"ticket": ticket, "images": list(ticket.images.using(conf.database()).all()) if ticket else [],
                    "position": position, "total": total, "next_key": next_key,
                    "review_count": total,
                    "review_path": _safe_review_path(request, ticket.trigger_path) if ticket else None})
    return render(request, "ticketshot/panel/queue.html", context)


def _safe_review_path(request, path):
    if (path and path.startswith("/") and not path.startswith("//")
            and url_has_allowed_host_and_scheme(path, allowed_hosts={request.get_host()})):
        return path
    return None


def _review_links(request, ticket):
    path = _safe_review_path(request, ticket.trigger_path)
    if path is None:
        return None
    return {
        "compare": f"{path}#ticketshot-compare={ticket.key}",
        "chain": f"{path}#ticketshot-chain={ticket.key}",
        "open": path,
    }


def _priority_label(value):
    try:
        return states.Priority(value).label
    except ValueError:
        return "—"


def _names(entries):
    """Names a history event kept, as they were then."""
    return ", ".join(str(entry.get("name", "")) for entry in entries or () if isinstance(entry, dict))


def _history(ticket):
    """History rows, with readable priority and collection changes."""
    events = list(ticket.history.using(conf.database()).all())
    for event in events:
        if event.kind == states.EventKind.PRIORITY:
            event.priority_change = (f"{_priority_label(event.data.get('from'))} → "
                                     f"{_priority_label(event.data.get('to'))}")
        event.collections_added = _names(event.data.get("added") or event.data.get("collections"))
        event.collections_removed = _names(event.data.get("removed"))
    return events


def _pickers(chosen):
    """Each type's collections for a form: those that take tickets, plus any chosen."""
    chosen = set(chosen)
    out = []
    for entry in grouping.menu(archived=True):
        options = [c for c in entry["collections"] if not c.archived or c.slug in chosen]
        if options:
            out.append({"type": entry["type"], "options": options, "chosen": chosen})
    return out


def _pretty(value):
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


@require_GET
def panel_detail(request, key):
    denied = _guard(request)
    if denied:
        return denied
    ticket = ticket_or_404(key)
    alias = conf.database()
    user = request.user
    queries.mark_seen(ticket, user.get_username())
    in_collections = sorted(ticket.collections.using(alias).select_related("type"),
                            key=lambda c: (c.type.position, c.type.name, c.name))
    debug_records = []
    if permissions.can_debug(user):
        debug_records = list(ticket.debug_records.using(alias).defer("data"))
    context = _base_context(request)
    context.update({
        "ticket": ticket,
        "images": list(ticket.images.using(alias).all()),
        "history": _history(ticket),
        "children": list(ticket.children.using(alias).order_by("created_at")),
        "debug_records": debug_records,
        "moves": [(s, s.label) for s in states.team_targets(ticket.status)],
        "links": _review_links(request, ticket),
        "tags_text": "\n".join(f"{name}: {where}" for name, where in (ticket.url_tags or {}).items()),
        "timeline": timeline.rows(ticket.events),
        "missing_devices": report.missing_devices(ticket),
        "priorities": states.Priority.choices,
        "can_prioritize": ticket.is_open and permissions.can_do(user, states.Action.PRIORITY),
        "in_collections": in_collections,
        "can_collect": permissions.can_do(user, states.Action.COLLECT),
        "pickers": _pickers(c.slug for c in in_collections),
        "server_json": _pretty(ticket.server_context),
        "client_json": _pretty(ticket.client_context),
        "logs_json": _pretty(ticket.logs) if ticket.logs else "",
        "flash_ok": request.GET.get("ok", "")[:300],
        "flash_error": request.GET.get("error", "")[:300],
        "in_review": ticket.status == S.IN_REVIEW,
    })
    return render(request, "ticketshot/panel/detail.html", context)


@require_GET
def panel_debug(request, key, pk):
    denied = _guard(request)
    if denied:
        return denied
    if not permissions.can_debug(request.user):
        raise PermissionDenied(_("Your account cannot view the debug log."))
    ticket = ticket_or_404(key)
    record = get_object_or_404(DebugRecord.objects.using(conf.database()), pk=pk, ticket=ticket)
    context = _base_context(request)
    context.update({
        "ticket": ticket,
        "record": record,
        "data_json": _pretty(record.data),
        "exception": (record.data or {}).get("exception", ""),
    })
    return render(request, "ticketshot/panel/debug.html", context)


# ------------------------------------------------------------- new ticket

def _new_form(request, data, errors=(), status=200):
    # Kept after any error, so the same form sent again is never a second ticket.
    client_id = str(data.get("client_id", ""))
    if not VALID_ID.fullmatch(client_id):
        client_id = str(uuid.uuid4())
    config = conf.current()
    context = _base_context(request)
    context.update({
        "data": data,
        "errors": list(errors),
        "client_id": client_id,
        "devices": states.Device.choices,
        "priorities": states.Priority.choices,
        "device": data.get("device") or states.Device.DESKTOP,
        "priority": str(data.get("priority") or states.Priority.NORMAL),
        "pickers": _pickers(data.getlist("collections") if hasattr(data, "getlist") else ())
        if permissions.can_collect(request.user) else [],
        "max_images": config.max_images,
        "max_image_mb": max(1, config.max_image_bytes // 2**20),
        "max_note": config.max_note_length,
    })
    return render(request, "ticketshot/panel/new.html", context, status=status)


@own_transaction
@require_http_methods(["GET", "POST"])
def panel_new(request):
    """Open a ticket without the bar: a note, a page, and optional images."""
    denied = _guard(request)
    if denied:
        return denied
    if not permissions.can_add(request.user):
        raise PermissionDenied(_("Your account cannot create tickets."))
    if request.method != "POST":
        return _new_form(request, {})
    try:
        new = submission.from_panel(request, request.POST, request.FILES)
        ticket, created = intake.create(new, users.Actor.from_user(request.user))
    except intake.DuplicateSubmission as exc:
        return _new_form(request, request.POST, exc.messages, status=409)
    except ValidationError as exc:
        return _new_form(request, request.POST, exc.messages, status=400)
    message = (_("%(key)s created.") if created else _("%(key)s was already created.")) % {"key": ticket.key}
    url = reverse("ticketshot:panel_detail", args=[ticket.key]) + "?" + urlencode({"ok": message})
    # 303: reloading the ticket page does not send the form again.
    return HttpResponseRedirect(url, status=303)


# ------------------------------------------------------------ collections

def _collection_or_error(slug):
    found = grouping.find(slug)
    if found is None:
        raise ValidationError(_("There is no collection “%(slug)s”.") % {"slug": str(slug)[:40]})
    return found


def _new_type(post):
    kind = grouping.create_type(name=post.get("name"), slug=post.get("slug"),
                                exclusive=post.get("exclusive") == "1")
    return _("Collection type “%(name)s” created.") % {"name": kind.name}


def _rename_type(post):
    kind = grouping.find_type(post.get("type"))
    if kind is None:
        raise ValidationError(_("There is no collection type “%(slug)s”.") % {"slug": str(post.get("type"))[:40]})
    grouping.rename_type(kind, name=post.get("name"))
    return _("Collection type “%(name)s” saved.") % {"name": kind.name}


def _new_collection(post):
    collection = grouping.create(type_slug=post.get("type"), name=post.get("name"), slug=post.get("slug"),
                                 starts_on=post.get("starts_on"), ends_on=post.get("ends_on"))
    return _("Collection “%(name)s” created.") % {"name": collection.name}


def _edit_collection(post):
    collection = grouping.update(_collection_or_error(post.get("collection")), name=post.get("name"),
                                 starts_on=post.get("starts_on"), ends_on=post.get("ends_on"))
    return _("Collection “%(name)s” saved.") % {"name": collection.name}


def _archive(post):
    collection = grouping.set_archived(_collection_or_error(post.get("collection")), True)
    return _("Collection “%(name)s” archived.") % {"name": collection.name}


def _restore(post):
    collection = grouping.set_archived(_collection_or_error(post.get("collection")), False)
    return _("Collection “%(name)s” restored.") % {"name": collection.name}


COLLECTION_ACTIONS = {"new_type": _new_type, "rename_type": _rename_type, "new": _new_collection,
                      "edit": _edit_collection, "archive": _archive, "restore": _restore}


def _collections_page(request):
    open_count = Count("memberships", filter=Q(memberships__ticket__status__in=states.OPEN))
    rows = grouping.collections().annotate(open_count=open_count, total_count=Count("memberships"))
    by_type = {}
    for collection in rows:
        by_type.setdefault(collection.type_id, []).append(collection)
    sections = []
    for kind in grouping.types():
        found = sorted(by_type.get(kind.pk, []), key=grouping.order_key)
        sections.append({"type": kind, "active": [c for c in found if not c.archived],
                         "archived": [c for c in found if c.archived]})
    context = _base_context(request)
    context.update({"sections": sections,
                    "can_manage": permissions.can_manage_collections(request.user),
                    "flash_ok": request.GET.get("ok", "")[:300],
                    "flash_error": request.GET.get("error", "")[:300]})
    return render(request, "ticketshot/panel/collections.html", context)


@require_http_methods(["GET", "POST"])
def panel_collections(request):
    """Collection types and collections: anyone who views sees them; the team manages them."""
    denied = _guard(request)
    if denied:
        return denied
    if request.method != "POST":
        return _collections_page(request)
    if not permissions.can_manage_collections(request.user):
        raise PermissionDenied(_("Your account cannot manage collections."))
    handler = COLLECTION_ACTIONS.get(request.POST.get("action", ""))
    try:
        if handler is None:
            raise ValidationError(_("Unknown action."))
        answer = {"ok": handler(request.POST)}
    except ValidationError as exc:
        answer = {"error": " ".join(exc.messages)}
    url = reverse("ticketshot:panel_collections") + "?" + urlencode(answer)
    return HttpResponseRedirect(url, status=303)
