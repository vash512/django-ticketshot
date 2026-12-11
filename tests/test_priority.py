"""Priority: chosen when raising a ticket, changed by the team, and filtered."""
import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError

from ticketshot import report, states, submission, users, workflow
from ticketshot.models import Ticket, TicketEvent

from .helpers import REVIEWER, TEAM, TESTER, TicketShotTestCase, make_user, png
from .test_report import EnglishTestCase

P = states.Priority


class SubmissionTests(TicketShotTestCase):
    def setUp(self):
        self.client.force_login(make_user())

    def test_the_bar_sends_the_chosen_priority(self):
        self.assertEqual(self.raise_ticket(priority=4).priority, P.URGENT)

    def test_anything_else_is_normal(self):
        for value in (None, "", "9", 0, "alta", [3], True, 4.9, "4.9", "1e309", 1e309, "9" * 5000, "４"):
            with self.subTest(value=value):
                self.assertEqual(submission.priority(value), P.NORMAL)
        self.assertEqual(self.raise_ticket().priority, P.NORMAL)
        self.assertEqual(submission.priority(" 3 "), P.HIGH)

    def test_normal_keeps_the_fingerprint_of_older_drafts(self):
        # A draft sent before priority existed, retried now, must not look
        # like different content.
        fields = {"note": "x", "kind": "note"}
        self.assertEqual(submission.submission_hash({**fields, "priority": P.NORMAL}, (), "", False),
                         submission.submission_hash(fields, (), "", False))
        self.assertNotEqual(submission.submission_hash({**fields, "priority": P.HIGH}, (), "", False),
                            submission.submission_hash(fields, (), "", False))

    def test_a_retry_with_another_priority_is_different_content(self):
        payload, files = self.note_payload(clientId="0f8a3c2e-4b1d-4e6a-9c7f-2d5b8e1a6c30", priority=3)
        self.assertEqual(self.post(payload, files).status_code, 201)
        payload, files = self.note_payload(clientId="0f8a3c2e-4b1d-4e6a-9c7f-2d5b8e1a6c30", priority=4)
        self.assertEqual(self.post(payload, files).status_code, 409)


class ActionTests(EnglishTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())
        self.ticket = self.raise_ticket()

    def act(self, user, priority, ticket=None):
        self.client.force_login(user)
        key = (ticket or self.ticket).key
        return self.client.post(f"/__ticketshot/tickets/{key}/action/",
                                {"action": "priority", "priority": priority},
                                HTTP_ACCEPT="application/json")

    def test_the_team_changes_it_and_the_history_says_so(self):
        response = self.act(make_user("equipo", perms=TEAM), "4")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["ticket"]["priority"], 4)
        self.assertEqual(response.json()["message"], "TS-1 now has “Urgent” priority.")
        event = self.ticket.history.get(kind=states.EventKind.PRIORITY)
        self.assertEqual(event.data, {"from": 2, "to": 4})

    def test_a_reviewer_who_can_only_approve_changes_it(self):
        reviewer = make_user("revisora", perms=("add_ticket", "approve_ticket"))
        self.assertEqual(self.act(reviewer, "3").status_code, 200)
        self.assertEqual(Ticket.objects.get().priority, P.HIGH)

    def test_a_tester_cannot(self):
        self.assertEqual(self.act(make_user("otro", perms=TESTER), "4").status_code, 403)
        self.assertEqual(Ticket.objects.get().priority, P.NORMAL)

    def test_an_unknown_priority_is_refused(self):
        response = self.act(make_user("equipo", perms=TEAM), "9")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "Unknown priority.")

    def test_the_same_priority_adds_nothing(self):
        self.act(make_user("equipo", perms=TEAM), "2")
        self.assertFalse(self.ticket.history.filter(kind=states.EventKind.PRIORITY).exists())

    def test_a_closed_ticket_keeps_its_priority(self):
        actor = users.Actor.named("equipo")
        workflow.set_status(self.ticket, "discarded", actor)
        with self.assertRaisesMessage(ValidationError, "A closed ticket keeps its priority."):
            workflow.set_priority(self.ticket, actor, priority=4)
        self.assertEqual(self.act(make_user("equipo", perms=TEAM), "4").status_code, 400)
        self.assertEqual(Ticket.objects.get().priority, P.NORMAL)


