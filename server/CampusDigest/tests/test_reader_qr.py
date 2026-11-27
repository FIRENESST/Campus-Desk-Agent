import base64
import struct
import unittest
from importlib.util import find_spec

from server.CampusDigest.reader_session import HOME, _login_frames, _read_scan


@unittest.skipUnless(find_spec("playwright"), "requires the digest browser runtime")
class ReaderQRTests(unittest.TestCase):
    def test_skips_transparent_duplicates_and_reads_original_pixels(self):
        from playwright.sync_api import Error, sync_playwright

        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(channel="msedge", headless=True)
            except Error as error:
                if "not found" in str(error).lower() or "doesn't exist" in str(error).lower():
                    self.skipTest("Microsoft Edge is not installed")
                raise
            try:
                page = browser.new_page()
                page.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<body></body>"))
                page.goto(HOME)
                page.evaluate("""() => {
                    for (const [width, opacity] of [[128, 0], [171, 1]]) {
                        const canvas = document.createElement('canvas');
                        canvas.width = canvas.height = width;
                        canvas.getContext('2d').fillRect(0, 0, width, width);
                        const panel = document.createElement('div');
                        panel.style.opacity = opacity;
                        const img = new Image();
                        img.className = 'wr_login_modal_qr_img';
                        img.style.width = '40px';
                        img.src = canvas.toDataURL();
                        panel.append(img);
                        document.body.append(panel);
                    }
                    return Promise.all([...document.images].map(img => img.decode()));
                }""")
                frames = list(_login_frames(page.context))
                image = _read_scan(frames, "")
                self.assertIsNotNone(image)
                raw = base64.b64decode(image["png"], validate=True)
                self.assertEqual(struct.unpack(">II", raw[16:24]), (171, 171))
                self.assertEqual(_read_scan(frames, image["src"]), {"src": image["src"]})
                page.locator("div").last.evaluate("el => el.style.opacity = 0")
                self.assertIsNone(_read_scan(frames, image["src"]))
            finally:
                browser.close()
