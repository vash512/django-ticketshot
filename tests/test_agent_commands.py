"""Commands an assistant uses to read, move, comment, and install its skill."""
import json
import shutil
import tempfile
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from unittest import mock

from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError

from ticketshot import conf, users, workflow
from ticketshot.models import Ticket

from .helpers import REVIEWER, TicketShotTestCase, make_user, ts

TEAM = users.Actor.named("equipo")


def run(name, *args):
    out = StringIO()
    call_command(name, *args, stdout=out, stderr=StringIO())
    return out.getvalue()


class MoveTests(TicketShotTestCase):
    def setUp(self):
        self.client.force_login(make_user())
        self.first = self.raise_ticket()
        self.second = self.raise_ticket(note="Second")

    def statuses(self):
        return list(Ticket.objects.order_by("number").values_list("status", flat=True))

    def test_to_in_review_says_what_was_implemented(self):
        data = json.loads(run("ticketshot_move", "TS-1", "2", "--to", "in_review",
                              "--note", "Both fixed.", "--author", "Ana", "--json"))
        self.assertEqual([m["key"] for m in data["moves"]], ["TS-1", "TS-2"])
        self.assertEqual(data["destination"]["project"], "pruebas")
        self.assertEqual(self.statuses(), ["in_review", "in_review"])
        ticket = Ticket.objects.get(number=1)
        self.assertEqual(ticket.implementation_note, "Both fixed.")
        self.assertEqual(ticket.history.order_by("pk").last().actor_label, "Ana")

    def test_other_moves_keep_the_implementation_note(self):
        run("ticketshot_move", "TS-1", "--to", "in_progress", "--note", "Starting")
        ticket = Ticket.objects.get(number=1)
        self.assertEqual((ticket.status, ticket.implementation_note), ("in_progress", ""))
        self.assertEqual(ticket.history.order_by("pk").last().text, "Starting")

    def test_one_invalid_ticket_changes_none(self):
        workflow.set_status(self.second, "in_review", TEAM)
        with self.assertRaisesMessage(CommandError, "TS-2"):
            run("ticketshot_move", "TS-1", "TS-2", "--to", "requested")
        self.assertEqual(self.statuses(), ["requested", "in_review"])
        with self.assertRaisesMessage(CommandError, "TS-7"):
            run("ticketshot_move", "TS-1", "TS-7", "--to", "in_review")
        self.assertEqual(self.statuses(), ["requested", "in_review"])

    def test_discarding_needs_yes(self):
        with self.assertRaises(CommandError):
            run("ticketshot_move", "TS-1", "--to", "discarded")
        self.assertEqual(self.statuses()[0], "requested")
        run("ticketshot_move", "TS-1", "--to", "discarded", "--yes")
        self.assertEqual(self.statuses()[0], "discarded")

    def test_approving_is_not_offered(self):
        with self.assertRaises(CommandError):
            run("ticketshot_move", "TS-1", "--to", "approved")

    def test_dry_run(self):
        out = run("ticketshot_move", "TS-1", "--to", "in_review", "--dry-run")
        self.assertIn("TS-1", out)
        self.assertEqual(self.statuses()[0], "requested")

    def test_note_from_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            note = Path(folder) / "note.txt"
            note.write_bytes("﻿Listo en celular.".encode("utf-8"))
            run("ticketshot_move", "TS-1", "--to", "in_review", "--note-file", str(note))
        self.assertEqual(Ticket.objects.get(number=1).implementation_note, "Listo en celular.")


class CommentTests(TicketShotTestCase):
    def setUp(self):
        self.client.force_login(make_user())
        self.ticket = self.raise_ticket()

    def test_adds_a_comment_reviewers_see(self):
        run("ticketshot_comment", "TS-1", "--text", "Reaches review tomorrow.")
        event = self.ticket.history.order_by("pk").last()
        self.assertEqual((event.kind, event.text, event.actor_username),
                         ("comment", "Reaches review tomorrow.", ""))

    def test_empty_and_unknown(self):
        for args in (("TS-1",), ("TS-1", "--text", "  "), ("TS-9", "--text", "x")):
            with self.subTest(args), self.assertRaises(CommandError):
                run("ticketshot_comment", *args)
        self.assertEqual(self.ticket.history.count(), 1)


