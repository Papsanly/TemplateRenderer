import base64
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import qrcode
from fastapi.testclient import TestClient

import renderer.convert
import server
from renderer.config import TEMPLATE_PATH
from renderer.template import env, get_context_keys, render_template
from scripts.switch_theme import TEMPLATE_FILES, comment_christmas_block, uncomment_christmas_block
from server import (
    MESSAGE_MAX_LENGTH,
    back_cover_a4_path,
    build_activation_url,
    clean_message,
    generate_qr_code,
    get_template_name,
    get_template_params,
)

FRONT_TEMPLATES = ("wefly_certificate.html", "wefly_certificate_a4.html")
ALL_TEMPLATES = FRONT_TEMPLATES + ("wefly_back.html", "wefly_back_a4.html")


def render_front(template, simulator, is_birthday=False, code="PDLEDC"):
    params = get_template_params(simulator, "50", code, "2027-09-22", is_birthday)
    return render_template(template, params)


def read_template(template):
    with open(os.path.join(TEMPLATE_PATH, template), encoding="utf-8") as f:
        return f.read()


def body_of(html):
    """The markup after the stylesheet, minus the QR data URI (random-looking base64)."""
    return re.sub(r'src="data:[^"]+"', 'src=""', html.split("</style>")[1])


def qr_modules_from_data_uri(data_uri):
    """Rebuild the module matrix from the SVG the server puts in the template."""
    prefix = "data:image/svg+xml;base64,"
    assert data_uri.startswith(prefix)
    svg = base64.b64decode(data_uri[len(prefix):]).decode()
    size = int(re.search(r'viewBox="0 0 (\d+) \1"', svg).group(1))
    matrix = [[False] * size for _ in range(size)]
    for x, y, width in re.findall(r"M(\d+) (\d+)h(\d+)v1h-\d+z", svg):
        for column in range(int(x), int(x) + int(width)):
            matrix[int(y)][column] = True
    return matrix


class ActivationQrTests(unittest.TestCase):
    def test_link_opens_the_activation_page_for_this_code(self):
        self.assertEqual(build_activation_url("PDLEDC"), "https://wefly.aero/activate/PDLEDC")
        self.assertEqual(build_activation_url(" WF-7K2M-9Q "), "https://wefly.aero/activate/WF-7K2M-9Q")

    def test_link_escapes_characters_that_would_break_the_url(self):
        self.assertEqual(build_activation_url("A B/C?D#E"), "https://wefly.aero/activate/A%20B%2FC%3FD%23E")

    def test_qr_image_encodes_that_link_with_a_quiet_zone(self):
        for code in ("PDLEDC", "WF-7K2M-9Q", "GROUPON-ABCD-1234-XY"):
            with self.subTest(code=code):
                expected = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=4)
                expected.add_data(f"https://wefly.aero/activate/{code}")
                expected.make(fit=True)
                matrix = qr_modules_from_data_uri(generate_qr_code(code))
                self.assertEqual(matrix, expected.get_matrix())
                # Four light modules on every side, so the code scans on any background.
                self.assertFalse(any(any(row) for row in matrix[:4] + matrix[-4:]))
                self.assertFalse(any(any(row[:4]) or any(row[-4:]) for row in matrix))

    def test_each_code_gets_its_own_qr_in_the_rendered_card(self):
        for template in FRONT_TEMPLATES:
            with self.subTest(template=template):
                first = render_front(template, "boeing737", code="AAAAAA")
                second = render_front(template, "boeing737", code="BBBBBB")
                self.assertIn(generate_qr_code("AAAAAA"), first)
                self.assertIn(generate_qr_code("BBBBBB"), second)
                self.assertNotIn(generate_qr_code("AAAAAA"), second)


