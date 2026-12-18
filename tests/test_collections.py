"""Collections: types and collections per project, one writer, the bar, the panel, and commands."""
import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.test.utils import CaptureQueriesContext

from ticketshot import conf, grouping, pendingsync, permissions, states, submission, users, workflow
from ticketshot.models import Collection, Ticket, TicketCollection

from .helpers import REVIEWER, TEAM, TESTER, make_user, ts
from .test_report import EnglishTestCase

ACTOR = users.Actor.named("equipo")


def run(name, *args):
    out = StringIO()
    call_command(name, *args, stdout=out, stderr=StringIO())
    return out.getvalue()


def keys(ticket):
    return sorted(TicketCollection.objects.filter(ticket=ticket).values_list("collection__slug", flat=True))


class Collections(EnglishTestCase):
    """A sprint type (one per ticket) and an area type (several)."""

    def setUp(self):
        super().setUp()
        sprint = grouping.create_type(name="Sprint", exclusive=True)
        grouping.create_type(name="Área")
        self.s12 = grouping.create(type_slug=sprint.slug, name="Sprint 12", starts_on="2026-12-01")
        self.s13 = grouping.create(type_slug="sprint", name="Sprint 13", starts_on="2026-12-15",
                                   ends_on="2026-12-29")
        self.pagos = grouping.create(type_slug="area", name="Pagos")
        self.caja = grouping.create(type_slug="area", name="Caja")


class GroupingTests(Collections):
    def test_keys_come_from_names_and_must_be_unique(self):
        self.assertEqual([self.s12.slug, self.pagos.slug], ["sprint-12", "pagos"])
        # The owner's workaround for repeated names: the parent in the key.
        self.assertEqual(grouping.create(type_slug="area", name="sprintdic2_bloque1").slug, "sprintdic2_bloque1")
        with self.assertRaisesMessage(ValidationError, "The key “sprint-12” is already in use."):
            grouping.create(type_slug="sprint", name="Sprint 12")
        # The same name with another key is fine: only keys must differ.
        self.assertEqual(grouping.create(type_slug="sprint", name="Sprint 12", slug="s12-b").name, "Sprint 12")
        with self.assertRaisesMessage(ValidationError, "A key uses lowercase letters"):
            grouping.create(type_slug="area", name="x", slug="Con espacios")
        with self.assertRaisesMessage(ValidationError, "A key uses lowercase letters"):
            grouping.create(type_slug="area", name="🙂")
        with self.assertRaisesMessage(ValidationError, "There is no collection type “nada”."):
            grouping.create(type_slug="nada", name="x")

    def test_names_and_dates_are_checked(self):
        with self.assertRaisesMessage(ValidationError, "Write a name."):
            grouping.create(type_slug="area", name="  \n ")
        with self.assertRaisesMessage(ValidationError, "A collection cannot end before it starts."):
            grouping.create(type_slug="sprint", name="Mal", starts_on="2026-12-10", ends_on="2026-12-01")
        with self.assertRaisesMessage(ValidationError, "Write dates as YYYY-MM-DD."):
            grouping.create(type_slug="sprint", name="Mal", starts_on="10/12/2026")
        self.assertEqual(grouping.create(type_slug="area", name=" Dos\n  líneas ").name, "Dos líneas")

    def test_another_project_is_invisible(self):
        with ts(PROJECT="otro"):
            self.assertEqual(list(grouping.collections()), [])
            self.assertIsNone(grouping.find("sprint-12"))
            # Keys are per project.
            grouping.create_type(name="Sprint")
            self.assertEqual(grouping.create(type_slug="sprint", name="Sprint 12").slug, "sprint-12")

    def test_the_menu_orders_by_type_then_date_then_name_and_hides_archived(self):
        grouping.set_archived(self.s12, True)
        menu = grouping.menu_json()
        self.assertEqual([t["slug"] for t in menu], ["sprint", "area"])
        self.assertEqual([c["slug"] for c in menu[0]["collections"]], ["sprint-13"])
        self.assertEqual(menu[0]["collections"][0], {"slug": "sprint-13", "name": "Sprint 13",
                                                     "starts": "2026-12-15", "ends": "2026-12-29"})
        self.assertEqual([c["slug"] for c in menu[1]["collections"]], ["caja", "pagos"])
        self.assertTrue(menu[0]["exclusive"])
        self.assertFalse(menu[1]["exclusive"])
        with_archived = grouping.menu(archived=True)
        self.assertEqual([c.slug for c in with_archived[0]["collections"]], ["sprint-12", "sprint-13"])


