"""The Password dialog in the account box, driven in headless Chrome against a live server."""

import json
import sys
import unicodedata
import unittest
from pathlib import Path

from django.test import Client, LiveServerTestCase

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

from browser import Browser, chrome_path  # noqa: E402

from hosted.tests.share_fixture import PASSWORD, ShareFixture  # noqa: E402
from hosted.tests.test_share_browser import wait_for  # noqa: E402

NEW_PASSWORD = "a new passphrase 42"
DIALOG = '[role="dialog"][aria-label="Change password"]'
SUCCESS_TOAST = "Password changed. Other devices are signed out."
MISMATCH = "The new passwords do not match"


def js_text(selector):
    return f"document.querySelector({json.dumps(selector)}).textContent"


def dialog_open(b):
    return b.js(f"!!document.querySelector({json.dumps(DIALOG)})")


def fill(b, current, new, repeat):
    b.type_into("#pw-current", current)
    b.type_into("#pw-new", new)
    b.type_into("#pw-repeat", repeat)


def track_fetch(b, delay_ms=0, fail=False):
    """Record every request the page makes in window.__calls as "METHOD /path".

    Requests to POST /api/auth/password can also be delayed, or made to fail with no response.
    """
    b.js(
        "(() => {"
        "  window.__calls = [];"
        "  const real = window.fetch.bind(window);"
        "  window.fetch = (url, opts = {}) => {"
        "    const method = (opts.method || 'GET').toUpperCase();"
        "    const path = String(url).replace(location.origin, '');"
        "    window.__calls.push(method + ' ' + path);"
        "    if (method === 'POST' && path === '/api/auth/password') {"
        f"      if ({json.dumps(fail)}) return Promise.reject(new TypeError('Failed to fetch'));"
        f"      if ({int(delay_ms)}) return new Promise((resolve) => setTimeout(() => resolve(real(url, opts)), {int(delay_ms)}));"
        "    }"
        "    return real(url, opts);"
        "  };"
        "  return true;"
        "})()"
    )


def password_calls(b):
    return b.js("window.__calls.filter((c) => c === 'POST /api/auth/password').length")


