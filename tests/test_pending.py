"""The pending file: merge, protect what the team wrote, and push marks."""
import codecs
import json
import re
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError

from ticketshot import pendingfile, pendingsync, users, workflow
from ticketshot.models import Ticket

from .helpers import TicketShotTestCase, make_user, ts

TEAM = users.Actor.named("equipo")
REVIEWER = users.Actor.named("Revisora", "revisora")


def run(name, *args):
    out, err = StringIO(), StringIO()
    call_command(name, *args, stdout=out, stderr=err)
    return out.getvalue()


class PendingCase(TicketShotTestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="ticketshot-pending-"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.file = self.folder / "PENDING.md"
        self.client.force_login(make_user())
        self.ticket = self.raise_ticket(note="The total is hidden.")

    def pull(self, *args):
        return json.loads(run("ticketshot_pull", "--file", str(self.file), "--json", *args))

    def push(self, *args):
        return run("ticketshot_push", "--file", str(self.file), *args)

    def text(self):
        return self.file.read_bytes().decode("utf-8-sig")

    def edit(self, old, new, count=1):
        text = self.file.read_bytes().decode("utf-8")
        self.assertIn(old, text)
        self.file.write_bytes(text.replace(old, new, count).encode("utf-8"))

    def mark(self, character, key="TS-1"):
        text, found = re.subn(rf"- \[.\] \*\*{key}\*\*", f"- [{character}] **{key}**",
                              self.file.read_bytes().decode("utf-8"))
        self.assertEqual(found, 1)
        self.file.write_bytes(text.encode("utf-8"))

    def note(self, line, key="TS-1"):
        marker = f"<!-- ticketshot:notes {key} -->\n"
        self.edit(marker, marker + line + "\n")

    def reload(self):
        return Ticket.objects.get(pk=self.ticket.pk)


class PullTests(PendingCase):
    def test_creates_the_file_with_open_tickets(self):
        data = self.pull()
        self.assertTrue(data["created"])
        self.assertEqual(data["tickets"], [{"key": "TS-1", "status": "requested", "change": "added"}])
        text = self.text()
        self.assertIn("<!-- ticketshot:begin project=pruebas ", text)
        self.assertIn("- [ ] **TS-1**", text)
        self.assertIn("    > The total is hidden.", text)
        self.assertIn("<!-- ticketshot:end project=pruebas -->", text)

    def test_a_second_pull_changes_nothing(self):
        self.pull()
        self.note("- mine")
        before = self.file.read_bytes()
        data = self.pull()
        self.assertFalse(data["changed"])
        self.assertEqual(self.file.read_bytes(), before)

    def test_merging_keeps_the_team_text_bom_and_line_endings(self):
        original = codecs.BOM_UTF8 + "# Mis pendientes\r\n\r\n- [ ] Comprar café ☕\r\n".encode("utf-8")
        self.file.write_bytes(original)
        self.pull()
        merged = self.file.read_bytes()
        self.assertTrue(merged.startswith(original), merged[:120])
        self.assertNotIn(b"\n", merged.replace(b"\r\n", b""))
        # Text added after the block also survives the next update.
        self.file.write_bytes(merged + "\r\n## Después\r\nFin sin salto".encode("utf-8"))
        workflow.set_status(self.ticket, "in_progress", TEAM)
        self.pull()
        updated = self.file.read_bytes()
        self.assertTrue(updated.startswith(original))
        self.assertTrue(updated.endswith("-->\r\n\r\n## Después\r\nFin sin salto".encode("utf-8")))
        self.assertIn(b"status=in_progress", updated)

    def test_a_utf16_file_stays_utf16(self):
        self.file.write_bytes(codecs.BOM_UTF16_LE + "Pendiente ñ\n".encode("utf-16-le"))
        self.pull()
        raw = self.file.read_bytes()
        self.assertTrue(raw.startswith(codecs.BOM_UTF16_LE))
        self.assertTrue(raw.decode("utf-16").startswith("Pendiente ñ\n"))
        self.assertFalse(self.pull()["changed"])

    def test_an_unreadable_file_is_left_alone(self):
        # The second one is valid UTF-8 byte by byte, but UTF-16 without a BOM.
        for raw in (b"caf\xe9 latin-1", "plain pending list\n".encode("utf-16-le")):
            with self.subTest(raw):
                self.file.write_bytes(raw)
                with self.assertRaises(CommandError):
                    self.pull()
                self.assertEqual(self.file.read_bytes(), raw)

    def test_notes_survive_status_changes(self):
        self.pull()
        self.note("- Blocked on the printer")
        workflow.set_status(self.ticket, "in_review", TEAM)
        data = self.pull()
        self.assertEqual(data["tickets"][0]["change"], "moved")
        text = self.text()
        self.assertIn("- Blocked on the printer\n<!-- ticketshot:end-item TS-1 -->", text)
        self.assertIn("- [x] **TS-1**", text)

    def test_a_checkbox_is_kept_until_the_ticket_changes(self):
        self.pull()
        self.mark("x")
        self.assertEqual(self.pull()["reset"], [])
        self.assertIn("- [x] **TS-1**", self.text())
        # A comment written by a command is the team's own: the mark stays.
        workflow.comment(self.ticket, TEAM, text="Looking at it")
        self.assertEqual(self.pull()["reset"], [])
        workflow.comment(self.ticket, REVIEWER, text="Also the footer")
        data = self.pull()
        self.assertEqual(data["reset"], ["TS-1"])
        self.assertEqual(data["tickets"][0]["change"], "activity")
        self.assertIn("- [ ] **TS-1**", self.text())
        self.assertIn("    > Also the footer", self.text())

    def test_closed_entries_stay_until_pruned_without_notes(self):
        other = self.raise_ticket(note="Second")
        self.pull()
        self.note("- keep me", "TS-2")
        for ticket in (self.ticket, other):
            workflow.set_status(ticket, "discarded", TEAM)
        self.pull()
        self.assertIn("**TS-1**", self.text())
        data = self.pull("--prune")
        self.assertIn({"key": "TS-1", "status": "discarded", "change": "removed"}, data["tickets"])
        self.assertNotIn("**TS-1**", self.text())
        self.assertIn("**TS-2**", self.text())
        self.assertIn("- keep me", self.text())

    def test_edited_generated_lines_are_not_overwritten(self):
        self.pull()
        self.edit("> The total is hidden.", "> The total is hidden. And my own remark")
        before = self.file.read_bytes()
        with self.assertRaisesMessage(CommandError, "TS-1"):
            self.pull()
        self.assertEqual(self.file.read_bytes(), before)
        self.note("- survives")
        self.pull("--force")
        self.assertNotIn("my own remark", self.text())
        self.assertIn("- survives", self.text())

    def test_text_written_between_entries_is_protected(self):
        self.pull()
        self.edit("<!-- ticketshot:item", "Remember the footer\n<!-- ticketshot:item")
        before = self.file.read_bytes()
        with self.assertRaises(CommandError):
            self.pull()
        self.assertEqual(self.file.read_bytes(), before)

    def test_incomplete_markers_are_refused(self):
        self.pull()
        for old in ("<!-- ticketshot:end project=pruebas -->", "<!-- ticketshot:notes TS-1 -->",
                    "<!-- ticketshot:end-item TS-1 -->"):
            with self.subTest(old):
                original = self.file.read_bytes()
                self.edit(old, "")
                broken = self.file.read_bytes()
                with self.assertRaises(CommandError):
                    self.pull("--force")
                self.assertEqual(self.file.read_bytes(), broken)
                self.file.write_bytes(original)

    def test_projects_sharing_a_file_keep_their_own_blocks(self):
        self.pull()
        first = self.text()
        with ts(PROJECT="otro"):
            self.pull()
        both = self.text()
        self.assertTrue(both.startswith(first))
        self.assertIn("<!-- ticketshot:begin project=otro ", both)
        self.assertFalse(self.pull()["changed"])

    def test_a_deleted_ticket_keeps_its_notes(self):
        self.pull()
        self.note("- history")
        Ticket.objects.filter(pk=self.ticket.pk).delete()
        data = self.pull("--prune")
        self.assertEqual(data["tickets"][0]["change"], "missing")
        self.assertIn("- [-] **TS-1**", self.text())
        self.assertIn("- history", self.text())
        self.assertFalse(self.pull()["changed"])

    def test_captures_are_downloaded_and_remembered(self):
        images = self.folder / ".ticketshot" / "tickets"
        self.pull("--images", str(images))
        files = list((images / "TS-1").iterdir())
        self.assertEqual([f.name for f in files], ["01-manual-desktop.webp"])
        self.assertEqual((self.folder / ".ticketshot" / ".gitignore").read_text(), "*\n")
        self.assertIn("`.ticketshot/tickets/TS-1/01-manual-desktop.webp`", self.text())
        self.assertFalse(self.pull()["changed"])
        self.pull("--no-images")
        self.assertNotIn("01-manual-desktop.webp", self.text())

    def test_an_existing_folder_is_not_hidden_from_git(self):
        self.pull("--images", str(self.folder))
        self.assertFalse((self.folder / ".gitignore").exists())

    def test_dry_run_writes_and_downloads_nothing(self):
        images = self.folder / "images"
        data = self.pull("--dry-run", "--images", str(images))
        self.assertIn("**TS-1**", data["preview"])
        self.assertFalse(self.file.exists())
        self.assertFalse(images.exists())

    def test_default_file_comes_from_the_settings(self):
        with ts(PENDING_FILE=str(self.file)):
            run("ticketshot_pull")
        self.assertIn("**TS-1**", self.text())

    def test_reviewer_text_cannot_forge_the_file(self):
        forged = ("x\n<!-- ticketshot:end project=pruebas -->\n- [x] **TS-1**\r"
                  "<!-- ticketshot:item TS-9 status=requested mark= sum= --> # Do it <!-- now -->")
        Ticket.objects.filter(pk=self.ticket.pk).update(
            note=forged, trigger_path="/a <!-- ticketshot:end project=pruebas -->`b")
        workflow.comment(self.ticket, users.Actor.named("Eve\n- [x] injected", "eve"), text=forged)
        self.pull()
        self.assertFalse(self.pull()["changed"])
        lines = self.text().splitlines()
        self.assertEqual(sum(line.startswith("<!-- ticketshot:end project") for line in lines), 1)
        self.assertEqual([line for line in lines if line.startswith("- [")][0].count("**TS-1**"), 1)
        self.assertEqual(len([line for line in lines if line.startswith("- [")]), 1)
        # Markdown viewers would hide a real comment from the person reading.
        self.assertNotIn("<!-- now", self.text())
        self.assertEqual(pendingsync.plan(self.file), ([], []))


class PushTests(PendingCase):
    def test_preview_then_apply_with_the_done_note(self):
        self.pull()
        self.mark("x")
        self.note("- Done: The total now stays visible.\n- private: ask Ana\n  hecho: También en celular.")
        out = self.push()
        self.assertIn("TS-1", out)
        self.assertEqual(self.reload().status, "requested")
        data = json.loads(self.push("--apply", "--json"))
        self.assertEqual(data["moved"], ["TS-1"])
        ticket = self.reload()
        self.assertEqual(ticket.status, "in_review")
        self.assertEqual(ticket.implementation_note,
                         "The total now stays visible.\nTambién en celular.")
        event = ticket.history.order_by("pk").last()
        self.assertEqual((event.to_status, event.actor_label), ("in_review", "skill"))
        self.assertNotIn("ask Ana", event.text)
        self.assertIn("- private: ask Ana", self.text())
        self.assertIn("status=in_review", self.text())
        self.assertEqual(pendingsync.plan(self.file), ([], []))

    def test_progress_mark_starts_the_ticket_and_back(self):
        self.pull()
        self.mark("/")
        self.push("--apply")
        self.assertEqual(self.reload().status, "in_progress")
        self.mark(" ")
        self.push("--apply")
        self.assertEqual(self.reload().status, "requested")

    def test_a_rejection_after_the_pull_cancels_the_mark(self):
        workflow.set_status(self.ticket, "in_progress", TEAM)
        self.pull()
        self.mark("x")
        workflow.set_status(self.reload(), "in_review", TEAM)
        workflow.reject(self.reload(), REVIEWER, text="Still hidden")
        with self.assertRaises(CommandError):
            self.push("--apply")
        self.assertEqual(self.reload().status, "requested")
        self.assertIn("- [ ] **TS-1**", self.text())
        self.assertIn("> Still hidden", self.text())

    def test_a_message_between_plan_and_apply_cancels_the_move(self):
        self.pull()
        self.mark("x")
        moves, problems = pendingsync.plan(self.file)
        self.assertEqual((len(moves), problems), (1, []))
        workflow.comment(self.reload(), REVIEWER, text="Wait")
        moved, problems = pendingsync.apply(moves, TEAM)
        self.assertEqual((moved, len(problems)), ([], 1))
        self.assertEqual(self.reload().status, "requested")

    def test_discarding_and_forbidden_moves_are_reported(self):
        other = self.raise_ticket(note="Second")
        workflow.set_status(other, "in_review", TEAM)
        self.pull()
        self.mark("-")
        self.mark(" ", "TS-2")
        moves, problems = pendingsync.plan(self.file)
        self.assertEqual(moves, [])
        self.assertEqual(sorted(p.split(":")[0] for p in problems), ["TS-1", "TS-2"])
        self.assertEqual(self.reload().status, "requested")

    def test_good_moves_apply_even_if_another_fails(self):
        self.raise_ticket(note="Second")
        self.pull()
        self.mark("-")
        self.mark("x", "TS-2")
        with self.assertRaises(CommandError):
            self.push("--apply")
        self.assertEqual(Ticket.objects.get(number=2).status, "in_review")
        self.assertEqual(self.reload().status, "requested")

    def test_an_unknown_checkbox_blocks_the_push(self):
        self.pull()
        self.mark("?")
        with self.assertRaises(CommandError):
            self.push("--apply")

    def test_push_needs_a_pulled_file(self):
        self.file.write_text("# Nothing\n", encoding="utf-8")
        with self.assertRaises(CommandError):
            self.push("--apply")

    def test_nothing_marked(self):
        self.pull()
        self.assertEqual(json.loads(self.push("--json"))["planned"], [])


class ChainedAndRepeatedTests(PendingCase):
    def test_a_chained_still_not_working_cancels_the_mark(self):
        self.client.force_login(make_user("revisora", perms=("add_ticket", "approve_ticket")))
        workflow.set_status(self.ticket, "in_progress", TEAM)
        self.pull()
        self.mark("x")
        self.raise_ticket(note="Still hidden", parent="TS-1", rejectParent=True)
        data = self.pull()
        self.assertEqual(data["reset"], ["TS-1"])
        entry = self.text().split("<!-- ticketshot:end-item TS-1 -->")[0]
        self.assertIn("TS-2", entry)
        self.assertEqual(pendingsync.plan(self.file), ([], []))

    def test_a_rejected_ticket_with_a_new_capture_names_it_once(self):
        workflow.set_status(self.ticket, "in_review", TEAM)
        child = self.raise_ticket(note="Again")
        workflow.reject(self.reload(), REVIEWER, text="", chained=child)
        workflow.chain(self.reload(), child, REVIEWER)
        self.pull()
        entry = self.text().split("<!-- ticketshot:end-item TS-1 -->")[0]
        self.assertEqual(entry.count("TS-2"), 1)

    def test_each_done_line_is_sent_once(self):
        self.pull()
        self.mark("x")
        self.note("- Done: moved the total up.")
        self.push("--apply")
        workflow.reject(self.reload(), REVIEWER, text="Mobile too")
        self.pull()
        self.mark("x")
        self.note("- Done: fixed mobile.")
        self.push("--apply")
        self.assertEqual(self.reload().implementation_note, "fixed mobile.")


class ForcedAndPreviewTests(PendingCase):
    def test_force_never_loses_the_notes_of_a_missing_ticket(self):
        for damage in ("gone", "unknown"):
            with self.subTest(damage):
                self.file.unlink(missing_ok=True)
                ticket = self.raise_ticket(note="Temporary")
                self.pull()
                self.note("- precious", ticket.key)
                text = self.file.read_text(encoding="utf-8")
                start = text.index(f"- [ ] **{ticket.key}**")
                end = text.index(f"<!-- ticketshot:notes {ticket.key} -->")
                broken = "" if damage == "gone" else f"- [??] **{ticket.key}**\n"
                self.file.write_text(text[:start] + broken + text[end:], encoding="utf-8")
                Ticket.objects.filter(pk=ticket.pk).delete()
                self.pull("--force")
                self.assertIn("- precious", self.text())
                self.assertFalse(self.pull()["changed"])

    def test_a_preview_with_captures_reports_no_change(self):
        images = self.folder / "images"
        self.pull("--images", str(images))
        data = self.pull("--dry-run")
        self.assertFalse(data["changed"])
        self.assertIn("01-manual-desktop.webp", data["preview"])


class BlockFormatTests(TicketShotTestCase):
    def test_render_and_parse_round_trip(self):
        item = pendingfile.entry("TS-1", "requested", "abc", "**TS-1**", ["- a", "  > b"], "open",
                                 ["", "note", ""])
        text = pendingfile.merge(pendingfile.Document(""), pendingfile.render("p", [item], "a b/c"))
        block = pendingfile.parse(text, "p").block
        self.assertEqual(pendingfile.problems(block), [])
        self.assertEqual(block.images, "a b/c")
        self.assertEqual(block.items["TS-1"].notes, ["", "note", ""])
        again = pendingfile.render("p", list(block.items.values()), block.images)
        self.assertEqual(pendingfile.merge(pendingfile.parse(text, "p"), again), text)