class PanelTests(EnglishTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())
        self.low = self.raise_ticket(priority=1)
        self.urgent = self.raise_ticket(priority=4)
        self.normal = self.raise_ticket()
        self.client.force_login(make_user("revisora", perms=REVIEWER))

    def test_the_list_filters_by_priority(self):
        html = self.client.get("/__ticketshot/panel/", {"view": "list", "priority": "4"}).content.decode()
        self.assertIn(">TS-2<", html)
        self.assertNotIn(">TS-1<", html)
        self.assertNotIn(">TS-3<", html)
        # Tabs and pages keep the filter.
        self.assertIn("priority=4", html)

    def test_an_unknown_priority_filters_nothing(self):
        html = self.client.get("/__ticketshot/panel/", {"view": "list", "priority": "x"}).content.decode()
        for key in ("TS-1", "TS-2", "TS-3"):
            self.assertIn(f">{key}<", html)

    def test_higher_priorities_come_first(self):
        html = self.client.get("/__ticketshot/panel/", {"view": "list"}).content.decode()
        self.assertLess(html.index(">TS-2<"), html.index(">TS-3<"))
        self.assertLess(html.index(">TS-3<"), html.index(">TS-1<"))
        board = self.client.get("/__ticketshot/panel/").content.decode()
        self.assertLess(board.index('data-key="TS-2"'), board.index('data-key="TS-3"'))
        self.assertLess(board.index('data-key="TS-3"'), board.index('data-key="TS-1"'))

    def test_the_board_filters_and_tags_cards(self):
        html = self.client.get("/__ticketshot/panel/", {"priority": "1"}).content.decode()
        self.assertIn('data-key="TS-1"', html)
        self.assertNotIn('data-key="TS-2"', html)
        self.assertIn('data-priority="1"', html)

    def test_only_high_and_urgent_get_a_chip(self):
        html = self.client.get("/__ticketshot/panel/", {"view": "list"}).content.decode()
        self.assertIn('class="tsp-tag p-urgent">Urgent<', html)
        self.assertNotIn(">Low</span>", html)

    def test_the_detail_offers_the_change_only_while_open(self):
        team = make_user("equipo", perms=TEAM + ("view_ticket",))
        self.client.force_login(team)
        self.assertIn("Save priority", self.client.get("/__ticketshot/panel/TS-2/").content.decode())
        workflow.set_status(self.urgent, "discarded", users.Actor.named("equipo"))
        self.assertNotIn("Save priority", self.client.get("/__ticketshot/panel/TS-2/").content.decode())
        # The reviewer only views here: approving alone also allows it.
        self.client.force_login(make_user("solo", perms=("view_ticket",)))
        self.assertNotIn("Save priority", self.client.get("/__ticketshot/panel/TS-3/").content.decode())

    def test_the_history_shows_the_change(self):
        workflow.set_priority(self.normal, users.Actor.named("equipo"), priority=3)
        html = self.client.get("/__ticketshot/panel/TS-3/").content.decode()
        self.assertIn("Normal → High", html)


class ExportTests(EnglishTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())

    def test_markdown_names_a_priority_other_than_normal(self):
        ticket = self.raise_ticket(priority=3)
        self.assertEqual(report.markdown(ticket)[0], "## TS-1 · Change requested · Desktop · High priority")
        self.assertNotIn("priority", report.markdown(self.raise_ticket())[0])

    def test_json_carries_the_level_name(self):
        self.raise_ticket(priority=1)
        out = StringIO()
        call_command("ticketshot_status", "--json", stdout=out)
        self.assertEqual(json.loads(out.getvalue())[0]["priority"], "low")


class CreateCommandTests(EnglishTestCase):
    def setUp(self):
        super().setUp()
        folder = Path(tempfile.mkdtemp(prefix="ticketshot-priority-"))
        self.addCleanup(shutil.rmtree, folder, True)
        self.image = folder / "antes.png"
        self.image.write_bytes(png(1440, 900))

    def create(self, *extra):
        call_command("ticketshot_create", "--url", "/x/", "--device", "desktop",
                     "--image", str(self.image), "--note", "x", *extra,
                     stdout=StringIO(), stderr=StringIO())
        return Ticket.objects.latest("pk")

    def test_normal_by_default(self):
        self.assertEqual(self.create().priority, P.NORMAL)

    def test_a_named_level(self):
        self.assertEqual(self.create("--priority", "urgent").priority, P.URGENT)

    def test_an_unknown_level_is_refused(self):
        with self.assertRaises(CommandError):
            self.create("--priority", "someday")
        self.assertFalse(Ticket.objects.exists())

    def test_from_files_validates_too(self):
        with self.assertRaisesMessage(ValidationError, "Priority must be"):
            submission.from_files(note_text="x", url="/x/", images=[], device="desktop",
                                  actor=users.Actor.named("equipo"), priority_level=7)


class AdminTests(TicketShotTestCase):
    def test_the_list_shows_and_filters_priority(self):
        self.client.force_login(make_user())
        self.raise_ticket(priority=4)
        self.client.force_login(make_user("admin", perms=(), superuser=True))
        html = self.client.get("/admin/ticketshot/ticket/", {"priority__exact": "4"}).content.decode()
        self.assertIn("TS-1", html)
        self.assertIn("priority__exact=1", html)
        html = self.client.get("/admin/ticketshot/ticket/", {"priority__exact": "1"}).content.decode()
        self.assertNotIn("/change/", html)


class EventKindTests(TicketShotTestCase):
    def test_a_priority_event_is_recorded_in_the_shared_history(self):
        self.client.force_login(make_user())
        ticket = self.raise_ticket()
        workflow.set_priority(ticket, users.Actor.named("equipo"), priority=1)
        self.assertEqual(TicketEvent.objects.filter(kind="priority").count(), 1)
