"""List and manage collections, and change which collections tickets are in."""
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import Count, Q
from django.utils.translation import gettext as _, gettext_lazy as _lazy

from ... import conf, grouping, states, workflow
from ..arguments import actor, add_writer, dumps, tickets_by_key
from ..base import TicketShotCommand
from ..destination import describe, line, require_yes


def _collection_json(collection):
    return {"key": collection.slug, "name": collection.name, "type": collection.type.slug,
            "starts": collection.starts_on.isoformat() if collection.starts_on else "",
            "ends": collection.ends_on.isoformat() if collection.ends_on else "",
            "archived": collection.archived, "open": collection.open_count, "total": collection.total_count}


def _given(value, current):
    """An option left out keeps the current value; an empty one clears it."""
    return current if value is None else value


def _found(slug):
    collection = grouping.find(slug)
    if collection is None:
        raise CommandError(_("There is no collection “%(slug)s”.") % {"slug": slug})
    return collection


class Command(TicketShotCommand):
    help = _lazy("List collections (sprints, areas…), create and archive them, and put tickets in them.")

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True, metavar="ACTION")
        listing = actions.add_parser("list", help=_("Collection types and their collections."))
        listing.add_argument("--all", action="store_true", help=_("Include archived collections."))
        listing.add_argument("--json", action="store_true", help=_("JSON output."))

        kind = actions.add_parser("add-type", help=_("Create a collection type, such as Sprint or Area."))
        kind.add_argument("name")
        kind.add_argument("--key", default="", help=_("Its key; made from the name when omitted."))
        kind.add_argument("--exclusive", action="store_true",
                          help=_("One collection of this type per ticket (like sprints). Cannot change later."))

        add = actions.add_parser("add", help=_("Create a collection of a type."))
        add.add_argument("type", metavar="TYPE", help=_("Key of the collection type."))
        add.add_argument("name")
        add.add_argument("--key", default="", help=_("Its key; made from the name when omitted."))
        add.add_argument("--starts", default="", metavar="YYYY-MM-DD", help=_("Start date (informative)."))
        add.add_argument("--ends", default="", metavar="YYYY-MM-DD", help=_("End date (informative)."))

        edit = actions.add_parser("edit", help=_("Rename a collection or change its dates; its key stays."))
        edit.add_argument("key", metavar="KEY")
        edit.add_argument("--name", default=None)
        edit.add_argument("--starts", default=None, metavar="YYYY-MM-DD", help=_("Empty to remove it."))
        edit.add_argument("--ends", default=None, metavar="YYYY-MM-DD", help=_("Empty to remove it."))

        for name, help_text in (("archive", _("Archive a collection: it takes no new tickets.")),
                                ("restore", _("Restore an archived collection."))):
            actions.add_parser(name, help=help_text).add_argument("key", metavar="KEY")

        assign = actions.add_parser("assign", help=_("Put tickets in collections or take them out."))
        assign.add_argument("keys", nargs="+", metavar="TICKET", help=_("Tickets, for example TS-12."))
        assign.add_argument("--add", action="append", default=[], metavar="KEY",
                            help=_("Collection to put them in. Repeatable."))
        assign.add_argument("--remove", action="append", default=[], metavar="KEY",
                            help=_("Collection to take them out of. Repeatable."))
        assign.add_argument("--dry-run", action="store_true", help=_("Validate without writing."))

        for writer in (kind, add, edit, actions.choices["archive"], actions.choices["restore"], assign):
            add_writer(writer)
            writer.add_argument("--json", action="store_true", help=_("JSON output."))

    def handle(self, *args, **options):
        action = options["action"]
        if action == "list":
            return self._list(options)
        if action == "assign":
            return self._assign(options)
        require_yes(self, options["yes"], stream=self.stderr if options["json"] else None)
        try:
            message = getattr(self, "_" + action.replace("-", "_"))(options)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        if options["json"]:
            self.stdout.write(dumps({"destination": describe(), "written": True, "message": message}))
        else:
            self.stdout.write(self.style.SUCCESS(message))

    # ---------------------------------------------------------- reading

    def _list(self, options):
        rows = grouping.collections()
        if not options["all"]:
            rows = rows.filter(archived=False)
        rows = rows.annotate(open_count=Count("memberships", filter=Q(memberships__ticket__status__in=states.OPEN)),
                             total_count=Count("memberships"))
        found = sorted(rows, key=grouping.order_key)
        kinds = list(grouping.types())
        if options["json"]:
            self.stdout.write(dumps({"types": [
                {"key": kind.slug, "name": kind.name, "exclusive": kind.exclusive,
                 "collections": [_collection_json(c) for c in found if c.type_id == kind.pk]}
                for kind in kinds]}))
            return
        self.stdout.write(line())
        if not kinds:
            self.stdout.write(_("No collections yet: create a type with “add-type”."))
        for kind in kinds:
            exclusive = _(" (one per ticket)") if kind.exclusive else ""
            self.stdout.write(f"{kind.name} [{kind.slug}]{exclusive}")
            for c in (c for c in found if c.type_id == kind.pk):
                dates = f" {c.starts_on or '…'} – {c.ends_on or '…'}" if c.starts_on or c.ends_on else ""
                archived = _(" (archived)") if c.archived else ""
                self.stdout.write("  " + _("%(name)s [%(key)s]%(dates)s: %(open)s open of %(total)s%(archived)s") % {
                    "name": c.name, "key": c.slug, "dates": dates, "open": c.open_count,
                    "total": c.total_count, "archived": archived})

    # ---------------------------------------------------------- writing

    def _add_type(self, options):
        kind = grouping.create_type(name=options["name"], slug=options["key"], exclusive=options["exclusive"])
        return _("Collection type “%(name)s” created with key %(key)s.") % {"name": kind.name, "key": kind.slug}

    def _add(self, options):
        collection = grouping.create(type_slug=options["type"], name=options["name"], slug=options["key"],
                                     starts_on=options["starts"], ends_on=options["ends"])
        return _("Collection “%(name)s” created with key %(key)s.") % {
            "name": collection.name, "key": collection.slug}

    def _edit(self, options):
        collection = _found(options["key"])
        grouping.update(collection, name=_given(options["name"], collection.name),
                        starts_on=_given(options["starts"], collection.starts_on),
                        ends_on=_given(options["ends"], collection.ends_on))
        return _("Collection “%(name)s” saved.") % {"name": collection.name}

    def _archive(self, options):
        collection = grouping.set_archived(_found(options["key"]), True)
        return _("Collection “%(name)s” archived.") % {"name": collection.name}

    def _restore(self, options):
        collection = grouping.set_archived(_found(options["key"]), False)
        return _("Collection “%(name)s” restored.") % {"name": collection.name}

    def _assign(self, options):
        if not options["add"] and not options["remove"]:
            raise CommandError(_("Say which collections with --add or --remove."))
        found = tickets_by_key(options["keys"])
        try:
            add, remove = grouping.resolve(options["add"]), grouping.resolve(options["remove"])
            grouping.check_exclusive(add)
            grouping.check_open(add)
        except ValidationError as exc:
            raise CommandError(" ".join(exc.messages)) from exc
        if not options["dry_run"]:
            require_yes(self, options["yes"], stream=self.stderr if options["json"] else None)
            try:
                with transaction.atomic(using=conf.database()):
                    for ticket in found:
                        workflow.set_collections(ticket, actor(options), add=add, remove=remove)
            except ValidationError as exc:
                raise CommandError(_("Nothing was changed: %(error)s") % {"error": " ".join(exc.messages)}) from exc
        # After writing, where each ticket ended; before, what would change.
        result = [{"key": t.key, "add": [c.slug for c in add], "remove": [c.slug for c in remove],
                   "collections": [c.slug for c in t.collections.all()]} for t in found]
        if options["json"]:
            self.stdout.write(dumps({"destination": describe(), "tickets": result,
                                     "written": not options["dry_run"]}))
            return
        for row in result:
            self.stdout.write(f"{row['key']}: {', '.join(row['collections']) or '—'}")
        if options["dry_run"]:
            self.stdout.write(_("Dry run: nothing was written."))
