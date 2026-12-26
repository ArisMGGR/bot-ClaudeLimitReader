"""Tests for the token store, refresh serialization, and network error mapping."""

import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from clr import auth, config, usage  # noqa: E402
from clr.auth import AuthError, Tokens  # noqa: E402
from clr.usage import UsageError  # noqa: E402


class StoreTestCase(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "tokens.json"
        patchers = [
            mock.patch.object(auth, "TOKEN_PATH", self.path),
            mock.patch.object(auth, "ensure_app_dir", lambda: self.path.parent),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)

    def store(self, **overrides):
        data = {"access_token": "old-access", "refresh_token": "old-refresh",
                "expires_at": 0, **overrides}
        self.path.write_text(json.dumps(data), encoding="utf-8")


class LoadTokensTest(StoreTestCase):
    def test_corrupt_files_are_auth_errors(self):
        for label, raw in (
            ("not json", b"{nope"),
            ("a list", b"[1, 2]"),
            ("null", b"null"),
            ("bad expiry", b'{"access_token": "a", "refresh_token": "r", "expires_at": "soon"}'),
            ("bad utf-8", b"\xff\xfe\x00"),
            # Numbers, but no date `status` can show.
            ("huge expiry", b'{"access_token": "a", "refresh_token": "r", "expires_at": 1e20}'),
            ("infinite expiry", b'{"access_token": "a", "refresh_token": "r", "expires_at": Infinity}'),
            ("nan expiry", b'{"access_token": "a", "refresh_token": "r", "expires_at": NaN}'),
        ):
            with self.subTest(label):
                self.path.write_bytes(raw)
                with self.assertRaises(AuthError):
                    auth.load_tokens()

    def test_unreadable_file_is_an_auth_error(self):
        """A tokens.json that cannot be opened is not a traceback."""
        self.path.mkdir()  # opening a directory fails on every platform
        with self.assertRaises(AuthError) as ctx:
            auth.load_tokens()
        self.assertIn("cannot read", str(ctx.exception))

    def test_unwritable_store_is_an_auth_error(self):
        """A token file that cannot be written is an Error line, not a traceback."""
        blocker = self.path.parent / "not-a-dir"
        blocker.write_text("a file where the app dir should be", encoding="utf-8")
        app = blocker / "clr"
        # The real ensure_app_dir, which fails first when the app dir cannot be made.
        with mock.patch.object(auth, "ensure_app_dir", config.ensure_app_dir), \
             mock.patch.object(config, "APP_DIR", app), \
             mock.patch.object(auth, "TOKEN_PATH", app / "tokens.json"):
            with self.assertRaises(AuthError) as ctx:
                auth.save_tokens(Tokens("a", "r", time.time() + 3600))
        self.assertIn("cannot write", str(ctx.exception))
        self.assertIn("login", str(ctx.exception))

    def test_save_leaves_no_temp_files(self):
        auth.save_tokens(Tokens("a", "r", time.time() + 3600))
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["tokens.json"])

    def test_save_is_owner_only(self):
        if sys.platform == "win32":
            self.skipTest("POSIX permission bits only")
        auth.save_tokens(Tokens("a", "r", time.time() + 3600))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)


class ImportLocalCredentialsTest(unittest.TestCase):
    def test_unexpected_shapes_are_auth_errors(self):
        """Claude Code's file is not ours; a field of the wrong type is an Error line."""
        for label, data in (
            ("oauth block a string", {"claudeAiOauth": "x"}),
            ("expiry not a number", {"claudeAiOauth": {"refreshToken": "r", "expiresAt": "soon"}}),
            ("scopes not strings", {"claudeAiOauth": {"refreshToken": "r", "scopes": [1]}}),
        ):
            with self.subTest(label):
                path = Path(tempfile.mkdtemp()) / ".credentials.json"
                path.write_text(json.dumps(data), encoding="utf-8")
                with mock.patch.object(auth, "refresh_tokens") as refresh:
                    with self.assertRaises(AuthError):
                        auth.import_local_credentials(path)
                refresh.assert_not_called()


