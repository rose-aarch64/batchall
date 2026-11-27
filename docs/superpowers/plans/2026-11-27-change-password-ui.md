# Change Password Dialog Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A signed-in hosted user can change their own password from a dialog on the page.

**Architecture:** A **Password** button in the account box opens a modal built with the existing `openModal`. The dialog posts `{current, new}` to the existing endpoint `POST /api/auth/password` through the existing `api()` helper. No server code changes. Tests are hosted browser tests in the style of `ShareControlTests`.

**Tech Stack:** Plain JS in `web/app.js`, CSS in `web/style.css`, Django `LiveServerTestCase` with the headless Chrome helper in `tests/browser.py`.

**Spec:** `docs/superpowers/specs/2026-11-27-change-password-ui-design.md`

## Global Constraints

- No new dependency. Plain JS and CSS in the existing files.
- The page sends the passwords exactly as typed: no trimming, no case change, no normalization. The server applies the rules (10 to 256 characters, NFC form).
- Passwords are never logged (no `console.*` call touches them), never put in a URL, local storage or a data attribute, and the dialog's fields are gone from the DOM when it closes.
- The endpoint is `POST /api/auth/password` with body `{"current": str, "new": str}`. Success is `{"ok": true}`. Errors are 400 with `{"error": message}`, for example `current password is incorrect` and `password must be at least 10 characters`.
- Success toast text, exactly: `Password changed. Other devices are signed out.`
- Mismatch message, exactly: `The new passwords do not match`
- UI wording is plain and short, no emoji. Labels on every field, keyboard operable, usable at phone width.
- Create and change files with the Write and Edit tools only, never shell redirects or `sed -i`. Commit messages are short and imperative. Do not add `Co-Authored-By` or any attribution trailer.
- Hosted tests run from the worktree with the main checkout's interpreter: `/home/boba/claude-main/battletech/.venv/bin/python manage.py test hosted...`. Stdlib suite: `python3 -m unittest discover -s tests`. Baselines on this branch: stdlib 657 pass, hosted 190 pass. Chrome is installed, so browser tests really run.

## Review Focus

The failure modes the spec implies that are most likely to bite. Each has a test in Task 1.

1. **Double submit.** Pressing Enter twice, or clicking twice, during the request must send one request. A second request would fail with "current password is incorrect" after the first one succeeded. Test `test_a_second_submit_while_the_request_is_running_sends_nothing`.
2. **Passwords with spaces and non-ASCII characters.** A new password with leading and trailing spaces and accented or Japanese characters must work end to end, which a trim would break. Test `test_the_password_is_sent_exactly_as_typed`.
3. **Wrong current password.** The dialog must stay open, show the server's message, keep what was typed and change nothing. Test `test_a_wrong_current_password_keeps_the_dialog_and_changes_nothing`.
4. **Reopening after Escape or Cancel.** Typed passwords must not reappear. Test `test_escape_and_cancel_close_the_dialog_and_reopening_starts_empty`.
5. **Network failure.** If the request fails with no response, the dialog must show an error and re-enable its buttons, not hang disabled. Test `test_a_network_failure_shows_an_error_and_re_enables_the_buttons`.

---

### Task 1: Password dialog

**Files:**
- Modify: `web/app.js` (`showAccount` near line 2622, add `openPasswordDialog` beside `openShareDialog`)
- Modify: `web/style.css` (a few lines next to the `.modal.share` rules near line 431)
- Modify: `hosted/tests/test_share_browser.py` (add `"#password-open"` to `EDIT_CONTROLS`, line 28)
- Modify: `README.md` (one line in the hosted accounts section, near the existing `manage.py changepassword` line)
- Create: `hosted/tests/test_password_browser.py`