class WriterTests(Collections):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())
        self.ticket = self.raise_ticket()

    def events(self):
        return list(self.ticket.history.filter(kind=states.EventKind.COLLECTIONS).order_by("pk")
                    .values_list("data", flat=True))

    def test_several_collections_and_one_event_per_change(self):
        workflow.set_collections(self.ticket, ACTOR, add=[self.s12, self.pagos, self.caja])
        self.assertEqual(keys(self.ticket), ["caja", "pagos", "sprint-12"])
        self.assertEqual(len(self.events()), 1)
        added = {entry["slug"]: entry for entry in self.events()[0]["added"]}
        self.assertEqual(added["sprint-12"], {"slug": "sprint-12", "name": "Sprint 12", "type": "Sprint"})

    def test_an_exclusive_type_moves_the_ticket(self):
        workflow.set_collections(self.ticket, ACTOR, add=[self.s12, self.pagos])
        workflow.set_collections(self.ticket, ACTOR, add=[self.s13])
        self.assertEqual(keys(self.ticket), ["pagos", "sprint-13"])
        last = self.events()[-1]
        self.assertEqual([e["slug"] for e in last["added"]], ["sprint-13"])
        self.assertEqual([e["slug"] for e in last["removed"]], ["sprint-12"])
        with self.assertRaisesMessage(ValidationError, "A ticket can be in only one “Sprint” collection."):
            workflow.set_collections(self.ticket, ACTOR, add=[self.s12, self.s13])
        with self.assertRaisesMessage(ValidationError, "only one “Sprint”"):
            workflow.set_collections(self.ticket, ACTOR, exactly=[self.s12, self.s13])
        self.assertEqual(keys(self.ticket), ["pagos", "sprint-13"])

    def test_exactly_and_remove(self):
        workflow.set_collections(self.ticket, ACTOR, add=[self.s12, self.pagos])
        workflow.set_collections(self.ticket, ACTOR, remove=[self.pagos])
        self.assertEqual(keys(self.ticket), ["sprint-12"])
        workflow.set_collections(self.ticket, ACTOR, exactly=[self.caja])
        self.assertEqual(keys(self.ticket), ["caja"])
        # The same collections add nothing to the history.
        before = len(self.events())
        workflow.set_collections(self.ticket, ACTOR, exactly=[self.caja])
        workflow.set_collections(self.ticket, ACTOR, remove=[self.pagos])
        self.assertEqual(len(self.events()), before)

    def test_archived_take_no_new_tickets_but_keep_theirs(self):
        workflow.set_collections(self.ticket, ACTOR, add=[self.s12])
        grouping.set_archived(self.s12, True)
        self.s12.refresh_from_db()
        with self.assertRaisesMessage(ValidationError, "“Sprint 12” is archived and takes no new tickets."):
            workflow.set_collections(self.raise_ticket(), ACTOR, add=[self.s12])
        # Keeping it while changing another is fine.
        workflow.set_collections(self.ticket, ACTOR, exactly=[self.s12, self.pagos])
        self.assertEqual(keys(self.ticket), ["pagos", "sprint-12"])

    def test_history_keeps_the_name_it_had(self):
        workflow.set_collections(self.ticket, ACTOR, add=[self.s12])
        grouping.update(self.s12, name="Sprint doce")
        self.assertEqual(self.events()[0]["added"][0]["name"], "Sprint 12")

    def test_a_closed_ticket_still_changes_collections(self):
        workflow.set_status(self.ticket, "discarded", ACTOR)
        workflow.set_collections(self.ticket, ACTOR, add=[self.s12])
        self.assertEqual(keys(self.ticket), ["sprint-12"])

    def test_collections_are_never_deleted_while_they_hold_tickets(self):
        from django.db.models import ProtectedError
        workflow.set_collections(self.ticket, ACTOR, add=[self.s12])
        with self.assertRaises(ProtectedError):
            Collection.objects.get(pk=self.s12.pk).delete()