class GiftCardTemplateTests(unittest.TestCase):
    def test_one_template_per_format(self):
        self.assertEqual(get_template_name(a4=True), "wefly_certificate_a4.html")
        self.assertEqual(get_template_name(a4=False), "wefly_certificate.html")

    def test_flight_simulators_get_the_boarding_pass(self):
        for simulator, gate in [("boeing737", "Boeing 737 MAX"), ("Boeing 737 MAX", "Boeing 737 MAX"),
                                ("airbus320", "Airbus A320"), ("Airbus A320", "Airbus A320")]:
            for template in FRONT_TEMPLATES:
                with self.subTest(simulator=simulator, template=template):
                    html = body_of(render_front(template, simulator))
                    self.assertIn("BOARDING PASS", html)
                    self.assertIn("FLIGHT DURATION", html)
                    self.assertIn(f'<span class="pass__value">{gate}</span>', html)
                    self.assertNotIn("RACE", html)
                    self.assertNotIn("f1", html)

    def test_a4_hero_names_the_simulator_that_was_bought(self):
        self.assertIn("only motion-powered Boeing 737 MAX simulator", render_front("wefly_certificate_a4.html", "boeing737"))
        html = render_front("wefly_certificate_a4.html", "Airbus A320")
        self.assertIn("only motion-powered Airbus A320 simulator", html)
        self.assertNotIn("Boeing", html)

    def test_formula_1_gets_the_race_pass_however_the_simulator_is_named(self):
        for simulator in ("formula1", "Formula 1", "FORMULA1"):
            for template in FRONT_TEMPLATES:
                with self.subTest(simulator=simulator, template=template):
                    html = body_of(render_front(template, simulator))
                    self.assertIn("RACE PASS", html)
                    self.assertIn("RACE DURATION", html)
                    self.assertIn("images/f1-outline-white.svg", html)
                    self.assertNotIn("BOARDING PASS", html)
                    self.assertNotIn("plane-outline", html)
        html = body_of(render_front("wefly_certificate_a4.html", "formula1"))
        self.assertIn("images/gift/hero-f1.jpg", html)
        self.assertIn("Who can race", html)
        self.assertNotIn("cockpit", html)

    def test_birthday_greeting_only_when_asked(self):
        for template in FRONT_TEMPLATES:
            with self.subTest(template=template):
                self.assertIn("Happy Birthday!", body_of(render_front(template, "boeing737", is_birthday=True)))
                self.assertNotIn("pass__greeting", body_of(render_front(template, "boeing737")))

    def test_long_codes_step_down_in_size(self):
        for code, css_class in [("PDLEDC", 'class="pass__code"'), ("WF-7K2M-9Q", 'class="pass__code"'),
                                ("ELEVENCHARS", "pass__code--long"), ("GROUPON-ABCD-1234-XY", "pass__code--xlong"),
                                ("A-VERY-LONG-PARTNER-VOUCHER-CODE", "pass__code--xxlong")]:
            with self.subTest(code=code):
                self.assertIn(f"{css_class}", render_front("wefly_certificate_a4.html", "boeing737", code=code))

    def test_cli_and_bot_still_see_the_card_fields(self):
        for template in FRONT_TEMPLATES:
            with self.subTest(template=template):
                keys = {key.name for key in get_context_keys(template)}
                self.assertEqual(keys, {"code", "qr_code", "gate", "duration", "seat_class", "expiration"})

    def test_back_page_rules_match_the_simulator(self):
        flight = render_template("wefly_back_a4.html", {})
        self.assertIn("FLIGHT SIMULATORS", flight)
        self.assertIn("Shared cockpit", flight)
        self.assertEqual(flight, render_template("wefly_back_a4.html", {"gate": "Boeing 737 MAX"}))
        racing = render_template("wefly_back_a4.html", {"gate": "Formula 1"})
        self.assertIn("FORMULA 1 SIMULATOR", racing)
        self.assertIn("Minimum height: 4 ft 0 in", racing)
        self.assertNotIn("flight", body_of(racing).lower())
        self.assertNotEqual(back_cover_a4_path("formula1"), back_cover_a4_path("boeing737"))
        self.assertEqual(back_cover_a4_path(None), back_cover_a4_path("Airbus A320"))

    def test_every_file_a_template_points_at_exists(self):
        """A missing photo, icon or font would only show up as a hole in the printed card."""
        for template in ALL_TEMPLATES:
            for simulator in ("boeing737", "formula1"):
                params = get_template_params(simulator, "50", "PDLEDC", "2027-09-22", True)
                html = uncomment_christmas_block(read_template(template))
                html = env.from_string(html).render(params)
                refs = set(re.findall(r'src="((?:images|fonts)/[^"]+)"', html))
                refs |= set(re.findall(r"url\('((?:images|fonts)/[^']+)'\)", html))
                self.assertTrue(refs, template)
                for ref in refs:
                    with self.subTest(template=template, simulator=simulator, ref=ref):
                        self.assertTrue(os.path.isfile(os.path.join(TEMPLATE_PATH, ref)), ref)


