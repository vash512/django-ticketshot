"""Collection types and collections of the configured project.

Here live the types and collections themselves; which tickets a collection
holds changes only through `workflow.set_collections`.
"""
import datetime
import re

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils.text import slugify
from django.utils.translation import gettext as _

from . import conf
from .models import Collection, CollectionType

SLUG = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,38}[a-z0-9])?")
# More than any real grouping needs; it bounds what a submission may name.
MAX_PER_TICKET = 20
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def types():
    return CollectionType.objects.using(conf.database()).filter(project=conf.current().project)


def collections():
    return (Collection.objects.using(conf.database()).filter(project=conf.current().project)
            .select_related("type"))


# ------------------------------------------------------------ values

def slug_of(value, name=""):
    """The key given, or one made from the name, as lowercase ASCII (like Django slugs)."""
    raw = str(value or "").strip().lower()
    if not raw:
        raw = slugify(name)[:40].strip("-")
    if not SLUG.fullmatch(raw):
        raise ValidationError(_("A key uses lowercase letters, digits, hyphens, and underscores (up to 40)."))
    return raw


def _name(value, limit):
    name = " ".join(_CONTROL.sub(" ", str(value or "")).split())
    if not name:
        raise ValidationError(_("Write a name."))
    if len(name) > limit:
        raise ValidationError(_("The name is too long."))
    return name


def _date(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise ValidationError(_("Write dates as YYYY-MM-DD.")) from exc


def _dates(starts_on, ends_on):
    starts_on, ends_on = _date(starts_on), _date(ends_on)
    if starts_on and ends_on and ends_on < starts_on:
        raise ValidationError(_("A collection cannot end before it starts."))
    return starts_on, ends_on


def _taken(slug):
    return ValidationError(_("The key “%(slug)s” is already in use.") % {"slug": slug})


def _create(model, existing, slug, **fields):
    if existing.filter(slug=slug).exists():
        raise _taken(slug)
    try:
        with transaction.atomic(using=conf.database()):
            return model.objects.using(conf.database()).create(
                project=conf.current().project, slug=slug, **fields)
    except IntegrityError as exc:
        # Someone else took it between the check and the insert.
        raise _taken(slug) from exc


# ------------------------------------------------------------ finding

def find_type(slug):
    return types().filter(slug=str(slug or "").strip().lower()).first()


def find(slug):
    return collections().filter(slug=str(slug or "").strip().lower()).first()


def resolve(slugs):
    """The collections these keys name, once each; any unknown key fails."""
    found = {}
    for raw in slugs:
        collection = find(raw) if isinstance(raw, str) and len(raw) <= 40 else None
        if collection is None:
            raise ValidationError(_("There is no collection “%(slug)s”.") % {"slug": str(raw)[:40]})
        found.setdefault(collection.pk, collection)
    if len(found) > MAX_PER_TICKET:
        raise ValidationError(_("A ticket can be in up to %(limit)s collections.") %
                              {"limit": MAX_PER_TICKET})
    return list(found.values())


def check_exclusive(chosen):
    """At most one collection of each exclusive type."""
    seen = set()
    for collection in chosen:
        kind = collection.type
        if kind.exclusive and kind.pk in seen:
            raise ValidationError(_("A ticket can be in only one “%(type)s” collection.") %
                                  {"type": kind.name})
        seen.add(kind.pk)


def check_open(chosen):
    """Archived collections take no new tickets."""
    for collection in chosen:
        if collection.archived:
            raise ValidationError(_("“%(name)s” is archived and takes no new tickets.") %
                                  {"name": collection.name})


def order_key(collection):
    """Dated collections first, by date; then by name."""
    starts = collection.starts_on
    return (starts is None, starts or datetime.date.min, collection.name.lower(), collection.pk)


def menu(*, archived=False):
    """Types with their collections, for the bar and the panel's forms."""
    rows = collections() if archived else collections().filter(archived=False)
    by_type, kinds = {}, {}
    # One query: each type comes with its collections.
    for collection in sorted(rows, key=order_key):
        kinds[collection.type_id] = collection.type
        by_type.setdefault(collection.type_id, []).append(collection)
    ordered = sorted(kinds.values(), key=lambda kind: (kind.position, kind.name, kind.pk))
    return [{"type": kind, "collections": by_type[kind.pk]} for kind in ordered]


def menu_json():
    """The menu as the bar reads it: only collections that take tickets."""
    return [{
        "slug": entry["type"].slug, "name": entry["type"].name, "exclusive": entry["type"].exclusive,
        "collections": [{"slug": c.slug, "name": c.name,
                         "starts": c.starts_on.isoformat() if c.starts_on else "",
                         "ends": c.ends_on.isoformat() if c.ends_on else ""}
                        for c in entry["collections"]],
    } for entry in menu()]


# ------------------------------------------------------------ writing

def create_type(*, name, slug="", exclusive=False):
    name = _name(name, 80)
    slug = slug_of(slug, name)
    last = types().aggregate(last=Max("position"))["last"]
    return _create(CollectionType, types(), slug, name=name, exclusive=bool(exclusive),
                   position=0 if last is None else last + 1)


def rename_type(kind, *, name):
    """Only the name: making a type exclusive could break tickets already in two."""
    kind.name = _name(name, 80)
    kind.save(using=conf.database(), update_fields=["name"])
    return kind


def create(*, type_slug, name, slug="", starts_on=None, ends_on=None):
    kind = find_type(type_slug)
    if kind is None:
        raise ValidationError(_("There is no collection type “%(slug)s”.") % {"slug": str(type_slug)[:40]})
    name = _name(name, 120)
    slug = slug_of(slug, name)
    starts_on, ends_on = _dates(starts_on, ends_on)
    return _create(Collection, collections(), slug, type=kind, name=name,
                   starts_on=starts_on, ends_on=ends_on)


def update(collection, *, name, starts_on=None, ends_on=None):
    """Rename it and change its dates; its key stays."""
    collection.name = _name(name, 120)
    collection.starts_on, collection.ends_on = _dates(starts_on, ends_on)
    collection.save(using=conf.database(), update_fields=["name", "starts_on", "ends_on"])
    return collection


def set_archived(collection, archived):
    collection.archived = bool(archived)
    collection.save(using=conf.database(), update_fields=["archived"])
    return collection