class BarTests(Collections):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())

    def test_the_ticket_starts_in_the_chosen_collections(self):
        ticket = self.raise_ticket(collections=["sprint-13", "pagos"])
        self.assertEqual(keys(ticket), ["pagos", "sprint-13"])
        created = ticket.history.get(kind=states.EventKind.CREATED)
        self.assertEqual([c["slug"] for c in created.data["collections"]], ["sprint-13", "pagos"])

    def test_wrong_choices_are_refused(self):
        cases = {
            "There is no collection “nada”.": ["nada"],
            "A ticket can be in only one “Sprint” collection.": ["sprint-12", "sprint-13"],
            "Collections must be a list of keys.": "pagos",
        }
        for message, chosen in cases.items():
            with self.subTest(chosen=chosen):
                payload, files = self.note_payload(collections=chosen)
                response = self.post(payload, files)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], message)
        grouping.set_archived(self.s12, True)
        payload, files = self.note_payload(collections=["sprint-12"])
        self.assertIn("is archived", self.post(payload, files).json()["error"])
        self.assertFalse(Ticket.objects.exists())

    def test_a_retry_with_other_collections_is_different_content(self):
        client_id = "0f8a3c2e-4b1d-4e6a-9c7f-2d5b8e1a6c31"
        payload, files = self.note_payload(clientId=client_id, collections=["pagos"])
        self.assertEqual(self.post(payload, files).status_code, 201)
        payload, files = self.note_payload(clientId=client_id, collections=["pagos"])
        self.assertEqual(self.post(payload, files).status_code, 200)
        payload, files = self.note_payload(clientId=client_id, collections=["caja"])
        self.assertEqual(self.post(payload, files).status_code, 409)

    def test_no_collections_keep_the_fingerprint_of_older_drafts(self):
        fields = {"note": "x", "kind": "note"}
        self.assertEqual(submission.submission_hash(fields, (), "", False, chosen=()),
                         submission.submission_hash(fields, (), "", False))
        self.assertNotEqual(submission.submission_hash(fields, (), "", False, chosen=[self.pagos]),
                            submission.submission_hash(fields, (), "", False))

    def test_the_menu_is_for_who_can_choose(self):
        response = self.client.get("/__ticketshot/tickets/collections/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([t["slug"] for t in response.json()["types"]], ["sprint", "area"])

        class NoCollecting(permissions.ModelPermissions):
            def _can_collect(self, user):
                return False

        with ts(PERMISSIONS=NoCollecting):
            self.assertEqual(self.client.get("/__ticketshot/tickets/collections/").status_code, 403)
            payload, files = self.note_payload(collections=["pagos"])
            response = self.post(payload, files)
            self.assertEqual(response.json()["error"], "Your account cannot choose collections.")
            # Without collections the bar still creates tickets.
            payload, files = self.note_payload()
            self.assertEqual(self.post(payload, files).status_code, 201)

    def test_project_pages_pay_nothing_for_collections(self):
        with CaptureQueriesContext(connections[conf.database()]) as captured:
            html = self.client.get("/page/").content.decode()
        self.assertIn('"collections": "/__ticketshot/tickets/collections/"', html)
        self.assertFalse([q for q in captured if "collection" in q["sql"]])


class PermissionTests(Collections):
    def test_defaults(self):
        tester, reviewer, team = make_user("t", perms=TESTER), make_user("r", perms=REVIEWER), make_user("e", perms=TEAM)
        nobody = make_user("n", perms=())
        self.assertEqual([permissions.can_collect(u) for u in (tester, reviewer, team, nobody)],
                         [True, True, True, False])
        self.assertEqual([permissions.can_manage_collections(u) for u in (tester, reviewer, team, nobody)],
                         [False, False, True, False])


class ActionTests(Collections):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())
        self.ticket = self.raise_ticket()

    def act(self, user, *chosen):
        self.client.force_login(user)
        return self.client.post(f"/__ticketshot/tickets/{self.ticket.key}/action/",
                                {"action": "collect", "collections": list(chosen)},
                                HTTP_ACCEPT="application/json")

    def test_the_panel_form_leaves_exactly_what_it_sends(self):
        reviewer = make_user("revisora", perms=REVIEWER)
        response = self.act(reviewer, "sprint-12", "pagos", "")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["message"], "Collections of TS-1 saved.")
        self.assertEqual(keys(self.ticket), ["pagos", "sprint-12"])
        self.assertEqual(self.act(reviewer).status_code, 200)
        self.assertEqual(keys(self.ticket), [])
        self.assertEqual(self.act(reviewer, "nada").json()["error"], "There is no collection “nada”.")

    def test_the_permissions_class_decides(self):
        class OnlyTheTeam(permissions.ModelPermissions):
            def _can_collect(self, user):
                return self._can_work(user)

        with ts(PERMISSIONS=OnlyTheTeam):
            self.assertEqual(self.act(make_user("revisora", perms=REVIEWER), "pagos").status_code, 403)
            self.assertEqual(self.act(make_user("equipo", perms=TEAM), "pagos").status_code, 200)
        self.assertEqual(keys(self.ticket), ["pagos"])


