"""Tickets opened from the panel, without the bar."""
import struct
import uuid
import zlib
from io import BytesIO
from unittest import mock

from django.test import RequestFactory
from django.core.exceptions import ValidationError
from PIL import Image

from ticketshot import states, submission
from ticketshot.models import Ticket

from .helpers import REVIEWER, TEAM, TESTER, TicketShotTestCase, make_user, png, ts, upload

NEW = "/__ticketshot/panel/new/"


class PanelNewTicketTests(TicketShotTestCase):
    def setUp(self):
        self.user = make_user("revisora", perms=REVIEWER)
        self.client.force_login(self.user)
        self.client_id = str(uuid.uuid4())

    def send(self, **data):
        form = {"client_id": self.client_id, "note": "El total no se ve en celular.",
                "device": "desktop", "priority": "2", "page": ""}
        form.update(data)
        return self.client.post(NEW, form)

    def test_only_who_can_view_and_create_gets_the_form(self):
        self.assertContains(self.client.get(NEW), 'name="client_id"')
        self.assertContains(self.client.get("/__ticketshot/panel/"), NEW)
        for perms in (TEAM, TESTER):
            self.client.force_login(make_user("u" + "".join(perms)[:20], perms=perms))
            self.assertEqual(self.client.get(NEW).status_code, 403)
            self.assertEqual(self.send().status_code, 403)
        self.client.force_login(make_user("equipo", perms=TEAM))
        self.assertNotContains(self.client.get("/__ticketshot/panel/"), NEW)
        self.assertFalse(Ticket.objects.exists())

    def test_a_note_alone_is_a_ticket(self):
        response = self.send()
        ticket = Ticket.objects.get()
        self.assertEqual(response.status_code, 303)
        self.assertTrue(response["Location"].startswith(f"/__ticketshot/panel/{ticket.key}/?ok="))
        self.assertEqual((ticket.source, ticket.status, ticket.kind), ("panel", "requested", "note"))
        self.assertEqual((ticket.trigger_url, ticket.trigger_path, ticket.visited_urls), ("", "", []))
        self.assertEqual(ticket.author_username, "revisora")
        self.assertEqual(ticket.images.count(), 0)
        detail = self.client.get(response["Location"])
        self.assertContains(detail, ticket.key)
        self.assertNotContains(detail, "#ticketshot-compare=")

    def test_images_take_the_device_of_their_input(self):
        response = self.client.post(NEW, {
            "client_id": self.client_id, "note": "Revisar los botones.", "device": "both", "priority": "3",
            "images_desktop": [upload("escritorio.png"), upload("otra.png")],
            "images_mobile": upload("celular.jpg", png(fmt="JPEG"), "image/jpeg"),
        })
        self.assertEqual(response.status_code, 303)
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.priority, states.Priority.HIGH)
        images = list(ticket.images.order_by("position"))
        self.assertEqual([i.device for i in images], ["desktop", "desktop", "mobile"])
        self.assertEqual({i.method for i in images}, {"upload"})
        self.assertEqual({i.captured_at for i in images}, {None})
        self.assertEqual({i.annotation_texts for i in images}, {None})

    def test_an_invalid_image_names_the_file_and_stores_nothing(self):
        response = self.client.post(NEW, {
            "client_id": self.client_id, "note": "x", "device": "desktop", "priority": "2",
            "images_desktop": [upload("bien.png"), upload("notas.png", b"no es imagen")],
        })
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "notas.png", status_code=400)
        self.assertContains(response, self.client_id, status_code=400)
        self.assertFalse(Ticket.objects.exists())

    def test_count_and_unlisted_files_are_refused_before_reading(self):
        with mock.patch("ticketshot.imaging.normalize_upload") as read:
            with ts(MAX_IMAGES=2):
                response = self.client.post(NEW, {
                    "client_id": self.client_id, "note": "x", "device": "desktop", "priority": "2",
                    "images_desktop": [upload("a.png"), upload("b.png")], "images_mobile": upload("c.png")})
            self.assertEqual(response.status_code, 400)
            response = self.client.post(NEW, {"client_id": self.client_id, "note": "x", "device": "desktop",
                                              "priority": "2", "images_desktop": upload("a.png"),
                                              "otro": upload("b.png")})
            self.assertEqual(response.status_code, 400)
        read.assert_not_called()
        self.assertFalse(Ticket.objects.exists())

    def test_fields_are_checked(self):
        for bad in ({"note": ""}, {"device": "tablet"}, {"priority": "9"}, {"priority": "2.5"},
                    {"client_id": "corto"}):
            self.assertEqual(self.send(**bad).status_code, 400, bad)
        self.assertFalse(Ticket.objects.exists())

    def test_the_same_form_sent_twice_is_one_ticket(self):
        def send_with_image():
            return self.client.post(NEW, {"client_id": self.client_id, "note": "Igual.", "device": "mobile",
                                          "priority": "2", "images_mobile": upload("c.png")})
        first, second = send_with_image(), send_with_image()
        self.assertEqual((first.status_code, second.status_code), (303, 303))
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(first["Location"].split("?")[0], second["Location"].split("?")[0])

    def test_other_content_under_the_same_form_is_a_conflict_that_keeps_the_form(self):
        self.assertEqual(self.send().status_code, 303)
        response = self.send(note="Otra cosa.")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(Ticket.objects.count(), 1)
        # Same id: going back to the first content is still the same ticket.
        self.assertContains(response, self.client_id, status_code=409)
        self.assertEqual(self.send().status_code, 303)
        self.assertEqual(Ticket.objects.count(), 1)

    def test_a_form_without_its_id_creates_nothing(self):
        for _ in range(2):
            response = self.send(client_id="")
            self.assertEqual(response.status_code, 400)
            self.assertContains(response, 'name="client_id" value="', status_code=400)
        self.assertFalse(Ticket.objects.exists())

    def test_a_decoder_limit_is_a_form_error_naming_the_file(self):
        # An 8×8 PNG whose text chunk unpacks to more than Pillow allows.
        buffer = BytesIO()
        Image.new("RGB", (8, 8)).save(buffer, "PNG")
        data = buffer.getvalue()
        body = b"Comment\x00\x00" + zlib.compress(b"\x00" * (2 * 1024 * 1024))
        chunk = struct.pack(">I", len(body)) + b"zTXt" + body + struct.pack(">I", zlib.crc32(b"zTXt" + body))
        bomb = data[:33] + chunk + data[33:]
        response = self.client.post(NEW, {"client_id": self.client_id, "note": "x", "device": "desktop",
                                          "priority": "2", "images_desktop": upload("texto.png", bomb)})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "texto.png", status_code=400)
        self.assertFalse(Ticket.objects.exists())

    def test_the_page_is_kept_when_it_is_on_this_site(self):
        self.assertEqual(self.send(page="/orders/12/?tab=pagos").status_code, 303)
        ticket = Ticket.objects.get()
        # Stored like the bar's: masked for emails and phones, otherwise as written.
        self.assertEqual(ticket.trigger_path, "/orders/12/?tab=pagos")
        self.assertEqual(ticket.trigger_url, "http://testserver/orders/12/?tab=pagos")
        self.assertEqual(ticket.url_template, "/orders/12/")
        self.assertEqual(ticket.visited_urls, ["/orders/12/?tab=pagos"])
        self.assertContains(self.client.get(f"/__ticketshot/panel/{ticket.key}/"), 'href="/orders/12/?tab=pagos"')


