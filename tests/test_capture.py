"""Captures for tickets nobody requested: where they go and what they hide."""
import json
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import LiveServerTestCase
from PIL import Image

from ticketshot import capture
from ticketshot.models import Ticket

from .helpers import TicketShotTestCase, png, ts

LOGIN = {"username": "robot", "password": "s3cret-value"}


def run(name, *args):
    out = StringIO()
    call_command(name, *args, stdout=out, stderr=StringIO())
    return out.getvalue()


class PlanningTests(TicketShotTestCase):
    def prepare(self, url="/page/", device="desktop", **kwargs):
        return capture.prepare(url, device, **kwargs)

    def test_review_url_path_and_devices(self):
        request = self.prepare("page/?q=1", "both")
        self.assertEqual((request.base_url, request.path),
                         ("https://staging.example.test", "/page/?q=1"))
        self.assertEqual(request.devices, ("desktop", "mobile"))
        self.assertEqual(request.login_path, "/login/")
        self.assertIsNone(request.login)

    def test_bad_addresses(self):
        bad = ({"url": "https://evil.test/x"}, {"url": "//evil.test/x"},
               {"base_url": "ftp://files.test"}, {"base_url": "staging.example.test"},
               {"base_url": "https://user:pw@staging.example.test"},
               {"base_url": "http://[bad"})
        for kwargs in bad:
            with self.subTest(kwargs), self.assertRaises(capture.CaptureError):
                self.prepare(**kwargs)
        with ts(REVIEW_URL=""), self.assertRaises(capture.CaptureError):
            self.prepare()

    def test_the_login_only_goes_to_the_review_site_or_this_machine(self):
        with ts(CAPTURE_LOGIN=LOGIN):
            for base in ("", "https://staging.example.test:443", "http://127.0.0.1:8000",
                         "http://localhost", "http://[::1]:8000", "http://shop.localhost:81"):
                with self.subTest(base):
                    self.assertEqual(self.prepare(base_url=base).login, ("robot", "s3cret-value"))
            for base in ("https://evil.test", "http://staging.example.test",
                         "https://staging.example.test.evil.test",
                         "https://staging.example.test:8443", "http://localhost.evil.test"):
                with self.subTest(base):
                    with self.assertRaises(capture.CaptureError):
                        self.prepare(base_url=base)
                    self.assertIsNone(self.prepare(base_url=base, use_login=False).login)

    def test_the_login_can_come_from_a_function_and_stays_out_of_repr(self):
        with ts(CAPTURE_LOGIN=lambda: ("robot", "s3cret-value")):
            request = self.prepare()
        self.assertEqual(request.login, ("robot", "s3cret-value"))
        self.assertNotIn("s3cret-value", repr(request))
        with ts(CAPTURE_LOGIN=lambda: ("robot", "")), self.assertRaises(capture.CaptureError):
            self.prepare()

    def test_browser_errors_never_carry_the_login(self):
        message = capture._clean("fill s3cret-value robot failed\nfill('s3cret-value')",
                                 ("robot", "s3cret-value"))
        self.assertEqual(message, "fill *** *** failed")

    def test_the_mask_module_runs_outside_a_module(self):
        script = capture.mask_script()
        self.assertNotRegex(script, r"(?m)^(import|export)\b")
        self.assertIn("function createMask", script)

    def test_without_playwright_it_says_how_to_install_it(self):
        request = self.prepare(folder=tempfile.mkdtemp())
        with mock.patch.dict(sys.modules, {"playwright": None}):
            with self.assertRaisesMessage(capture.CaptureError, "django-ticketshot[capture]"):
                capture.run(request)