class PanelTests(Collections):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())
        self.in_s12 = self.raise_ticket(collections=["sprint-12"])
        self.in_pagos = self.raise_ticket(collections=["pagos"])
        self.loose = self.raise_ticket()
        self.reviewer = make_user("revisora", perms=REVIEWER)
        self.team = make_user("equipo", perms=TEAM)
        self.client.force_login(self.reviewer)

    def test_board_and_list_filter_by_collection_and_show_chips(self):
        board = self.client.get("/__ticketshot/panel/", {"collection": "sprint-12"}).content.decode()
        self.assertIn('data-key="TS-1"', board)
        self.assertNotIn('data-key="TS-2"', board)
        self.assertIn('data-collection-filter="sprint-12"', board)
        self.assertIn('<span class="tsp-tag tsp-collection">Sprint 12</span>', board)
        listing = self.client.get("/__ticketshot/panel/", {"view": "list", "collection": "pagos"}).content.decode()
        self.assertIn(">TS-2<", listing)
        self.assertNotIn(">TS-1<", listing)
        self.assertNotIn(">TS-3<", listing)
        self.assertIn("collection=pagos", listing)
        # An unknown key filters nothing.
        everything = self.client.get("/__ticketshot/panel/", {"collection": "nada"}).content.decode()
        for key in ("TS-1", "TS-2", "TS-3"):
            self.assertIn(f'data-key="{key}"', everything)

    def test_detail_shows_them_and_offers_the_form(self):
        html = self.client.get("/__ticketshot/panel/TS-1/").content.decode()
        self.assertIn('title="Sprint">Sprint 12</a>', html)
        self.assertIn('<input type="hidden" name="action" value="collect">', html)
        self.assertIn('<option value="sprint-12" selected>Sprint 12</option>', html)
        self.assertIn('<input type="checkbox" name="collections" value="pagos">', html)
        workflow.set_collections(self.in_s12, ACTOR, add=[self.s13])
        html = self.client.get("/__ticketshot/panel/TS-1/").content.decode()
        self.assertIn("In: Sprint 13", html)
        self.assertIn("Out of: Sprint 12", html)

    def test_the_collections_page_is_managed_by_the_team(self):
        page = self.client.get("/__ticketshot/panel/collections/").content.decode()
        self.assertIn("Sprint 12", page)
        self.assertIn("1 open of 1", page)
        self.assertNotIn('value="new_type"', page)
        self.assertEqual(self.client.post("/__ticketshot/panel/collections/",
                                          {"action": "new", "type": "area", "name": "Envíos"}).status_code, 403)
        self.client.force_login(self.team)
        page = self.client.get("/__ticketshot/panel/collections/").content.decode()
        self.assertIn('value="new_type"', page)
        response = self.client.post("/__ticketshot/panel/collections/",
                                    {"action": "new", "type": "area", "name": "Envíos"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("ok=", response["Location"])
        self.assertTrue(Collection.objects.filter(slug="envios", type__slug="area").exists())
        response = self.client.post("/__ticketshot/panel/collections/",
                                    {"action": "new", "type": "area", "name": "Envíos"})
        self.assertIn("error=", response["Location"])
        self.client.post("/__ticketshot/panel/collections/", {"action": "archive", "collection": "envios"})
        self.assertTrue(Collection.objects.get(slug="envios").archived)
        self.client.post("/__ticketshot/panel/collections/",
                         {"action": "edit", "collection": "pagos", "name": "Cobros", "starts_on": "",
                          "ends_on": "2027-01-10"})
        self.assertEqual(str(Collection.objects.get(slug="pagos").ends_on), "2027-01-10")
        self.client.post("/__ticketshot/panel/collections/",
                         {"action": "new_type", "name": "Cliente", "exclusive": "1"})
        self.assertTrue(grouping.find_type("cliente").exclusive)

    def test_new_ticket_from_the_panel_starts_in_collections(self):
        form = self.client.get("/__ticketshot/panel/new/").content.decode()
        self.assertIn("Collections (optional)", form)
        response = self.client.post("/__ticketshot/panel/new/", {
            "note": "Desde el panel", "device": "desktop", "priority": "2",
            "client_id": "7a1c3e5b-2d4f-4a6b-8c9d-0e1f2a3b4c5d", "collections": ["sprint-13", "", "caja"]})
        self.assertEqual(response.status_code, 303, response.content)
        self.assertEqual(keys(Ticket.objects.get(number=4)), ["caja", "sprint-13"])


class CommandTests(Collections):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())
        self.first = self.raise_ticket()
        self.second = self.raise_ticket(collections=["pagos"])

    def test_list_as_json(self):
        data = json.loads(run("ticketshot_collection", "list", "--json"))
        sprint = data["types"][0]
        self.assertEqual((sprint["key"], sprint["exclusive"]), ("sprint", True))
        self.assertEqual([c["key"] for c in sprint["collections"]], ["sprint-12", "sprint-13"])
        pagos = [c for c in data["types"][1]["collections"] if c["key"] == "pagos"][0]
        self.assertEqual((pagos["open"], pagos["total"]), (1, 1))
        self.assertIn("Sprint 13 [sprint-13] 2026-12-15 – 2026-12-29: 0 open of 0",
                      run("ticketshot_collection", "list"))

    def test_create_edit_archive_and_restore(self):
        run("ticketshot_collection", "add-type", "Release", "--key", "release", "--exclusive")
        run("ticketshot_collection", "add", "release", "v1.2", "--key", "v1-2", "--starts", "2027-01-01")
        self.assertEqual(grouping.find("v1-2").type.slug, "release")
        run("ticketshot_collection", "edit", "v1-2", "--name", "Versión 1.2", "--starts", "")
        found = grouping.find("v1-2")
        self.assertEqual((found.name, found.starts_on), ("Versión 1.2", None))
        run("ticketshot_collection", "archive", "v1-2")
        self.assertTrue(grouping.find("v1-2").archived)
        run("ticketshot_collection", "restore", "v1-2")
        self.assertFalse(grouping.find("v1-2").archived)
        with self.assertRaisesMessage(CommandError, "already in use"):
            run("ticketshot_collection", "add", "release", "otra", "--key", "v1-2")

    def test_assign_moves_tickets_between_sprints(self):
        out = json.loads(run("ticketshot_collection", "assign", "TS-1", "TS-2", "--add", "sprint-12", "--json"))
        self.assertEqual([t["collections"] for t in out["tickets"]], [["sprint-12"], ["pagos", "sprint-12"]])
        run("ticketshot_collection", "assign", "TS-1", "TS-2", "--add", "sprint-13", "--remove", "pagos",
            "--author", "Ana")
        self.assertEqual(keys(self.first), ["sprint-13"])
        self.assertEqual(keys(self.second), ["sprint-13"])
        self.assertEqual(self.second.history.order_by("pk").last().actor_label, "Ana")
        dry = run("ticketshot_collection", "assign", "TS-1", "--add", "caja", "--dry-run")
        self.assertIn("Dry run", dry)
        self.assertEqual(keys(self.first), ["sprint-13"])
        with self.assertRaisesMessage(CommandError, "There is no collection “nada”."):
            run("ticketshot_collection", "assign", "TS-1", "--add", "nada")
        with self.assertRaisesMessage(CommandError, "--add or --remove"):
            run("ticketshot_collection", "assign", "TS-1")

    def test_status_filters_and_reports_collections(self):
        data = json.loads(run("ticketshot_status", "--json", "--collection", "pagos"))
        self.assertEqual([t["key"] for t in data], ["TS-2"])
        self.assertEqual(data[0]["collections"], [{"key": "pagos", "name": "Pagos", "type": "area"}])
        markdown = run("ticketshot_status", "--markdown")
        self.assertIn("## TS-2 · ", markdown)
        self.assertIn("· Pagos", markdown)
        self.assertIn("- Collections: Pagos (`pagos`)", markdown)
        self.assertIn("TS-2 · ", run("ticketshot_status", "--collection", "pagos"))
        with self.assertRaisesMessage(CommandError, "There is no collection “nada”."):
            run("ticketshot_status", "--collection", "nada")

    def test_the_pending_file_names_them(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        result = pendingsync.pull(folder / "PENDING.md", pendingsync.PullOptions(write=False))
        line = next(row for row in result.text.splitlines() if "**TS-2**" in row)
        self.assertTrue(line.endswith(" · Pagos"), line)

    def test_create_starts_in_a_collection(self):
        image = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, image, True)
        from .helpers import png
        (image / "a.png").write_bytes(png())
        out = json.loads(run("ticketshot_create", "--url", "/pos/", "--device", "desktop",
                             "--image", str(image / "a.png"), "--note", "Cambio", "--collection", "sprint-13",
                             "--json"))
        self.assertEqual(keys(Ticket.objects.get(number=int(out["key"].split("-")[1]))), ["sprint-13"])
        with self.assertRaisesMessage(CommandError, "There is no collection “nada”."):
            run("ticketshot_create", "--url", "/pos/", "--device", "desktop",
                "--image", str(image / "a.png"), "--note", "Cambio", "--collection", "nada")
