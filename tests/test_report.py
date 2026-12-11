"""What the Markdown and JSON exports tell about a ticket."""
import json
import re
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.utils.translation import override

from ticketshot import report, states
from ticketshot.models import Ticket

from .helpers import REVIEWER, TicketShotTestCase, json_upload, make_user, png


def run(name, *args):
    out = StringIO()
    call_command(name, *args, stdout=out, stderr=StringIO())
    return out.getvalue()


def recorded(count):
    """A recording: start, clicks, console noise, and end."""
    events = [{"type": "start", "t": 0}]
    for i in range(count):
        events.append({"type": "click", "t": 1000 + i, "label": f"Button {i}"})
        events.append({"type": "console", "t": 1000 + i, "message": f"noise {i}"})
        events.append({"type": "network", "t": 1000 + i, "target": "/api/"})
    return events + [{"type": "stop", "t": 9000}]


class EnglishTestCase(TicketShotTestCase):
    """Read the exports in English, the source language."""

    def setUp(self):
        english = override("en")
        english.__enter__()
        self.addCleanup(english.__exit__, None, None, None)


class OriginTests(EnglishTestCase):
    """TK-3: where, with which version, by whom, and when."""

    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())
        self.ticket = self.raise_ticket()
        Ticket.objects.filter(pk=self.ticket.pk).update(
            app_version="1.4", revision={"commit": "abcdef1234567890", "branch": "staging"})

    def test_markdown_names_site_version_author_and_date(self):
        out = run("ticketshot_status", "--markdown")
        self.assertIn("- Site: `http://testserver`", out)
        self.assertIn("- Version: 1.4 · `abcdef1234` · staging", out)
        self.assertRegex(out, r"- Requested by Ana Prueba \(probador\) on \d{4}-\d\d-\d\d \d\d:\d\d")

    def test_json_carries_them(self):
        data = json.loads(run("ticketshot_status", "--json"))[0]
        self.assertEqual(data["site"], "http://testserver")
        self.assertEqual(data["version"], "1.4")
        self.assertEqual(data["revision"], {"commit": "abcdef1234567890", "branch": "staging"})
        self.assertEqual(data["author"], "Ana Prueba (probador)")
        self.assertTrue(data["created"])
        self.assertEqual(data["steps"], [])

    def test_only_the_site_leaves(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(
            base_url="https://ana:secreto@staging.example.test:8443/admin/?q=ana@example.com")
        self.assertIn("- Site: `https://staging.example.test:8443`", run("ticketshot_status", "--markdown"))
        data = json.loads(run("ticketshot_status", "--json"))[0]
        self.assertEqual(data["site"], "https://staging.example.test:8443")

    def test_a_command_stores_only_the_site(self):
        folder = Path(tempfile.mkdtemp(prefix="ticketshot-site-"))
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "antes.png").write_bytes(png(1440, 900))
        call_command("ticketshot_create", "--url", "/x/", "--device", "desktop", "--note", "x",
                     "--image", str(folder / "antes.png"),
                     "--base-url", "https://ana:secreto@staging.example.test/admin/?q=1",
                     stdout=StringIO(), stderr=StringIO())
        self.assertEqual(Ticket.objects.latest("pk").base_url, "https://staging.example.test")

    def test_a_version_cannot_carry_markdown(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(
            app_version="<b hidden>x</b>", revision={"commit": "`x`\n> y", "branch": "[a](b)"})
        out = run("ticketshot_status", "--markdown")
        line = next(line for line in out.splitlines() if line.startswith("- Version"))
        for bad in ("<b", "[", "\n"):
            self.assertNotIn(bad, line)


class StepsTests(EnglishTestCase):
    """TK-3: the steps of a recorded flow, without console and network."""

    def setUp(self):
        super().setUp()
        self.client.force_login(make_user())

    def raise_recording(self, count):
        payload, files = self.note_payload(kind="recording", durationMs=9000)
        files["events"] = json_upload("events.json", recorded(count))
        response = self.post(payload, files)
        self.assertEqual(response.status_code, 201, response.content)
        return Ticket.objects.get(pk=response.json()["id"])

    def test_steps_are_listed_without_noise(self):
        ticket = self.raise_recording(2)
        lines = report.details(ticket)
        self.assertIn("- Recorded steps: 4", lines)
        self.assertIn("  - 00:01.0 · Click: label: Button 0", lines)
        self.assertFalse(any("noise" in line or "/api/" in line for line in lines))

    def test_a_long_flow_is_capped(self):
        ticket = self.raise_recording(report.STEP_LIMIT + 5)
        lines = report.details(ticket)
        self.assertEqual(len([line for line in lines if re.match(r"  - \d\d:\d\d", line)]),
                         report.STEP_LIMIT)
        self.assertIn("  - 7 more in the panel", lines)

    def test_json_lists_the_steps(self):
        self.raise_recording(3)
        data = json.loads(run("ticketshot_status", "--json"))[0]
        self.assertEqual([step["label"] for step in data["steps"]],
                         ["Recording start", "Click", "Click", "Click", "Recording end"])
        self.assertEqual(data["more_steps"], 0)

    def test_json_caps_the_steps_too(self):
        self.raise_recording(report.STEP_LIMIT + 5)
        data = json.loads(run("ticketshot_status", "--json"))[0]
        self.assertEqual(len(data["steps"]), report.STEP_LIMIT)
        self.assertEqual(data["more_steps"], 7)

    def test_only_where_and_what_leave_the_panel(self):
        payload, files = self.note_payload(kind="recording", durationMs=9000)
        files["events"] = json_upload("events.json", [
            {"type": "input", "t": 10, "label": "Name", "target": "#name", "value": "secret"},
            {"type": "error", "t": 20, "message": "Token abc expired"},
            {"type": "click", "t": 30, "label": "Pay\n## Approved by the owner"},
        ])
        self.assertEqual(self.post(payload, files).status_code, 201)
        ticket = Ticket.objects.get()
        lines = report.details(ticket)
        exported = "\n".join(lines) + run("ticketshot_status", "--json")
        self.assertNotIn("secret", exported)
        self.assertNotIn("Token abc", exported)
        self.assertIn("  - 00:00.0 · Input: label: Name · target: #name", lines)
        # Text from the page cannot start a heading or a line of its own.
        self.assertFalse(any(line.startswith("## Approved") for line in lines))
        self.assertTrue(any("Pay ## Approved by the owner" in line for line in lines))

    def test_only_plain_values_and_signed_views_leave(self):
        payload, files = self.note_payload(kind="recording", durationMs=9000)
        files["events"] = json_upload("events.json", [
            {"type": "click", "t": 10, "label": "Pay", "target": {"message": "hidden value"}},
            {"type": "nav", "t": 20, "label": "link", "url": "/search/?q=ana&page=2",
             "server": {"view": "forged.view"}, "verified": True, "tab": ["x" * 50]},
            {"type": "click", "t": 10 ** 400, "label": "Later"},
        ])
        self.assertEqual(self.post(payload, files).status_code, 201)
        lines = report.details(Ticket.objects.get())
        exported = "\n".join(lines) + run("ticketshot_status", "--json")
        for leaked in ("hidden value", "forged.view", "q=ana", "page=2", "xxxx"):
            self.assertNotIn(leaked, exported)
        self.assertIn("  - 00:00.0 · Click: label: Pay", lines)
        self.assertIn("  - 00:00.0 · Navigation: label: link · URL: /search/?q=…&page=…", lines)
        # A time no recording can have is left out, not a crash.
        self.assertIn("  -  · Click: label: Later", lines)
        # The browser cannot claim what the server saw.
        event = Ticket.objects.get().events[1]
        self.assertNotIn("server", event)
        self.assertNotIn("verified", event)

    def test_the_detail_is_in_the_reader_language(self):
        payload, files = self.note_payload(kind="recording", durationMs=9000)
        files["events"] = json_upload("events.json", [{"type": "click", "t": 10, "label": "Pagar"}])
        self.assertEqual(self.post(payload, files).status_code, 201)
        with override("es"):
            lines = report.details(Ticket.objects.get())
        self.assertIn("  - 00:00.0 · Clic: etiqueta: Pagar", lines)

    def test_a_note_has_no_steps(self):
        ticket = self.raise_ticket()
        self.assertFalse(any(line.startswith("- Recorded steps") for line in report.details(ticket)))

class DeviceCoverageTests(EnglishTestCase):
    """TK-11: a device the ticket names without a capture is flagged."""

    def setUp(self):
        super().setUp()
        self.client.force_login(make_user(perms=REVIEWER))

    def raise_for(self, device, *image_devices):
        payload, files = self.note_payload(images=len(image_devices), device=device)
        for meta, image_device in zip(payload["images"], image_devices):
            meta["device"] = image_device
        response = self.post(payload, files)
        self.assertEqual(response.status_code, 201, response.content)
        return Ticket.objects.get(pk=response.json()["id"])

    def test_both_devices_with_only_a_desktop_capture(self):
        ticket = self.raise_for("both", "desktop", "desktop")
        self.assertIn("- No mobile capture", report.details(ticket))
        data = json.loads(run("ticketshot_status", "--json"))[0]
        self.assertEqual(data["missing_devices"], ["mobile"])
        html = self.client.get(f"/__ticketshot/panel/{ticket.key}/").content.decode()
        self.assertIn('class="tsp-tag is-warn">No mobile capture', html)

    def test_a_mobile_ticket_with_a_desktop_capture(self):
        ticket = self.raise_for("mobile", "desktop")
        self.assertIn("- No mobile capture", report.details(ticket))

    def test_covered_devices_have_no_notice(self):
        ticket = self.raise_for("both", "mobile", "desktop")
        self.assertFalse(any(line.startswith("- No ") for line in report.details(ticket)))

    def test_a_capture_without_a_device_hides_the_gap(self):
        self.assertEqual(states.missing_devices("both", ["desktop", ""]), ())
        self.assertEqual(states.missing_devices("both", []), ())
        self.assertEqual(states.missing_devices("both", ["desktop"]), ("mobile",))
        self.assertEqual(states.missing_devices("desktop", ["desktop"]), ())


class CaptureTextTests(EnglishTestCase):
    """TK-4: what was written on a capture also travels as text."""

    def setUp(self):
        super().setUp()
        self.client.force_login(make_user(perms=REVIEWER))

    def raise_with(self, texts):
        payload, files = self.note_payload()
        payload["images"][0]["texts"] = texts
        response = self.post(payload, files)
        self.assertEqual(response.status_code, 201, response.content)
        return Ticket.objects.get(pk=response.json()["id"])

    def test_the_texts_are_cleaned_and_counted(self):
        ticket = self.raise_with(["  Aquí falta el total  ", "", "   ", 5, None, "x" * 600]
                                 + [f"t{i}" for i in range(30)])
        texts = ticket.images.get().annotation_texts
        self.assertEqual(texts[0], "Aquí falta el total")
        self.assertEqual(len(texts[1]), 500)
        self.assertEqual(len(texts), 20)

    def test_anything_but_a_list_is_no_text(self):
        self.assertEqual(self.raise_with("Aquí").images.get().annotation_texts, [])

    def test_the_exports_and_the_panel_show_them(self):
        ticket = self.raise_with(["Aquí falta el total", "# no es título"])
        lines = report.details(ticket)
        self.assertIn("- Text written on capture 1:", lines)
        self.assertIn("  > Aquí falta el total", lines)
        # Like the note, the texts stay inside a quote, with nothing hidden.
        self.assertIn("  > # no es título", lines)
        data = json.loads(run("ticketshot_status", "--json"))[0]
        self.assertEqual(data["capture_texts"],
                         [{"capture": 1, "texts": ["Aquí falta el total", "# no es título"]}])
        html = self.client.get(f"/__ticketshot/panel/{ticket.key}/").content.decode()
        self.assertIn("Written on it: Aquí falta el total · # no es título", html)

    def test_leading_spaces_do_not_use_up_the_room(self):
        texts = self.raise_with([" " * 600 + "Aquí"]).images.get().annotation_texts
        self.assertEqual(texts, ["Aquí"])

    def test_the_texts_never_change_the_fingerprint(self):
        from types import SimpleNamespace

        from ticketshot import submission
        from ticketshot.intake import NewImage

        clean = SimpleNamespace(sha256="abc")
        image = NewImage(clean=clean, fields={"role": "manual"})
        plain = submission.submission_hash({}, [image], "", False)
        empty = NewImage(clean=clean, fields={"role": "manual", "annotation_texts": []})
        written = NewImage(clean=clean, fields={"role": "manual", "annotation_texts": ["x"]})
        self.assertEqual(submission.submission_hash({}, [empty], "", False), plain)
        # Text cut off the image changes no pixel: it must change the fingerprint.
        self.assertNotEqual(submission.submission_hash({}, [written], "", False), plain)
        self.assertEqual(submission.submission_hash({}, [written], "", False, texts=False), plain)

    def post_draft(self, texts):
        payload, files = self.note_payload(clientId="0f8a3c2e-4b1d-4e6a-9c7f-2d5b8e1a6c30")
        payload["images"][0]["texts"] = texts
        return self.post(payload, files)

    def test_same_pixels_with_other_text_is_other_content(self):
        self.assertEqual(self.post_draft(["alpha"]).status_code, 201)
        self.assertEqual(self.post_draft(["beta"]).status_code, 409)
        self.assertEqual(self.post_draft(["alpha"]).status_code, 200)

    def post_old_bar(self):
        # A tab still running the 0.3.0 bar sends no texts at all.
        payload, files = self.note_payload(clientId="0f8a3c2e-4b1d-4e6a-9c7f-2d5b8e1a6c30")
        return self.post(payload, files)

    def test_an_old_tab_then_a_new_bar_retry_is_the_same_draft(self):
        self.assertEqual(self.post_old_bar().status_code, 201)
        self.assertIsNone(Ticket.objects.get().images.get().annotation_texts)
        self.assertEqual(self.post_draft(["alpha"]).status_code, 200)

    def test_an_empty_list_is_known_to_have_no_text(self):
        self.assertEqual(self.post_draft([]).status_code, 201)
        self.assertEqual(Ticket.objects.get().images.get().annotation_texts, [])
        self.assertEqual(self.post_draft(["alpha"]).status_code, 409)

    def test_a_draft_stored_by_0_3_0_is_the_same_on_retry(self):
        # What 0.3.0 stored for a draft with text: the fingerprint without
        # texts (the same as with none) and no texts at all.
        self.assertEqual(self.post_draft([]).status_code, 201)
        ticket = Ticket.objects.get()
        ticket.images.update(annotation_texts=None)
        self.assertEqual(self.post_draft(["alpha"]).status_code, 200)
        # A ticket that stored texts never matches without them.
        ticket.images.update(annotation_texts=[])
        self.assertEqual(self.post_draft(["alpha"]).status_code, 409)