class GiftMessageTests(unittest.TestCase):
    """The buyer can have a few words printed under the boarding pass of the A4 card."""

    def render(self, message, simulator="boeing737"):
        params = get_template_params(simulator, "50", "PDLEDC", "2027-09-22", False, message)
        return body_of(render_template("wefly_certificate_a4.html", params))

    def test_message_is_printed_under_its_label(self):
        for simulator in ("boeing737", "formula1"):
            with self.subTest(simulator=simulator):
                html = self.render("Merry Christmas, Dad! Dream big.", simulator)
                self.assertIn("A MESSAGE FOR YOU", html)
                self.assertIn('<p class="note__text">Merry Christmas, Dad! Dream big.</p>', html)
                self.assertIn('class="page page--note"', html)

    def test_card_without_a_message_is_the_card_as_it_was(self):
        for message in (None, "", "   \n "):
            with self.subTest(message=message):
                html = self.render(message)
                self.assertNotIn("note", html)
                self.assertIn('<div class="page">', html)

    def test_message_becomes_one_paragraph_of_limited_length(self):
        self.assertEqual(clean_message("  Happy\r\nbirthday,\t\tDad!\x00\x1b  "), "Happy birthday, Dad!")
        self.assertEqual(clean_message("Feliz cumpleaños ❤️🎄"), "Feliz cumpleaños ❤️🎄")
        self.assertEqual(len(clean_message("x" * 500)), MESSAGE_MAX_LENGTH)
        self.assertEqual(clean_message("word " * 100), ("word " * 100)[:MESSAGE_MAX_LENGTH].rstrip())

    def test_long_message_steps_down_in_size(self):
        self.assertNotIn("note--long", self.render("x" * 110))
        self.assertIn("note--long", self.render("x" * 111))

    def test_nothing_a_buyer_types_is_read_as_markup(self):
        # The renderer is reachable from the internet and Chrome opens the page from disk, so
        # every value from the query string must print as text, the message included.
        html = self.render('<img src=x onerror=alert(1)> & "quotes" {{ code }}')
        self.assertIn("&lt;img src=x onerror=alert(1)&gt; &amp; &#34;quotes&#34; {{ code }}", html)
        self.assertNotIn("<img src=x", html)
        params = get_template_params("<script>alert(1)</script>", "50", "<b>X</b>", "<i>never</i>", False)
        for template in FRONT_TEMPLATES:
            with self.subTest(template=template):
                html = body_of(render_template(template, params))
                for markup in ("<script>alert(1)", "<b>X</b>", "<i>never</i>"):
                    self.assertNotIn(markup, html)
                self.assertIn("&lt;b&gt;X&lt;/b&gt;", html)


class ChristmasThemeTests(unittest.TestCase):
    def test_switch_script_covers_the_templates_in_use(self):
        self.assertEqual(sorted(TEMPLATE_FILES), sorted(FRONT_TEMPLATES))

    def test_greeting_turns_on_and_back_off(self):
        for template in TEMPLATE_FILES:
            with self.subTest(template=template):
                source = read_template(template)
                self.assertEqual(comment_christmas_block(source), source, "theme should ship switched off")
                festive = uncomment_christmas_block(source)
                self.assertNotEqual(festive, source)
                self.assertEqual(comment_christmas_block(festive), source)

                params = get_template_params("boeing737", "50", "PDLEDC", "2027-09-22", False)
                self.assertIn("Merry Christmas", env.from_string(festive).render(params))
                self.assertNotIn("Merry Christmas", env.from_string(source).render(params))
                birthday = dict(params, is_birthday=True)
                self.assertIn("Happy Birthday!", env.from_string(festive).render(birthday))
                self.assertNotIn("Merry Christmas", env.from_string(festive).render(birthday))