class PageTests(TicketShotTestCase):
    def check(self, value, secure=False):
        request = RequestFactory().get("/", secure=secure)
        return submission.page(value, request)

    def test_a_local_path_or_a_url_of_this_origin(self):
        self.assertEqual(self.check("/orders/"), "http://testserver/orders/")
        self.assertEqual(self.check("http://testserver/orders/"), "http://testserver/orders/")
        self.assertEqual(self.check("http://testserver:80/orders/"), "http://testserver/orders/")
        self.assertEqual(self.check("https://testserver:443/a/", secure=True), "https://testserver/a/")
        self.assertEqual(self.check("  "), "")

    def test_anything_else_is_refused(self):
        refused = ["orders", "//testserver/orders/", "/\\testserver/", "javascript:alert(1)",
                   "ftp://testserver/", "http://otro.example/orders/", "http://user@testserver/",
                   "http://testserver:8080/", "http://testserver:puerto/", "http://testserver:0/orders/"]
        for value in refused:
            with self.assertRaises(ValidationError, msg=value):
                self.check(value)
        # The panel on https: an http address would open on another origin.
        with self.assertRaises(ValidationError):
            self.check("http://testserver/orders/", secure=True)


class EmptyTicketViewsTests(TicketShotTestCase):
    def test_the_queue_without_page_or_images(self):
        self.client.force_login(make_user("revisora", perms=REVIEWER))
        self.client.post(NEW, {"client_id": str(uuid.uuid4()), "note": "Sin nada.", "device": "desktop",
                               "priority": "2"})
        Ticket.objects.update(status=states.Status.IN_REVIEW)
        queue = self.client.get("/__ticketshot/panel/queue/")
        self.assertEqual(queue.status_code, 200)
        self.assertNotContains(queue, 'data-mode="overlay"')
        self.assertNotContains(queue, "<iframe")

    def test_images_without_a_page_offer_no_comparison(self):
        self.client.force_login(make_user("revisora", perms=REVIEWER))
        self.client.post(NEW, {"client_id": str(uuid.uuid4()), "note": "Solo imagen.", "device": "desktop",
                               "priority": "2", "images_desktop": upload("a.png")})
        Ticket.objects.update(status=states.Status.IN_REVIEW)
        queue = self.client.get("/__ticketshot/panel/queue/")
        self.assertContains(queue, "/__ticketshot/images/")
        self.assertNotContains(queue, 'data-mode="overlay"')
        for path in ("/__ticketshot/panel/", "/__ticketshot/panel/?view=list"):
            self.assertEqual(self.client.get(path).status_code, 200)