class StatusTests(TicketShotTestCase):
    def setUp(self):
        self.client.force_login(make_user())
        self.ticket = self.raise_ticket()

    def test_filter_and_download(self):
        workflow.set_status(self.raise_ticket(note="Second"), "in_review", TEAM)
        with tempfile.TemporaryDirectory() as folder:
            data = json.loads(run("ticketshot_status", "--status", "in_review",
                                  "--images", folder, "--json"))
            self.assertEqual([t["key"] for t in data], ["TS-2"])
            self.assertTrue(Path(data[0]["files"][0]).is_file())

    def test_markdown_lists_downloaded_files(self):
        with tempfile.TemporaryDirectory() as folder:
            out = run("ticketshot_status", "--key", "TS-1", "--markdown", "--images", folder)
        self.assertIn("01-manual-desktop.webp`", out)

    def test_unknown_key(self):
        for key in ("TS-9", "nonsense"):
            with self.subTest(key), self.assertRaises(CommandError):
                run("ticketshot_status", "--key", key)

    def test_a_storage_failure_is_reported_not_fatal(self):
        self.ticket.images.update(image="tickets/gone.webp", size_bytes=1)
        with tempfile.TemporaryDirectory() as folder:
            out, err = StringIO(), StringIO()
            call_command("ticketshot_status", "--json", "--images", folder, stdout=out, stderr=err)
        self.assertEqual(json.loads(out.getvalue())[0]["files"], [])
        self.assertIn("TS-1", err.getvalue())

    def test_a_rejection_with_a_new_capture_is_listed(self):
        workflow.set_status(self.ticket, "in_review", TEAM)
        child = self.raise_ticket(note="Still wrong")
        workflow.reject(self.ticket, TEAM, text="", chained=child)
        self.assertIn("TS-2", run("ticketshot_status", "--key", "TS-1", "--markdown"))


class PipedOutputTests(TicketShotTestCase):
    def test_a_windows_pipe_takes_any_character_reviewers_write(self):
        self.client.force_login(make_user())
        self.raise_ticket(note="Falta el total 👍 → revisar")
        buffer = BytesIO()
        pipe = TextIOWrapper(buffer, encoding="cp1252", newline="")
        with mock.patch("sys.stdout", pipe):
            call_command("ticketshot_status", "--markdown")
        pipe.flush()
        self.assertIn("👍 → revisar", buffer.getvalue().decode("utf-8"))


class HelpTests(TicketShotTestCase):
    def test_every_command_prints_its_help(self):
        from django.core.management import get_commands, load_command_class

        names = [name for name, app in get_commands().items() if app == "ticketshot"]
        self.assertIn("ticketshot_pull", names)
        for name in names:
            with self.subTest(name):
                command = load_command_class("ticketshot", name)
                self.assertIn(name, command.create_parser("manage.py", name).format_help())