**Interfaces:**
- Produces in `web/app.js`: `openPasswordDialog(): void`, wired to a button `#password-open` with the text `Password`, placed between `#share-open` and `#sign-out` in `showAccount`.
- Produces in the DOM, for the tests: the dialog is `div.modal.password` with `role="dialog"`, `aria-modal="true"`, `aria-label="Change password"`; a `form` inside it; inputs `#pw-current` (autocomplete `current-password`), `#pw-new` and `#pw-repeat` (autocomplete `new-password`), all `type="password"`, each inside a `label`; a hint `10 to 256 characters` near `#pw-new`; an error line `#pw-error` with `role="alert"`, empty when there is no error; buttons `#pw-cancel` (text `Cancel`) and `#pw-submit` (text `Change password`, `type="submit"`, class `primary`).
- Consumes: `openModal(box)` returning `{close}`, `api(method, path, body)` which throws `Error(message)` with the server's error text, `toast(message, isError)`, `h()` and `$()`.

- [ ] **Step 1: Write the failing tests** in `hosted/tests/test_password_browser.py`.
  - Setup: a `LiveServerTestCase` decorated `@unittest.skipUnless(chrome_path(), "Chrome is not installed")`, using `ShareFixture.setUp` the way `ShareControlTests` does (borrow `setUp_fixture`, `seed_alice`, `seed_bob`, `alice_rows`), with `NEW_PASSWORD = "a new passphrase 42"`. Copy the small `open` and `sign_in` helpers from `ShareControlTests` (sign in through the real login page as alice, wait for `#share-open`, drop the login page's expected 401 console events); import `wait_for` from `hosted.tests.test_share_browser`. Add a helper `track_fetch(b, delay_ms=0, fail=False)` that injects JavaScript wrapping `window.fetch` to record each call as `"METHOD path"` in `window.__calls` and, for `POST /api/auth/password` only, optionally delay the real call by `delay_ms` or reject with `new TypeError("Failed to fetch")`. Add `fill(b, current, new, repeat)` using `b.type_into` on `#pw-current`, `#pw-new`, `#pw-repeat`, and `password_calls(b)` returning how many recorded calls are `POST /api/auth/password`.
  - Tests and their assertions:
    - `test_the_account_box_has_share_password_and_sign_out_in_that_order`: button texts of `#account button` equal `["Share", "Password", "Sign out"]`.
    - `test_the_dialog_opens_empty_and_focused`: after `b.click("#password-open")` the element `[role=dialog][aria-label="Change password"]` exists; the three inputs are `type=password` with autocomplete `current-password`, `new-password`, `new-password`; all values are `""`; `document.activeElement.id === "pw-current"`; `#pw-error` text is empty; the page text of the dialog contains `10 to 256 characters`.
    - `test_mismatched_new_passwords_send_nothing`: fill with different new and repeat, click `#pw-submit`; `#pw-error` text equals `The new passwords do not match`; `password_calls(b) == 0`; the dialog is still open.
    - `test_a_wrong_current_password_keeps_the_dialog_and_changes_nothing`: fill with a wrong current and a valid new, submit; wait for `#pw-error` text to equal `current password is incorrect`; the dialog is still open; the three fields still hold what was typed; the toast is hidden or not a success; after `self.alice.refresh_from_db()`, `check_password(PASSWORD)` is true.
    - `test_a_short_new_password_shows_the_servers_rule`: fill with the right current and `"short"` twice; `#pw-error` text equals `password must be at least 10 characters`.
    - `test_a_successful_change_closes_the_dialog_and_keeps_this_session`: create a second client `other = Client(); other.force_login(self.alice)` before the change. Fill correctly and submit; wait for the dialog to disappear; `#toast` text equals `Password changed. Other devices are signed out.` and is not an error; alice's stored password checks out for the new one and not the old; in the page, `await fetch('/api/auth/me')` returns status 200 (use `b.js` with an async expression); `other.get("/api/auth/me").status_code == 401`; `b.console_errors() == []`.
    - `test_the_password_is_sent_exactly_as_typed`: new password `"  päss wörd 日本語 ✓  "` (leading and trailing spaces, accents, Japanese, a symbol). After the change, `alice.check_password(unicodedata.normalize("NFC", that))` is true, and a fresh `Client().post("/api/auth/login", ...)` with the NFC form as JSON gets 200.
    - `test_a_second_submit_while_the_request_is_running_sends_nothing`: `track_fetch(b, delay_ms=600)`; fill correctly; click `#pw-submit`, immediately dispatch a second click and an Enter `keydown`/`submit` on the form; while in flight `#pw-submit`, `#pw-cancel` and all three inputs are disabled; after the dialog closes `password_calls(b) == 1`.
    - `test_escape_and_cancel_close_the_dialog_and_reopening_starts_empty`: type values, dispatch Escape (`document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}))`), the dialog is gone and `document.body.innerHTML` contains none of the typed values; reopen, all three fields are `""`; repeat with the Cancel button.
    - `test_a_network_failure_shows_an_error_and_re_enables_the_buttons`: `track_fetch(b, fail=True)`; fill correctly, submit; `#pw-error` is non-empty, the dialog is open, the buttons and inputs are not disabled, alice's password is unchanged.
    - `test_the_dialog_fits_a_phone`: sign in at 390x800 with `mobile=True`, open the dialog; the dialog's `getBoundingClientRect().right <= window.innerWidth` and `document.documentElement.scrollWidth <= window.innerWidth`.
  - Also add `"#password-open"` to `EDIT_CONTROLS` in `hosted/tests/test_share_browser.py` so the shared view is checked for it (this guard passes before and after, because the shared view never draws the account box).
- [ ] **Step 2: Run the new tests and confirm they fail.** Run `/home/boba/claude-main/battletech/.venv/bin/python manage.py test hosted.tests.test_password_browser`. Expected: failures because `#password-open` does not exist (the first test fails on the button order, the rest fail waiting for the button). Show the output.
- [ ] **Step 3: Implement `openPasswordDialog(): void` in `web/app.js` and add the button in `showAccount`.** Build the dialog with `openModal` and `h()` as `openShareDialog` does, with the structure in Interfaces. Use a `form` so Enter submits, and `preventDefault` on its `submit` event. On submit: if `#pw-new` and `#pw-repeat` differ, set `#pw-error` to the mismatch message and return without a request. Otherwise clear the error, disable the inputs and both buttons, `await api("POST", "/api/auth/password", {current, new})`, then close the modal and `toast` the success text. On a thrown error, put `err.message` in `#pw-error`, re-enable everything and keep the values. A guard flag makes a second submit during the request a no-op. Do not trim or alter the values. Focus `#pw-current` on open.
- [ ] **Step 4: Add the CSS in `web/style.css`.** Reuse `.modal`, `.modal-text` and `.modal-actions`. Add only what the layout needs under `.modal.password`: stacked labelled fields with a gap, full-width inputs, a small muted hint line, and an error line in the page's existing error colour (reuse the variable the `.toast.error` rule uses). No fixed widths, so the phone-width test passes.
- [ ] **Step 5: Run the new tests and confirm they pass.** Same command as Step 2. Expected: all pass, output pristine, no console errors.
- [ ] **Step 6: Add the README line.** In the hosted accounts section near the `manage.py changepassword` sentence, one sentence: signed-in users can change their own password from the Password button at the top of the page, which signs out their other devices. Plain prose, no emoji.
- [ ] **Step 7: Run both full suites.** `python3 -m unittest discover -s tests` (expected 657 OK) and `/home/boba/claude-main/battletech/.venv/bin/python manage.py test hosted` (expected 190 plus the new tests OK). The mobile layout tests are part of the stdlib suite and must still pass.
- [ ] **Step 8: Commit.**

```bash
git add web/app.js web/style.css hosted/tests/test_password_browser.py hosted/tests/test_share_browser.py README.md
git commit -m "Add a change password dialog to the account box"
```

---

## Self-review

- **Spec coverage:** the button and its position (Interfaces, Step 3); the dialog fields, hint and attributes (Interfaces, first two tests); mismatch (test 3); server messages (tests 4 and 5); success toast, kept session and other devices signed out (test 6); disabled while running (Review Focus 1); Escape, Tab trapping and focus come from `openModal`; shared view and local mode need no code (EDIT_CONTROLS guard); README (Step 6); phone width (last test).
- **Left to the builder:** exact CSS values, how `track_fetch` injects its script, and the order of helper definitions in the test file.
- **Type consistency:** the element ids `#password-open`, `#pw-current`, `#pw-new`, `#pw-repeat`, `#pw-error`, `#pw-cancel`, `#pw-submit` are the same in Interfaces, Step 3 and the tests.