class CreateWithCaptureTests(TicketShotTestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="ticketshot-capture-"))
        self.addCleanup(shutil.rmtree, self.folder, True)

    def fake_run(self, request):
        request.folder.mkdir(parents=True, exist_ok=True)
        taken = []
        for device in request.devices:
            target = request.folder / f"{device}.png"
            target.write_bytes(png())
            taken.append({"device": device, "file": str(target)})
        return taken

    def create(self, *extra):
        return run("ticketshot_create", "--url", "/item/5/", "--device", "both", "--capture",
                   "--capture-out", str(self.folder), *extra)

    def test_capture_and_create_in_one_step(self):
        with mock.patch.object(capture, "run", side_effect=self.fake_run):
            data = json.loads(self.create("--note", "New layout", "--json"))
        self.assertEqual(data["images"], 2)
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.base_url, "https://staging.example.test")
        self.assertEqual(list(ticket.images.values_list("device", flat=True)), ["desktop", "mobile"])

    def test_nothing_is_captured_when_the_ticket_cannot_be_created(self):
        with mock.patch.object(capture, "run") as browser:
            for extra in ((), ("--note", "x", "--parent", "TS-9")):
                with self.subTest(extra), self.assertRaises(CommandError):
                    self.create(*extra)
            with self.assertRaises(CommandError):
                self.create("--note", "x", "--image", "other.png")
        browser.assert_not_called()
        self.assertFalse(Ticket.objects.exists())

    def test_dry_run_as_json_keeps_the_captures(self):
        with mock.patch.object(capture, "run", side_effect=self.fake_run):
            data = json.loads(self.create("--note", "x", "--dry-run", "--json"))
        self.assertEqual((data["written"], data["images"], len(data["captured"])), (False, 2, 2))
        self.assertFalse(Ticket.objects.exists())

    def test_capture_command_reports_files(self):
        with mock.patch.object(capture, "run", side_effect=self.fake_run):
            data = json.loads(run("ticketshot_capture", "--url", "/item/5/", "--device", "mobile",
                                  "--out", str(self.folder), "--json"))
        self.assertEqual(data["captures"][0]["file"], str(self.folder / "mobile.png"))

    def test_capture_errors_are_command_errors(self):
        with self.assertRaises(CommandError):
            run("ticketshot_capture", "--url", "https://evil.test/", "--device", "desktop")

    def test_a_path_rewritten_by_git_bash_is_refused(self):
        rewritten = "C:/Program Files/Git/pos/"
        for args in (("ticketshot_capture", "--url", rewritten, "--device", "desktop"),
                     ("ticketshot_create", "--url", rewritten, "--device", "desktop",
                      "--note", "x", "--capture"),
                     ("ticketshot_create", "--url", "/x/", "--device", "desktop",
                      "--note", "x", "--capture", "--template", rewritten)):
            with self.subTest(args), self.assertRaisesMessage(CommandError, "MSYS_NO_PATHCONV"):
                run(*args)
        self.assertFalse(Ticket.objects.exists())

    def test_a_path_without_the_leading_slash_works(self):
        with mock.patch.object(capture, "run", side_effect=self.fake_run):
            run("ticketshot_create", "--url", "item/5/", "--device", "desktop", "--capture",
                "--capture-out", str(self.folder), "--note", "x")
        ticket = Ticket.objects.get()
        self.assertEqual((ticket.trigger_url, ticket.trigger_path), ("/item/5/", "/item/5/"))


def browser_available():
    if find_spec("playwright") is None:
        return False
    from playwright.sync_api import Error, sync_playwright
    try:
        with sync_playwright() as driver:
            driver.chromium.launch().close()
    except Error:
        return False
    return True