class OverlappingRequestTests(unittest.TestCase):
    """Chrome renders every gift card into files, and two buyers can order in the same second.

    The requests used to share temp.html, front.pdf and out.pdf, with a clean-up after each
    response: the second download came back cut short, or carried the first buyer's code.
    Chrome is replaced here by a stand-in that writes the gift code it was asked to print.
    """

    ENDPOINTS = [("/a4", "+back"), ("/a4-single", ""), ("/", ""), ("/png", "")]

    def setUp(self):
        self.output = tempfile.TemporaryDirectory()
        self.addCleanup(self.output.cleanup)
        back_cover = os.path.join(self.output.name, "back_cover_a4.pdf")
        with open(back_cover, "wb") as f:
            f.write(b"back")
        self.during_render = None
        self.chrome_fails = False

        def chrome(command):
            out_file, html_file = re.search(r'--(?:print-to-pdf|screenshot)="([^"]+)" "([^"]+)"$', command).groups()
            if self.chrome_fails:
                raise subprocess.CalledProcessError(1, command)
            with open(html_file, encoding="utf-8") as f:
                code = re.search(r'class="pass__code[^"]*">([^<]+)<', f.read()).group(1)
            with open(out_file, "wb") as f:
                f.write(code.encode())
            # The moment another buyer's request lands: this one is rendered but not yet sent.
            interruption, self.during_render = self.during_render, None
            if interruption:
                interruption()

        def merge(front_pdf, back_pdf, output_pdf):
            with open(front_pdf, "rb") as front, open(back_pdf, "rb") as back, open(output_pdf, "wb") as out:
                out.write(front.read() + b"+" + back.read())

        for target, value in [("renderer.convert.run_chrome", chrome), ("renderer.convert.CHROME_PATH", sys.executable),
                              ("renderer.convert.OUTPUT_PATH", self.output.name), ("server.OUTPUT_PATH", self.output.name),
                              ("server.merge_pdfs", merge), ("server.get_back_cover_a4", lambda simulator=None: back_cover)]:
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.files_before = self.files_on_disk()

    def files_on_disk(self):
        return sorted(os.listdir(self.output.name)), sorted(os.listdir(TEMPLATE_PATH))

    def request(self, path, code, simulator="Boeing 737 MAX", **client_options):
        # No `with`: the startup hook renders the back covers and needs a real Chrome.
        client = TestClient(server.app, **client_options)
        return client.get(path, params={"simulator": simulator, "duration": "50", "code": code})

    def test_each_request_gets_its_own_gift_card(self):
        for path, back in self.ENDPOINTS:
            for simulator in ("Boeing 737 MAX", "formula1"):
                with self.subTest(path=path, simulator=simulator):
                    second = []
                    self.during_render = lambda: second.append(self.request(path, "SECOND", simulator))
                    first = self.request(path, "FIRST", simulator)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(first.content.decode(), "FIRST" + back)
                    self.assertEqual(second[0].status_code, 200)
                    self.assertEqual(second[0].content.decode(), "SECOND" + back)
                    self.assertEqual(int(first.headers["content-length"]), len(first.content))

    def test_the_buyers_message_travels_from_the_request_to_the_page(self):
        pages = []
        stand_in = renderer.convert.run_chrome

        def chrome(command):
            with open(re.search(r'"([^"]+)"$', command).group(1), encoding="utf-8") as f:
                pages.append(f.read())
            stand_in(command)

        with mock.patch("renderer.convert.run_chrome", chrome):
            client = TestClient(server.app)
            for path in ("/a4", "/a4-single"):
                with self.subTest(path=path):
                    params = {"simulator": "Boeing 737 MAX", "duration": "50", "code": "FIRST",
                              "message": "Happy  birthday,\nDad!"}
                    self.assertEqual(client.get(path, params=params).status_code, 200)
                    self.assertIn('<p class="note__text">Happy birthday, Dad!</p>', pages.pop())
        self.assertEqual(self.files_on_disk(), self.files_before)

    def test_requests_one_after_another_all_succeed(self):
        for path, back in self.ENDPOINTS:
            for code in ("AAAAAA", "BBBBBB", "CCCCCC"):
                with self.subTest(path=path, code=code):
                    self.assertEqual(self.request(path, code).content.decode(), code + back)

    def test_download_keeps_its_name_and_type(self):
        for path, name, media_type in [("/a4", "WeFly-Gift-Card.pdf", "application/pdf"),
                                       ("/a4-single", "WeFly-Gift-Card.pdf", "application/pdf"),
                                       ("/", "WeFly-Gift-Card.pdf", "application/pdf"),
                                       ("/png", "WeFly-Gift-Card.png", "image/png")]:
            with self.subTest(path=path):
                response = self.request(path, "PDLEDC")
                self.assertEqual(response.headers["content-disposition"], f'attachment; filename="{name}"')
                self.assertEqual(response.headers["content-type"], media_type)

    def test_nothing_is_left_on_disk(self):
        for path, _ in self.ENDPOINTS:
            self.request(path, "PDLEDC")
        self.assertEqual(self.files_on_disk(), self.files_before)

    def test_failed_render_is_an_error_and_leaves_nothing_behind(self):
        self.chrome_fails = True
        for path, _ in self.ENDPOINTS:
            with self.subTest(path=path):
                self.assertEqual(self.request(path, "PDLEDC", raise_server_exceptions=False).status_code, 500)
        self.assertEqual(self.files_on_disk(), self.files_before)


if __name__ == "__main__":
    unittest.main()