class RefreshSerializationTest(StoreTestCase):
    """Two threads with an expired token must spend the refresh token once."""

    def test_concurrent_refreshes_hit_the_server_once(self):
        self.store()
        calls = []

        def post(url, payload, timeout=30):
            calls.append(payload["refresh_token"])
            time.sleep(0.05)  # widen the race window
            n = len(calls)
            return 200, {"access_token": f"new-access-{n}", "refresh_token": f"new-refresh-{n}",
                         "expires_in": 3600}

        results = []
        with mock.patch.object(auth, "_post", post):
            threads = [threading.Thread(target=lambda: results.append(auth.get_access_token()))
                       for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(calls, ["old-refresh"])
        self.assertEqual(results, ["new-access-1"] * 4)

    def test_force_refresh_reuses_a_token_another_thread_minted(self):
        self.store(access_token="fresh-from-elsewhere", expires_at=time.time() + 3600)
        with mock.patch.object(auth, "_post") as post:
            tokens = auth.force_refresh("the-rejected-one")
        post.assert_not_called()
        self.assertEqual(tokens.access_token, "fresh-from-elsewhere")

    def test_force_refresh_refreshes_the_rejected_token(self):
        self.store(access_token="rejected", expires_at=time.time() + 3600)
        reply = (200, {"access_token": "new", "expires_in": 3600})
        with mock.patch.object(auth, "_post", return_value=reply) as post:
            tokens = auth.force_refresh("rejected")
        post.assert_called_once()
        self.assertEqual(tokens.access_token, "new")

    def test_a_reply_without_them_keeps_the_refresh_token_and_account(self):
        """What the refresh reply leaves out is carried over, returned and stored."""
        self.store(account_email="owner@example.com")
        reply = (200, {"access_token": "new", "expires_in": 3600})
        with mock.patch.object(auth, "_post", return_value=reply):
            fresh = auth.get_access_token() and auth.load_tokens()
        self.assertEqual(fresh.access_token, "new")
        self.assertEqual(fresh.refresh_token, "old-refresh")
        self.assertEqual(fresh.account_email, "owner@example.com")


class FinishLoginTest(unittest.TestCase):
    def test_a_mismatched_state_is_refused_before_the_exchange(self):
        """A code from another login attempt never reaches the token endpoint."""
        pending = auth.start_login()
        with mock.patch.object(auth, "_post") as post:
            with self.assertRaises(AuthError) as ctx:
                auth.finish_login(pending, "the-code#not-this-state")
        post.assert_not_called()
        self.assertIn("state", str(ctx.exception))

    def test_the_matching_state_is_exchanged(self):
        pending = auth.start_login()
        reply = (200, {"access_token": "a", "refresh_token": "r", "expires_in": 3600})
        with mock.patch.object(auth, "_post", return_value=reply) as post:
            tokens = auth.finish_login(pending, f"the-code#{pending.state}")
        self.assertEqual(post.call_args.args[1]["code"], "the-code")
        self.assertEqual(tokens.access_token, "a")

    def test_an_unreadable_expiry_is_an_auth_error(self):
        """The token endpoint's expires_in is not ours to trust; no traceback."""
        pending = auth.start_login()
        for value in ("soon", None, [1], float("inf"), float("-inf"), float("nan"), 1e20, -1e20):
            with self.subTest(value=value):
                reply = (200, {"access_token": "a", "expires_in": value})
                with mock.patch.object(auth, "_post", return_value=reply):
                    with self.assertRaises(AuthError) as ctx:
                        auth.finish_login(pending, "the-code")
                self.assertIn("expires_in", str(ctx.exception))


class NetworkErrorTest(unittest.TestCase):
    """Network failures surface as the domain errors callers handle."""

    def test_token_endpoint_unreachable(self):
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
            with self.assertRaises(AuthError):
                auth._post("https://example.invalid/token", {})

    def test_token_endpoint_timeout(self):
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(AuthError):
                auth._post("https://example.invalid/token", {})

    def test_usage_endpoint_unreachable_or_slow(self):
        for error in (urllib.error.URLError("refused"), TimeoutError("timed out")):
            with self.subTest(type(error).__name__):
                with mock.patch("urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(UsageError):
                        usage._get("https://example.invalid/usage", "token")

    def test_usage_endpoint_returns_html(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b"<html>proxy login</html>"
        with mock.patch("urllib.request.urlopen", return_value=response):
            with self.assertRaises(UsageError):
                usage._get("https://example.invalid/usage", "token")

    def test_a_token_error_body_that_is_not_an_object_is_an_auth_error(self):
        """A JSON list or string from the token endpoint is reported, not a traceback."""
        pending = auth.start_login()
        for raw in (b'["bad"]', b'"bad"'):
            with self.subTest(raw):
                error = urllib.error.HTTPError(
                    "https://example.invalid", 400, "", {}, io.BytesIO(raw)
                )
                with mock.patch("urllib.request.urlopen", side_effect=error):
                    with self.assertRaises(AuthError) as ctx:
                        auth.finish_login(pending, "the-code")
                self.assertIn("HTTP 400", str(ctx.exception))

    def test_a_usage_body_that_is_not_an_object_is_a_usage_error(self):
        """A JSON list from the usage endpoint, on success or error, is reported, not a traceback."""
        ok = mock.MagicMock()
        ok.__enter__.return_value = ok
        ok.status = 200
        ok.read.return_value = b"[1, 2]"
        for label, patch in (
            ("200", dict(return_value=ok)),
            ("502", dict(side_effect=urllib.error.HTTPError(
                "https://example.invalid", 502, "", {}, io.BytesIO(b'["x"]')))),
        ):
            with self.subTest(label), \
                 mock.patch("urllib.request.urlopen", **patch), \
                 mock.patch.object(usage, "get_access_token", return_value="token"), \
                 mock.patch.object(usage, "load_tokens", return_value=None):
                with self.assertRaises(UsageError):
                    usage.fetch_usage()

    def test_a_truncated_body_is_a_domain_error(self):
        """IncompleteRead is an HTTPException, not an OSError."""
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.side_effect = http.client.IncompleteRead(b'{"five_', 100)
        for label, call, error in (
            ("usage", lambda: usage._get("https://example.invalid/usage", "token"), UsageError),
            ("token", lambda: auth._post("https://example.invalid/token", {}), AuthError),
        ):
            with self.subTest(label):
                with mock.patch("urllib.request.urlopen", return_value=response):
                    with self.assertRaises(error):
                        call()

    def test_an_unreadable_error_body_keeps_its_status(self):
        """The body of a 401 or 5xx can be cut off too; its status must survive."""

        def unreadable(exc):
            class Body(io.BytesIO):
                def read(self, *args):
                    raise exc

            return Body()

        for exc in (http.client.IncompleteRead(b"x", 5), ConnectionResetError("reset")):
            for code in (401, 502):
                for label, call in (
                    ("usage", lambda: usage._get("https://example.invalid/usage", "token")),
                    ("token", lambda: auth._post("https://example.invalid/token", {})),
                ):
                    with self.subTest(label, error=type(exc).__name__, code=code):
                        error = urllib.error.HTTPError(
                            "https://example.invalid", code, "", {}, unreadable(exc)
                        )
                        with mock.patch("urllib.request.urlopen", side_effect=error):
                            status, body = call()
                        self.assertEqual(status, code)
                        self.assertIn("could not be read", str(body))

    def test_a_401_refreshes_once_and_retries(self):
        """fetch_usage itself: a rejected token is refreshed, then the request repeated."""
        replies = [(401, {"error": "HTTP 401; the body could not be read: x"}),
                   (200, {"limits": []})]
        with mock.patch.object(usage, "get_access_token", return_value="rejected"), \
             mock.patch.object(usage, "force_refresh",
                               return_value=Tokens("fresh", "r", time.time() + 3600)) as refresh, \
             mock.patch.object(usage, "_get", side_effect=replies) as get, \
             mock.patch.object(usage, "load_tokens", return_value=None):
            report = usage.fetch_usage()
        refresh.assert_called_once_with("rejected")
        self.assertEqual([c.args[1] for c in get.call_args_list], ["rejected", "fresh"])
        self.assertEqual(report.windows, [])


if __name__ == "__main__":
    unittest.main()
