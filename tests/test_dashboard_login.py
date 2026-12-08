"""'Sign in to Amazon' from the dashboard: start, finish, remove (Amazon identity mocked)."""

import json
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_dashboard import COOKIE_AT, DashboardCase  # noqa: E402
from test_device import ACCESS, CODE, REFRESH, IdentityBackend  # noqa: E402
import immich_sync  # noqa: E402

MAPLANDING = f"https://www.amazon.de/ap/maplanding?openid.oa2.authorization_code={CODE}&openid.mode=id_res"


class LoginCase(DashboardCase):
    extra_env = {"AP_TLD": "de"}

    def setUp(self):
        super().setUp()
        self.backend = IdentityBackend()
        p = patch("immich_sync.urlopen", self.backend)
        p.start()
        self.addCleanup(p.stop)
        self.cookie = self.login()
        self.headers = {**self.cookie, "X-CSRF-Token": self.csrf_for(self.cookie),
                        "Origin": f"http://127.0.0.1:{self.port}"}

    def post(self, action, body=None, headers=None):
        status, _, data = self.request("POST", f"/api/amazon-login/{action}",
                                       headers if headers is not None else self.headers, body or {})
        return status, json.loads(data or b"{}")

    def device_file(self):
        return self.state / immich_sync.DEVICE_FILE_NAME

    def status(self):
        _, _, data = self.request("GET", "/api/status", self.cookie)
        return json.loads(data)["amazon_login"]


class TestSignIn(LoginCase):
    def test_full_sign_in(self):
        self.assertEqual(self.status()["active"], False)
        status, body = self.post("start")
        self.assertEqual(status, 200, body)
        query = parse_qs(urlsplit(body["url"]).query)
        self.assertTrue(body["url"].startswith("https://www.amazon.de/ap/signin?"))
        self.assertEqual(query["openid.return_to"], ["https://www.amazon.de/ap/maplanding"])
        self.assertEqual(body["marketplace"], "de")
        self.assertNotIn("code_verifier", body)
        self.assertTrue(self.status()["pending"])

        status, body = self.post("finish", {"address": MAPLANDING})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["device_name"], "Tobias' Audible for iPhone")
        saved = json.loads(self.device_file().read_text())
        self.assertEqual(saved["refresh_token"], REFRESH)
        self.assertEqual(oct(self.device_file().stat().st_mode & 0o777), "0o600")
        st = self.status()
        self.assertEqual((st["active"], st["valid"], st["pending"]), (True, True, False))
        self.assertEqual(st["device_name"], "Tobias' Audible for iPhone")
        # the code and the verifier were used for the registration
        self.assertEqual(self.backend.register_body["auth_data"]["authorization_code"], CODE)

    def test_no_token_or_code_in_any_response(self):
        self.post("start")
        _, body = self.post("finish", {"address": MAPLANDING})
        everything = json.dumps(body)
        for path in ("/api/status", "/api/status?log=1", "/"):
            everything += self.request("GET", path, self.cookie)[2].decode()
        for secret in (REFRESH, ACCESS, CODE, COOKIE_AT, "code_verifier"):
            self.assertNotIn(secret, everything)

    def test_finish_without_start(self):
        status, body = self.post("finish", {"address": MAPLANDING})
        self.assertEqual(status, 400)
        self.assertIn("Start it again", body["error"])
        self.assertFalse(self.device_file().exists())

    def test_wrong_paste_keeps_the_sign_in_open(self):
        self.post("start")
        status, body = self.post("finish", {"address": "https://evil.example/?openid.oa2.authorization_code=x"})
        self.assertEqual(status, 400)
        self.assertTrue(self.status()["pending"])
        status, _ = self.post("finish", {"address": MAPLANDING})
        self.assertEqual(status, 200)

    def test_empty_or_huge_address(self):
        self.post("start")
        self.assertEqual(self.post("finish", {"address": "  "})[0], 400)
        self.assertEqual(self.post("finish", {"address": "x" * 9000})[0], 400)

    def test_expired_code_needs_a_new_start(self):
        self.backend.register_status = 400
        self.post("start")
        status, body = self.post("finish", {"address": MAPLANDING})
        self.assertEqual(status, 502)
        self.assertIn("Registration failed", body["error"])
        self.assertFalse(self.status()["pending"])
        self.assertFalse(self.device_file().exists())

    def test_amazon_photos_rejects_session(self):
        self.backend.drive_rejects = True
        self.post("start")
        status, body = self.post("finish", {"address": MAPLANDING})
        self.assertEqual(status, 502)
        self.assertIn("Nothing was saved", body["error"])
        self.assertEqual(self.backend.deregistered, [f"Bearer {ACCESS}"])
        self.assertFalse(self.device_file().exists())

    def test_sign_in_expires(self):
        self.post("start")
        self.app.amazon_login.pending["expires"] = 0
        status, body = self.post("finish", {"address": MAPLANDING})
        self.assertEqual(status, 400)
        self.assertIn("expired", body["error"])

    def test_remove(self):
        self.post("start")
        self.post("finish", {"address": MAPLANDING})
        status, body = self.post("remove")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"], "ok")
        self.assertFalse(self.device_file().exists())
        self.assertEqual(self.backend.deregistered, [f"Bearer {ACCESS}"])
        self.assertFalse(self.status()["active"])

    def test_one_step_at_a_time(self):
        self.app.amazon_login.busy.acquire()
        try:
            status, body = self.post("start")
        finally:
            self.app.amazon_login.busy.release()
        self.assertEqual(status, 409)


class TestSignInProtection(LoginCase):
    def test_needs_csrf_and_same_origin(self):
        no_token = {k: v for k, v in self.headers.items() if k != "X-CSRF-Token"}
        self.assertEqual(self.post("start", headers=no_token)[0], 403)
        cross = {**self.headers, "Origin": "https://evil.example"}
        self.assertEqual(self.post("start", headers=cross)[0], 403)
        self.assertEqual(self.post("start", headers={})[0], 401)

    def test_get_is_not_allowed(self):
        self.assertEqual(self.request("GET", "/api/amazon-login/start", self.cookie)[0], 405)

    def test_unknown_action(self):
        self.assertEqual(self.post("nope")[0], 404)


class TestSignInReadOnly(DashboardCase):
    password = None

    def test_disabled_without_password(self):
        status, _, data = self.request("POST", "/api/amazon-login/start", {}, {})
        self.assertEqual(status, 403)
        self.assertIn("DASHBOARD_PASSWORD", json.loads(data)["error"])
        _, _, data = self.request("GET", "/api/status")
        self.assertEqual(json.loads(data)["amazon_login"]["active"], False)
