"""Images uploaded from the bar, and what a bar submission may carry."""
import json
from io import StringIO
from unittest import mock

from django.core.management import call_command

from ticketshot import submission
from ticketshot.models import Ticket

from .helpers import TicketShotTestCase, make_user, ts, upload


class BarUploadTests(TicketShotTestCase):
    def setUp(self):
        self.client.force_login(make_user())

    def test_an_upload_keeps_the_device_it_was_given_or_none(self):
        payload, files = self.note_payload(images=2, device="desktop")
        payload["images"][0].update(method="upload", device="mobile")
        payload["images"][1].update(method="upload")
        payload["images"][1].pop("pageUrl")
        self.assertEqual(self.post(payload, files).status_code, 201)
        images = list(Ticket.objects.get().images.order_by("position"))
        self.assertEqual([(i.method, i.device) for i in images], [("upload", "mobile"), ("upload", "")])

    def test_a_capture_still_takes_the_ticket_device(self):
        payload, files = self.note_payload(device="mobile")
        self.assertEqual(self.post(payload, files).status_code, 201)
        self.assertEqual(Ticket.objects.get().images.get().device, "mobile")

    def test_files_the_submission_does_not_list_are_refused(self):
        payload, files = self.note_payload()
        files["extra"] = upload("extra.png")
        self.assertEqual(self.post(payload, files).status_code, 400)

    def test_a_field_sent_twice_or_listed_twice_is_refused(self):
        payload, files = self.note_payload()
        files["image_0"] = [upload("a.png"), upload("b.png")]
        self.assertEqual(self.post(payload, files).status_code, 400)
        payload, files = self.note_payload(images=2)
        payload["images"][1]["field"] = "image_0"
        del files["image_1"]
        self.assertEqual(self.post(payload, files).status_code, 400)
        self.assertFalse(Ticket.objects.exists())

    def test_a_field_that_is_not_a_name_is_an_error_not_a_crash(self):
        payload, files = self.note_payload()
        payload["images"][0]["field"] = ["image_0"]
        self.assertEqual(self.post(payload, files).status_code, 400)

    def test_an_image_cannot_use_a_json_list_name(self):
        payload, files = self.note_payload()
        payload["images"][0]["field"] = "events"
        files = {"events": files["image_0"]}
        with mock.patch("ticketshot.submission._json_file") as json_read, \
                mock.patch("ticketshot.imaging.normalize_upload") as image_read:
            self.assertEqual(self.post(payload, files).status_code, 400)
        json_read.assert_not_called()
        image_read.assert_not_called()

    def test_logs_and_events_are_listed_files(self):
        payload, files = self.note_payload()
        files["logs"] = upload("logs.json", json.dumps([]).encode(), "application/json")
        self.assertEqual(self.post(payload, files).status_code, 201)


class RequestBudgetTests(TicketShotTestCase):
    def test_the_largest_body_of_each_form(self):
        mib = 2**20
        with ts(MAX_IMAGES=20, RECORDING_MAX_STEPS=8, MAX_IMAGE_BYTES=12 * mib, MAX_JSON_BYTES=4 * mib):
            budget = submission.request_budget()
            # A note with 20 images is larger than a 10-image recording.
            self.assertEqual(budget["bar"], 20 * 12 * mib + 2 * 4 * mib + mib)
            self.assertEqual(budget["panel"], 20 * 12 * mib + mib)
        with ts(MAX_IMAGES=3, RECORDING_MAX_STEPS=8, MAX_IMAGE_BYTES=mib, MAX_JSON_BYTES=mib):
            self.assertEqual(submission.request_budget()["bar"], 10 * mib + 2 * mib + mib)

    def test_the_config_command_says_it(self):
        out = StringIO()
        call_command("ticketshot_config", "--json", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["max_request_bytes"], submission.request_budget())
