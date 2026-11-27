import base64
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from server.CampusDigest.weread_admin import WeReadAdmin


class WeReadAdminTests(unittest.TestCase):
    def test_online_session_can_start_a_scan_and_reopen_the_same_code(self):
        encoded = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
        scan = {"state": "idle"}
        start_login = Mock(side_effect=lambda name: scan.update(state="waiting_scan", qr_png_base64=encoded))
        admin = WeReadAdmin(lambda: [("campus", Path("accounts/campus.txt"))],
                            None, None, lambda: scan, start_login)

        with patch.object(admin, "_session", return_value="online"):
            common = {"session": "online", "collection_interval_seconds": 60,
                      "collection_accounts_per_round": 2, "collection_request_gap_seconds": 5}
            self.assertEqual(admin.status(), {**common, "phase": "idle"})
            pending = {**common, "phase": "waiting_scan", "qr_png_base64": encoded}
            self.assertEqual(admin.start(), pending)
            self.assertEqual(admin.start(), pending)
            self.assertEqual(admin.status(), {**common, "phase": "waiting_scan"})
            start_login.assert_called_once_with("campus")

            scan["state"] = "scanned"
            self.assertEqual(admin.start(), {**common, "phase": "scanned"})
            start_login.assert_called_once_with("campus")

    def test_preparation_and_scan_expire_separately_and_allow_a_new_attempt(self):
        elapsed = "2000-01-01T00:00:00+00:00"
        encoded = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode()
        scan = {"state": "waiting_scan", "expires_at": elapsed}
        def start_new(_):
            scan.clear()
            scan.update(state="waiting_scan", qr_png_base64=encoded)
        start = Mock(side_effect=start_new)
        admin = WeReadAdmin(lambda: [], None, None, lambda: scan, start)

        for image, reason in (("", "qr_timeout"), (encoded, "qr_expired")):
            with self.subTest(reason=reason):
                scan["qr_png_base64"] = image
                result = admin.status(include_qr=True)
                self.assertEqual((result["phase"], result["reason"]), ("failed", reason))
                self.assertNotIn("qr_png_base64", result)
                self.assertNotIn("reason", admin.status())
        self.assertEqual(admin.start()["qr_png_base64"], encoded)
        self.assertEqual(admin.start()["qr_png_base64"], encoded)
        start.assert_called_once_with("")
