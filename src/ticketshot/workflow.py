"""The only writer of ticket status and history."""
from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from . import conf, grouping, keys, states, urltemplate
from .models import Counter, Ticket, TicketCollection, TicketEvent

S = states.Status
A = states.Action


def tickets():
    """Tickets belonging to the configured project."""
    return Ticket.objects.using(conf.database()).filter(project=conf.current().project)


def find(key):
    number = keys.parse(key)
    if number is None:
        return None
    return tickets().filter(number=number).first()


def next_number(project):
    """Allocate the next project ticket number inside a transaction."""
    alias = conf.database()
    counter, _ = Counter.objects.using(alias).select_for_update().get_or_create(project=project)
    if counter.value == 0:
        # Continue after any existing tickets added by other means.
        last = Ticket.objects.using(alias).filter(project=project).aggregate(
            last=Max("number"))["last"] or 0
        counter.value = last
    counter.value += 1
    counter.save(using=alias, update_fields=["value"])
    return counter.value


def add_event(ticket, kind, actor, *, text="", from_status="", to_status="", data=None):
    return TicketEvent.objects.using(conf.database()).create(
        ticket=ticket, kind=kind, actor_username=actor.username, actor_label=actor.label,
        text=text, from_status=from_status, to_status=to_status, data=data or {})


def clean_text(text, *, required, missing=None):
    """Trim and validate note or comment text against its limit."""
    text = str(text or "").strip()
    if required and not text:
        raise ValidationError(missing or _("Write a note."))
    if len(text) > conf.current().max_note_length:
        raise ValidationError(_("The text is too long."))
    return text


# locking

def _locked(ticket):
    """Lock the ticket row until this transaction ends."""
    return Ticket.objects.using(conf.database()).select_for_update().get(pk=ticket.pk)


def _refresh(ticket, fresh):
    """Copy saved values back to the caller's ticket instance."""
    ticket.__dict__.update({f.attname: getattr(fresh, f.attname) for f in Ticket._meta.concrete_fields})
    return ticket


def _set_status(row, to, actor, kind, *, text="", data=None, implementation=""):
    previous = row.status
    row.status = to
    row.closed_at = timezone.now() if states.is_closed(to) else None
    fields = ["status", "closed_at", "updated_at"]
    if implementation:
        row.implementation_note = implementation
        fields.append("implementation_note")
    row.save(using=conf.database(), update_fields=fields)
    add_event(row, kind, actor, text=text, from_status=previous, to_status=to, data=data)


def change_status(ticket, action, actor, *, to="", text="", data=None, implementation="",
                  guard=None):
    """Move, approve, or reject using states.next_status rules.

    `implementation` replaces what the team says it implemented. `guard`
    receives the locked row and raises ValidationError to cancel the change.
    """
    required = action == A.REJECT and not (data or {}).get("chained")
    text = clean_text(text, required=required, missing=_("Describe what still does not work."))
    implementation = clean_text(implementation, required=False)
    with transaction.atomic(using=conf.database()):
        row = _locked(ticket)
        if guard is not None:
            guard(row)
        target = states.next_status(row.status, action, to)
        _set_status(row, target, actor, states.EVENT[action], text=text, data=data,
                    implementation=implementation)
    return _refresh(ticket, row)


def set_status(ticket, to, actor, *, text="", implementation="", guard=None):
    """Manual status change by the team."""
    return change_status(ticket, A.MOVE, actor, to=to, text=text,
                         implementation=implementation, guard=guard)


def approve(ticket, actor, *, text=""):
    return change_status(ticket, A.APPROVE, actor, text=text)


def reject(ticket, actor, *, text, chained=None):
    """Reject a ticket, optionally with a new chained capture."""
    data = {"chained": chained.key} if chained else {}
    return change_status(ticket, A.REJECT, actor, text=text, data=data)


def comment(ticket, actor, *, text):
    text = clean_text(text, required=True, missing=_("Write a comment."))
    # Locked, so a guarded status change sees every earlier message.
    with transaction.atomic(using=conf.database()):
        _locked(ticket)
        return add_event(ticket, states.EventKind.COMMENT, actor, text=text)


def chain(parent, child, actor):
    """Record on the parent that a new ticket was chained to it."""
    with transaction.atomic(using=conf.database()):
        _locked(parent)
        return add_event(parent, states.EventKind.CHAINED, actor, data={"child": child.key})