class UntrustedTextTests(TicketShotTestCase):
    """What reviewers write cannot hide text or drive a terminal."""

    HIDDEN = ("seen <div hidden>x</div> <?run?> <!y> ![i](http://evil.test/z) &#x202E;\n"
              "[//]: # (secret)\n"
              "bell\x07 esc\x1b]52;c;AAAA\x07 nul\x00 bidi‮ tag\U000e0041 end 👍")

    def setUp(self):
        self.client.force_login(make_user(perms=REVIEWER))
        self.ticket = self.raise_ticket(note=self.HIDDEN)
        workflow.comment(self.ticket, users.Actor.named("<b hidden>Eve\x1b[8m", "eve"),
                         text=self.HIDDEN)

    def assert_inert(self, text):
        for bad in ("<div", "<?", "<!y", "<b ", "![i]", "&#x", "\n> [//]:", "\x07", "\x1b",
                    "\x00", "‮", "\U000e0041"):
            self.assertNotIn(bad, text, repr(bad))
        self.assertIn("seen", text)
        self.assertIn("end 👍", text)

    def test_markdown(self):
        self.assert_inert(run("ticketshot_status", "--markdown"))

    def test_pending_file_stays_usable(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "p.md"
            run("ticketshot_pull", "--file", str(file))
            run("ticketshot_pull", "--file", str(file))
            self.assert_inert(file.read_text(encoding="utf-8"))

    def test_links_definitions_fences_and_math_cannot_hide_text(self):
        tricks = ('[see](https://x.test/a "order one") [click](#order-two)\n'
                  '[a\\]b]: /x "order three"\n[two\nlines]: /y "order four"\n'
                  "```order five\nvisible\n```\n- ~~~order six\n$$\n\\phantom{order seven}\n$$")
        workflow.comment(self.ticket, users.Actor.named("Eve", "eve"), text=tricks)
        workflow.comment(self.ticket, users.Actor.named("Ana", "ana"), text="Total $1,250.00")
        out = run("ticketshot_status", "--markdown")
        quoted = "\n".join(line for line in out.splitlines() if line.startswith(">"))
        for bad in ("[", "```", "~~~", "$$", "$\n"):
            self.assertNotIn(bad, quoted, repr(bad))
        for number in ("one", "two", "three", "four", "five", "six", "seven"):
            self.assertIn(f"order{'-' if number == 'two' else ' '}{number}", quoted)
        self.assertIn("Total $1,250.00", quoted)

    def test_the_title_shows_the_path_as_it_is(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(trigger_path="/a<b>&c/")
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "p.md"
            run("ticketshot_pull", "--file", str(file))
            title = next(line for line in file.read_text(encoding="utf-8").splitlines()
                         if line.startswith("- ["))
        self.assertIn("`/a<b>&c/`", title)

    def test_terminal_output(self):
        out = run("ticketshot_status")
        for bad in ("\x07", "\x1b", "\x00", "‮"):
            self.assertNotIn(bad, out, repr(bad))


class SkillCommandTests(TicketShotTestCase):
    def test_an_older_untouched_skill_is_updated(self):
        from ticketshot.management.commands.ticketshot_skill import stamped

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "SKILL.md"
            target.write_text(stamped("an older version\n"), encoding="utf-8", newline="\n")
            run("ticketshot_skill", "--dir", folder)
            self.assertIn("name: ticketshot", target.read_text(encoding="utf-8"))
            target.write_text(stamped("older\n") + "my line\n", encoding="utf-8", newline="\n")
            with self.assertRaises(CommandError):
                run("ticketshot_skill", "--dir", folder)

    def test_prints_the_packaged_skill(self):
        out = run("ticketshot_skill")
        self.assertTrue(out.startswith("---\nname: ticketshot\n"))
        self.assertIn("ticketshot_push", out)

    def test_install_never_discards_edits_silently(self):
        with tempfile.TemporaryDirectory() as folder:
            run("ticketshot_skill", "--dir", folder)
            target = Path(folder) / "SKILL.md"
            run("ticketshot_skill", "--dir", folder)  # unchanged: fine
            target.write_text("mine", encoding="utf-8")
            with self.assertRaises(CommandError):
                run("ticketshot_skill", "--dir", folder)
            self.assertEqual(target.read_text(encoding="utf-8"), "mine")
            run("ticketshot_skill", "--dir", folder, "--force")
            self.assertIn("name: ticketshot", target.read_text(encoding="utf-8"))

    def test_install_in_the_project(self):
        base = Path(tempfile.mkdtemp(prefix="ticketshot-skill-project-"))
        self.addCleanup(shutil.rmtree, base, True)
        with self.settings(BASE_DIR=base):
            run("ticketshot_skill", "--install")
        self.assertTrue((base / ".claude" / "skills" / "ticketshot" / "SKILL.md").is_file())

    def test_every_command_in_the_skill_exists(self):
        import re

        from django.core.management import get_commands

        named = set(re.findall(r"ticketshot_[a-z]+", run("ticketshot_skill")))
        self.assertLessEqual(named, set(get_commands()))


class ConfigTests(TicketShotTestCase):
    def test_reports_the_tools_without_the_password(self):
        with ts(CAPTURE_LOGIN={"username": "robot", "password": "s3cret-value"},
                PENDING_FILE="docs/pending.md"):
            out = run("ticketshot_config", "--json")
            text = run("ticketshot_config")
        data = json.loads(out)
        self.assertTrue(data["capture"]["login_configured"])
        self.assertTrue(data["pending_file"].replace("\\", "/").endswith("docs/pending.md"))
        for output in (out, text):
            self.assertNotIn("s3cret-value", output)
            self.assertNotIn("robot", output)

    def test_the_password_is_not_in_the_config_repr(self):
        config = conf.parse({"CAPTURE_LOGIN": {"username": "robot", "password": "s3cret-value"}})
        self.assertEqual(config.capture_login["password"], "s3cret-value")
        self.assertNotIn("s3cret-value", repr(config))

    def test_capture_login_must_be_complete(self):
        for value in ({"username": "robot"}, {"username": "", "password": "x"}, 42,
                      "no.such.function"):
            with self.subTest(value), self.assertRaises(ImproperlyConfigured):
                conf.parse({"CAPTURE_LOGIN": value})
        self.assertIsNone(conf.parse({"CAPTURE_LOGIN": {}}).capture_login)