@unittest.skipUnless(chrome_path(), "Chrome is not installed")
class PasswordDialogTests(LiveServerTestCase):
    """Signed in through the real login page as alice, whose password is PASSWORD."""

    setUp_fixture = ShareFixture.setUp
    seed_alice = ShareFixture.seed_alice
    seed_bob = ShareFixture.seed_bob
    alice_rows = ShareFixture.alice_rows

    def setUp(self):
        self.setUp_fixture()

    def open(self, url, width=1280, height=900, mobile=False, ready=None):
        b = Browser(width, height, mobile=mobile)
        b.__enter__()
        self.addCleanup(b.__exit__, None, None, None)
        b.open(url, ready=ready)
        return b

    def sign_in(self, width=1280, height=900, mobile=False):
        b = self.open(f"{self.live_server_url}/login.html", width, height, mobile,
                      ready="!!document.querySelector('#signin-handle')")
        b.type_into("#signin-handle", "alice")
        b.type_into("#signin-password", PASSWORD)
        b.js("document.querySelector('#signin-form button[type=submit]').click(); 0")
        self.assertTrue(wait_for(b, "location.pathname === '/' && !!document.querySelector('#share-open')"))
        # The login page's own 401 probe is expected, so only what happens from here on counts.
        b.ws.events = [e for e in b.ws.events if e["method"] not in ("Runtime.consoleAPICalled", "Log.entryAdded")]
        return b

    def open_dialog(self, b):
        b.click("#password-open")
        self.assertTrue(wait_for(b, f"!!document.querySelector({json.dumps(DIALOG)})"))

    def alice_password_is(self, password):
        self.alice.refresh_from_db()
        return self.alice.check_password(password)

    def test_the_account_box_has_share_password_and_sign_out_in_that_order(self):
        b = self.sign_in()
        texts = b.js("[...document.querySelectorAll('#account button')].map((e) => e.textContent.trim())")
        self.assertEqual(texts, ["Share", "Password", "Sign out"])

    def test_the_dialog_opens_empty_and_focused(self):
        b = self.sign_in()
        track_fetch(b)
        self.open_dialog(b)
        fields = b.js(
            "['#pw-current', '#pw-new', '#pw-repeat'].map((s) => { const e = document.querySelector(s);"
            " return [e.type, e.autocomplete, e.value]; })"
        )
        self.assertEqual(fields, [["password", "current-password", ""], ["password", "new-password", ""],
                                  ["password", "new-password", ""]])
        self.assertEqual(b.js("document.activeElement.id"), "pw-current")
        self.assertEqual(b.js(js_text("#pw-error")), "")
        self.assertIn("10 to 256 characters", b.js(js_text(DIALOG)))
        self.assertEqual(password_calls(b), 0)

    def test_mismatched_new_passwords_send_nothing(self):
        b = self.sign_in()
        track_fetch(b)
        self.open_dialog(b)
        fill(b, PASSWORD, NEW_PASSWORD, NEW_PASSWORD + "x")
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"{js_text('#pw-error')} === {json.dumps(MISMATCH)}"))
        self.assertEqual(password_calls(b), 0)
        self.assertTrue(dialog_open(b))

    def test_a_wrong_current_password_keeps_the_dialog_and_changes_nothing(self):
        b = self.sign_in()
        self.open_dialog(b)
        fill(b, "not the password at all", NEW_PASSWORD, NEW_PASSWORD)
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"{js_text('#pw-error')} === 'current password is incorrect'"))
        self.assertTrue(dialog_open(b))
        self.assertEqual(
            b.js("['#pw-current', '#pw-new', '#pw-repeat'].map((s) => document.querySelector(s).value)"),
            ["not the password at all", NEW_PASSWORD, NEW_PASSWORD],
        )
        self.assertNotEqual(b.js(js_text("#toast")), SUCCESS_TOAST)
        self.assertTrue(self.alice_password_is(PASSWORD))

    def test_the_dialog_can_be_submitted_again_after_an_error(self):
        b = self.sign_in()
        track_fetch(b)
        self.open_dialog(b)
        fill(b, "not the password at all", NEW_PASSWORD, NEW_PASSWORD)
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"{js_text('#pw-error')} === 'current password is incorrect'"))
        fill(b, PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"!document.querySelector({json.dumps(DIALOG)})"))
        self.assertEqual(password_calls(b), 2)
        self.assertEqual(b.js(js_text("#toast")), SUCCESS_TOAST)
        self.assertTrue(self.alice_password_is(NEW_PASSWORD))

    def test_a_short_new_password_shows_the_servers_rule(self):
        b = self.sign_in()
        self.open_dialog(b)
        fill(b, PASSWORD, "short", "short")
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"{js_text('#pw-error')} === 'password must be at least 10 characters'"))
        self.assertTrue(dialog_open(b))
        self.assertTrue(self.alice_password_is(PASSWORD))

    def test_a_successful_change_closes_the_dialog_and_keeps_this_session(self):
        other = Client()
        other.force_login(self.alice)
        self.assertEqual(other.get("/api/auth/me").status_code, 200)
        b = self.sign_in()
        self.open_dialog(b)
        fill(b, PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"!document.querySelector({json.dumps(DIALOG)})"))
        self.assertEqual(b.js(js_text("#toast")), SUCCESS_TOAST)
        self.assertFalse(b.js("document.querySelector('#toast').classList.contains('error')"))
        self.assertTrue(self.alice_password_is(NEW_PASSWORD))
        self.assertFalse(self.alice_password_is(PASSWORD))
        self.assertEqual(b.js("fetch('/api/auth/me').then((r) => r.status)"), 200)
        self.assertEqual(other.get("/api/auth/me").status_code, 401)
        self.assertEqual(b.console_errors(), [])

    def test_the_password_is_sent_exactly_as_typed(self):
        odd = "  päss wörd 日本語 ✓  "
        b = self.sign_in()
        self.open_dialog(b)
        fill(b, PASSWORD, odd, odd)
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"!document.querySelector({json.dumps(DIALOG)})"))
        stored = unicodedata.normalize("NFC", odd)
        self.assertTrue(self.alice_password_is(stored))
        response = Client().post("/api/auth/login", data=json.dumps({"handle": "alice", "password": stored}),
                                 content_type="application/json")
        self.assertEqual(response.status_code, 200)

    def test_a_second_submit_while_the_request_is_running_sends_nothing(self):
        b = self.sign_in()
        track_fetch(b, delay_ms=600)
        self.open_dialog(b)
        fill(b, PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
        # A click, then a form submit as the Enter key would cause, both before the first request answers.
        b.js("document.querySelector('#pw-submit').click(); document.querySelector('#pw-current').form.requestSubmit(); 0")
        disabled = b.js(
            "['#pw-submit', '#pw-cancel', '#pw-current', '#pw-new', '#pw-repeat']"
            ".map((s) => document.querySelector(s).disabled)"
        )
        self.assertEqual(disabled, [True] * 5)
        self.assertTrue(wait_for(b, f"!document.querySelector({json.dumps(DIALOG)})"))
        self.assertEqual(password_calls(b), 1)
        self.assertTrue(self.alice_password_is(NEW_PASSWORD))

    def test_escape_and_cancel_close_the_dialog_and_reopening_starts_empty(self):
        b = self.sign_in()
        for how in ("escape", "cancel"):
            with self.subTest(how=how):
                self.open_dialog(b)
                fill(b, PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
                if how == "escape":
                    b.js("document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true})); 0")
                else:
                    b.click("#pw-cancel")
                self.assertTrue(wait_for(b, f"!document.querySelector({json.dumps(DIALOG)})"))
                self.assertEqual(b.js("document.querySelectorAll('input[type=password]').length"), 0)
                self.open_dialog(b)
                self.assertEqual(
                    b.js("['#pw-current', '#pw-new', '#pw-repeat'].map((s) => document.querySelector(s).value)"),
                    ["", "", ""],
                )
                b.click("#pw-cancel")
                self.assertTrue(wait_for(b, f"!document.querySelector({json.dumps(DIALOG)})"))
        self.assertTrue(self.alice_password_is(PASSWORD))

    def test_a_network_failure_shows_an_error_and_re_enables_the_buttons(self):
        b = self.sign_in()
        track_fetch(b, fail=True)
        self.open_dialog(b)
        fill(b, PASSWORD, NEW_PASSWORD, NEW_PASSWORD)
        b.click("#pw-submit")
        self.assertTrue(wait_for(b, f"{js_text('#pw-error')} !== ''"))
        self.assertTrue(dialog_open(b))
        disabled = b.js(
            "['#pw-submit', '#pw-cancel', '#pw-current', '#pw-new', '#pw-repeat']"
            ".map((s) => document.querySelector(s).disabled)"
        )
        self.assertEqual(disabled, [False] * 5)
        self.assertTrue(self.alice_password_is(PASSWORD))

    def test_the_dialog_fits_a_phone(self):
        b = self.sign_in(width=390, height=800, mobile=True)
        self.open_dialog(b)
        self.assertTrue(b.js(f"document.querySelector({json.dumps(DIALOG)}).getBoundingClientRect().right <= window.innerWidth"))
        self.assertTrue(b.js("document.documentElement.scrollWidth <= window.innerWidth"))