def set_template(ticket, actor, *, template, tags):
    built = urltemplate.build(template, tags)
    with transaction.atomic(using=conf.database()):
        row = _locked(ticket)
        row.url_template, row.url_tags = built.template, built.tags
        row.save(using=conf.database(), update_fields=["url_template", "url_tags", "updated_at"])
        add_event(row, states.EventKind.TEMPLATE, actor,
                  data={"template": built.template, "tags": built.tags})
    return _refresh(ticket, row)


def set_priority(ticket, actor, *, priority):
    """Change the priority; the same priority adds nothing to the history."""
    try:
        priority = states.Priority(int(priority))
    except (TypeError, ValueError) as exc:
        raise ValidationError(_("Unknown priority.")) from exc
    with transaction.atomic(using=conf.database()):
        row = _locked(ticket)
        if states.is_closed(row.status):
            raise ValidationError(_("A closed ticket keeps its priority."))
        previous = row.priority
        if previous != priority:
            row.priority = priority
            row.save(using=conf.database(), update_fields=["priority", "updated_at"])
            add_event(row, states.EventKind.PRIORITY, actor,
                      data={"from": int(previous), "to": int(priority)})
    return _refresh(ticket, row)


def start_collections(ticket, chosen):
    """A new ticket's collections; its `created` event names them."""
    grouping.check_exclusive(chosen)
    grouping.check_open(chosen)
    TicketCollection.objects.using(conf.database()).bulk_create(
        [TicketCollection(ticket=ticket, collection=collection) for collection in chosen])


def _collections_after(current, add, remove):
    """Current collections, minus `remove`, plus `add`; exclusive types move."""
    grouping.check_exclusive(add)
    gone = {c.pk for c in remove}
    target = {pk: c for pk, c in current.items() if pk not in gone}
    for collection in add:
        if collection.type.exclusive:
            target = {pk: c for pk, c in target.items() if c.type_id != collection.type_id}
        target[collection.pk] = collection
    return target


def set_collections(ticket, actor, *, add=(), remove=(), exactly=None):
    """Put a ticket in collections and take it out, in one history event.

    With `exactly`, the ticket ends in those and no others. Adding a
    collection of an exclusive type takes the ticket out of that type's
    other one. Archived collections take no new tickets; whatever the
    status, a ticket may change collections.
    """
    alias = conf.database()
    with transaction.atomic(using=alias):
        row = _locked(ticket)
        current = {m.collection_id: m.collection for m in
                   row.memberships.using(alias).select_related("collection__type")}
        if exactly is not None:
            grouping.check_exclusive(exactly)
            target = {c.pk: c for c in exactly}
        else:
            target = _collections_after(current, add, remove)
        added = [c for pk, c in target.items() if pk not in current]
        removed = [c for pk, c in current.items() if pk not in target]
        grouping.check_open(added)
        if added or removed:
            row.memberships.using(alias).filter(collection__in=[c.pk for c in removed]).delete()
            TicketCollection.objects.using(alias).bulk_create(
                [TicketCollection(ticket=row, collection=c) for c in added])
            row.save(using=alias, update_fields=["updated_at"])
            add_event(row, states.EventKind.COLLECTIONS, actor,
                      data={"added": [c.as_event() for c in added],
                            "removed": [c.as_event() for c in removed]})
    return _refresh(ticket, row)


def link_commit(ticket, actor, *, commit, branch="", message=""):
    """Link a ticket when its implementation commit reaches the review branch."""
    commit = str(commit or "").strip()[:40]
    if not commit:
        raise ValidationError(_("The commit is missing."))
    with transaction.atomic(using=conf.database()):
        row = _locked(ticket)
        if row.implemented_commit == commit:
            return _refresh(ticket, row)
        row.implemented_commit = commit
        row.implemented_branch = str(branch or "")[:200]
        row.implemented_at = timezone.now()
        row.save(using=conf.database(), update_fields=[
            "implemented_commit", "implemented_branch", "implemented_at", "updated_at"])
        data = {"commit": commit, "branch": row.implemented_branch,
                "message": str(message or "")[:500]}
        target = states.after_commit(row.status)
        if target != row.status:
            _set_status(row, target, actor, states.EventKind.COMMIT, data=data)
        else:
            add_event(row, states.EventKind.COMMIT, actor, data=data)
    return _refresh(ticket, row)


def reopen_threshold(ticket):
    """Determine whether a commit is new enough to move a ticket into review."""
    last = ticket.history.using(conf.database()).filter(
        to_status=S.REQUESTED).aggregate(last=Max("created_at"))["last"]
    return max(filter(None, [ticket.created_at, last]))
