# Change password from the page

Date: 2026-11-27
Status: approved by the owner in conversation on 2026-11-27 (short design)
Size: small change

## Intent

The owner's own account still has the placeholder password she set when she ran `adopt`. She wants to change it from the web page. Friends sign up with their own password through an invite, so this serves every signed-in hosted account, not only hers.

## Approach

Add a **Password** button to the account box (next to Share and Sign out) that opens a small dialog. The dialog calls the existing endpoint `POST /api/auth/password` with `{"current", "new"}`. No server change is needed.

Approaches considered:
1. **A dialog in the account box using the existing endpoint** (chosen). Smallest change, matches how Share works, reuses `openModal`, `toast` and the `.modal` styles.
2. A separate account page. More files and navigation for one form. Rejected.
3. A "forgot password" flow with a reset code or email. The app has no email, and the owner asked for changing a known password. Rejected as a different feature.

## Design

- **Where:** `showAccount()` in `web/app.js` adds a `Password` button before `Sign out`. The account box only exists on the hosted app when signed in (`me.mode !== "local"`), and it is not drawn in the shared view, so neither of those needs any new code.
- **Dialog:** title "Change password"; three password fields: Current password, New password (hint "10 to 256 characters"), Repeat new password; buttons Cancel and Change password. Field attributes: `type="password"`, `autocomplete="current-password"` for the first and `autocomplete="new-password"` for the other two, so password managers behave. First field is focused on open. Enter submits. Escape and Cancel close it (the existing `openModal` handles Escape, Tab trapping and focus return).
- **Submit:** if "New" and "Repeat" differ, show "The new passwords do not match" in the dialog and send nothing. Otherwise send `api("POST", "/api/auth/password", {current, new})`. The two buttons are disabled while the request is in flight. A 400 shows the server's own message inside the dialog and keeps the dialog open with the typed values in place, so the user can correct them. Success closes the dialog and shows the toast "Password changed. Other devices are signed out."
- **Behavior already provided by the server:** the rules are 10 to 256 characters in NFC form; the current session stays signed in (`update_session_auth_hash`); Django's session hash check signs out other sessions.
- **Tests:** a hosted browser test in the style of `hosted/tests/test_share_browser.py` (Chrome, `LiveServerTestCase`): open the dialog, mismatch is refused without a request, a wrong current password shows the server message and keeps the dialog, a correct change succeeds, the old password no longer signs in and the new one does. The existing backend tests in `hosted/tests/test_authviews.py` already cover the endpoint.
- **Docs:** one README line in the hosted section about changing a password from the page.

## Goals

- A signed-in user can change their password from the page without the command line.
- Clear error messages, no double submits, usable by keyboard and at phone width.

## Non-goals

- Forgot-password flow, reset codes or email.
- The admin resetting another account from inside the app (`/admin/` and `manage.py changepassword` already do this).
- Rate limiting wrong "current password" guesses (the endpoint has none today; it only matters if someone steals a signed-in session). The owner can ask for it separately.
- Forcing a change of a default password, or any change for the local single-user mode (it has no accounts).

## Anti-goals

- A password written to the console, a URL, local storage, or left in a field after the dialog closes.
- Signing the user out of the device they changed it on.
- Any change to the sign-in, sign-up or delete-account behavior.

## Left to the builder

- Exact wording of messages other than the ones above.
- Reuse of the `.modal`, `.modal-text` and `.modal-actions` styles, with a few lines of CSS for the field layout.
- How the hosted browser test signs in and finds the controls, following the existing test.