@unittest.skipUnless(browser_available(), "needs Playwright and Chromium")
class BrowserTests(LiveServerTestCase):
    databases = {"default", "ticketshot"}

    def setUp(self):
        get_user_model().objects.create_user("robot", password="s3cret-value")
        self.folder = Path(tempfile.mkdtemp(prefix="ticketshot-browser-"))
        self.addCleanup(shutil.rmtree, self.folder, True)

    def prepare(self, path="/private/", device="both", **kwargs):
        return capture.prepare(path, device, base_url=self.live_server_url,
                               folder=str(self.folder / "out"), **kwargs)

    def test_signs_in_captures_both_sizes_and_hides_marked_data(self):
        with ts(CAPTURE_LOGIN=LOGIN):
            taken = capture.run(self.prepare())
        sizes = {}
        for item in taken:
            image = Image.open(item["file"]).convert("RGB")
            sizes[item["device"]] = image.size
            colors = {color for _count, color in image.getcolors(image.width * image.height)}
            self.assertNotIn((255, 0, 0), colors, "the masked box shows through")
        self.assertEqual(sizes["desktop"][0], 1440)
        self.assertEqual(sizes["mobile"][0], 780)
        # The window grows to the page height.
        self.assertGreater(sizes["desktop"][1], 2000)

    def test_the_wrong_password_and_a_missing_login_are_errors(self):
        with ts(CAPTURE_LOGIN={"username": "robot", "password": "wrong-value"}):
            with self.assertRaises(capture.CaptureError) as caught:
                capture.run(self.prepare(device="desktop"))
        self.assertNotIn("wrong-value", str(caught.exception))
        with self.assertRaises(capture.CaptureError):
            capture.run(self.prepare(device="desktop"))
        with self.assertRaises(capture.CaptureError):
            capture.run(self.prepare("/no-such-view/", "desktop", use_login=False))
        self.assertEqual(list((self.folder / "out").glob("*.png")), [])

    def test_page_scripts_cannot_undo_the_mask(self):
        taken = capture.run(self.prepare("/live/", "desktop", use_login=False))
        image = Image.open(taken[0]["file"]).convert("RGB")
        colors = {color for _count, color in image.getcolors(image.width * image.height)}
        self.assertNotIn((255, 0, 0), colors, "a script ran after the mask")

    def test_a_page_that_keeps_changing_is_not_kept(self):
        with mock.patch.object(capture, "_freeze"):
            with self.assertRaisesMessage(capture.CaptureError, "sigue cambiando"):
                capture.run(self.prepare("/live/", "desktop", use_login=False))
        self.assertEqual(list((self.folder / "out").glob("*.png")), [])

    def test_only_the_requested_view_is_kept(self):
        with self.assertRaisesMessage(capture.CaptureError, "/page/"):
            capture.run(self.prepare("/go/", "desktop", use_login=False))
        # A redirect that only adds the trailing slash is the same view.
        self.assertEqual(len(capture.run(self.prepare("/item/5", "desktop", use_login=False))), 1)

    def test_a_login_form_that_posts_elsewhere_never_gets_the_password(self):
        with ts(CAPTURE_LOGIN=LOGIN):
            # The same login page, but its form sends the fields to another host.
            request = replace(self.prepare(device="desktop"),
                              login_path="/login/?elsewhere=http://127.0.0.1:9/x")
            with self.assertRaisesMessage(capture.CaptureError, "envía datos a otro sitio"):
                capture.run(request)

    def test_the_mask_script_hides_text_passwords_and_the_bar(self):
        from playwright.sync_api import sync_playwright

        script = capture.mask_script()
        with sync_playwright() as driver:
            browser = driver.chromium.launch()
            page = browser.new_page()
            page.set_content(
                "<p id=m>ana@example.test +52 55 1234 5678 $1,250.00</p>"
                "<input type=password id=p value=1234><div data-ticketshot-ui id=u>bar</div>"
                "<div id=h></div><script>document.getElementById('h').attachShadow({mode:'open'})"
                ".innerHTML = '<p>luis@example.test</p>'</script>")
            options = {"selectors": [], "patterns": ["email", "phone"]}
            page.evaluate(script, options)
            left = page.evaluate(script, {**options, "verify": True})
            text = page.inner_text("#m")
            shadow = page.evaluate("document.getElementById('h').shadowRoot.textContent")
            password = page.input_value("#p")
            bar = page.is_visible("#u")
            browser.close()
        self.assertEqual(left, 0)
        self.assertNotIn("example", text + shadow)
        self.assertNotIn("1234 5678", text)
        self.assertIn("$1,250.00", text)
        self.assertEqual(password, "")
        self.assertFalse(bar)
