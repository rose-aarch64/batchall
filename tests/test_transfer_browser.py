"""The collection zip export and restore controls on the Import tab, driven in headless Chrome."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile

from browser import Browser, chrome_path, is_visible, overflow
from support import rich_collection, seed_catalog

from batchall import db, server, transfer

WAIT_SECONDS = 10
BUSY_MESSAGE = "another import or export is running, try again in a moment"
UNKNOWN_MESSAGE = "The import may have finished even though this page did not get an answer."
TOO_LARGE_MESSAGE = "the zip is too large for this server (check the proxy's body limit)"


def _unresolvable_copy(source, target):
    """Copy a collection zip, replacing the Locust entry's unit with one no catalog can match."""
    with zipfile.ZipFile(source) as src, zipfile.ZipFile(target, "w") as dst:
        for info in src.infolist():
            data = src.read(info)
            if info.filename == "collection.json":
                doc = json.loads(data)
                for entry in doc["entries"]:
                    if entry["unit"]["uuid"] == "u-locust":
                        entry["unit"] = {"uuid": "u-unknown", "mul_id": None, "chassis": None, "model": None}
                data = json.dumps(doc).encode("utf-8")
            dst.writestr(info, data)


@unittest.skipUnless(chrome_path(), "Chrome is not installed")
class TransferBrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        art = tempfile.TemporaryDirectory()
        self.addCleanup(art.cleanup)
        path = os.path.join(tmp.name, "rich.db")
        conn = db.connect(path)
        try:
            seed_catalog(conn)
            rich_collection(conn)
            self.zip_path = os.path.join(tmp.name, "collection.zip")
            transfer.export_collection(conn, self.zip_path)
        finally:
            conn.close()
        self.broken_zip = os.path.join(tmp.name, "broken.zip")
        _unresolvable_copy(self.zip_path, self.broken_zip)
        httpd = server.make_server(port=0, db_path=path, art_dir=art.name)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        def stop():
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)

        self.addCleanup(stop)
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def open(self, width=1280, height=900, mobile=False):
        b = Browser(width, height, mobile=mobile)
        b.__enter__()
        self.addCleanup(b.__exit__, None, None, None)
        b.open(self.base + "/")
        b.click(".tab[data-view=import]" if not mobile else '#tabbar [data-tab="import"]')
        return b

    def wait_for(self, b, expression, message):
        deadline = time.monotonic() + WAIT_SECONDS
        while not b.js(expression) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(b.js(expression), message)

    def result_text(self, b):
        return b.js("document.querySelector('#restore-result').textContent")

    def result_buttons(self, b):
        return b.js("[...document.querySelectorAll('#restore-result button')].map((e) => e.textContent.trim())")

    def atlas_minis(self):
        with urllib.request.urlopen(self.base + "/api/collection") as resp:
            items = json.load(resp)
        return sum(i["qty"] for i in items if i["unit_uuid"] == "u-atlas")

    def check(self, b, path):
        b.set_files("#restore-file", [path])
        b.click("#restore-check")

    def test_export_link_points_at_the_export_route(self):
        b = self.open()
        self.assertTrue(is_visible(b, "#export-link"))
        self.assertTrue(b.js("document.querySelector('#export-link').getAttribute('href').endsWith('/api/collection/export')"))
        self.assertTrue(b.js("document.querySelector('#export-link').hasAttribute('download')"))
        self.assertEqual(b.js("document.querySelector('#restore-result').getAttribute('aria-live')"), "polite")
        self.assertEqual(b.js("document.querySelector('#restore-file').getAttribute('accept')"), ".zip,application/zip")
        self.assertEqual(b.console_errors(), [])

    def test_check_previews_then_import_now_adds_the_minis(self):
        b = self.open()
        self.check(b, self.zip_path)
        self.wait_for(b, "[...document.querySelectorAll('#restore-result button')].length > 0", "no preview appeared")
        text = self.result_text(b)
        # The same database imported into itself: the minis join the existing entries, and the logo and
        # color are skipped with a warning because the company already has them.
        for words in ("0 entries", "4 minis", "1 photo", "1 saved force", "0 company logos", "0 company colors",
                      "Warnings", "Logo 'Kell Hounds' was skipped"):
            self.assertIn(words, text)
        self.assertEqual(self.result_buttons(b), ["Import now"])
        self.assertEqual(self.atlas_minis(), 3, "the check wrote to the collection")
        b.click("#restore-result button")
        self.wait_for(b, "document.querySelector('#restore-result').textContent.includes('Added')", "the import did not finish")
        self.assertEqual(self.atlas_minis(), 6)
        self.assertEqual(self.result_buttons(b), [])
        self.assertEqual(b.js("document.querySelector('#restore-file').files.length"), 0)
        # The roster was reloaded, so the page holds the doubled Atlas and the second saved force.
        self.wait_for(b, "state.items.filter((i) => i.unit_uuid === 'u-atlas').reduce((n, i) => n + i.qty, 0) === 6",
                      "the roster was not reloaded")
        self.wait_for(b, "state.forces.length === 2", "the saved forces were not reloaded")
        self.assertEqual(b.console_errors(), [])

    def test_unmatched_entry_offers_only_import_the_rest(self):
        b = self.open()
        self.check(b, self.broken_zip)
        self.wait_for(b, "[...document.querySelectorAll('#restore-result button')].length > 0", "no preview appeared")
        text = self.result_text(b)
        self.assertIn("u-unknown", text)
        self.assertIn("the unit is known only by a uuid that is not in this catalog", text)
        self.assertIn("3 minis", text)
        self.assertEqual(self.result_buttons(b), ["Import the rest"])
        # The unmatched list comes before the counts.
        self.assertLess(text.index("u-unknown"), text.index("3 minis"))
        b.click("#restore-result button")
        self.wait_for(b, "document.querySelector('#restore-result').textContent.includes('Added')", "the import did not finish")
        self.assertEqual(self.atlas_minis(), 6)

    def test_a_busy_server_is_reported_in_plain_words(self):
        b = self.open()
        self.assertTrue(server.transfer_slot.acquire(blocking=False))
        try:
            self.check(b, self.zip_path)
            self.wait_for(b, f"document.querySelector('#restore-result').textContent.includes({json.dumps(BUSY_MESSAGE)})",
                          "the busy message was not shown")
            self.assertEqual(self.result_buttons(b), [])
            self.assertFalse(b.js("document.querySelector('#restore-check').disabled"))
        finally:
            server.transfer_slot.release()

    def test_check_without_a_file_asks_for_one(self):
        b = self.open()
        b.click("#restore-check")
        self.wait_for(b, "document.querySelector('#restore-result').textContent.includes('Choose a zip file')",
                      "no prompt to choose a file")

    def test_buttons_are_disabled_while_a_request_runs(self):
        b = self.open()
        # Hold each request open so its in-flight state can be seen.
        b.js("window.__fetch = window.fetch; window.fetch = (...args) => "
             "new Promise((resolve) => { window.__go = () => resolve(window.__fetch(...args)); })")
        self.check(b, self.zip_path)
        self.assertTrue(b.js("document.querySelector('#restore-check').disabled"))
        b.js("window.__go()")
        self.wait_for(b, "[...document.querySelectorAll('#restore-result button')].length > 0", "no preview appeared")
        self.assertFalse(b.js("document.querySelector('#restore-check').disabled"))
        b.click("#restore-result button")
        self.assertTrue(b.js("document.querySelector('#restore-result button').disabled"))
        self.assertTrue(b.js("document.querySelector('#restore-check').disabled"))
        b.js("window.__go()")
        self.wait_for(b, "document.querySelector('#restore-result').textContent.includes('Added')", "the import did not finish")
        self.assertEqual(self.atlas_minis(), 6)

    def preview_then_fail_import(self, b, response):
        """Show a real preview, then make the next request answer with `response` (JS) and press the button."""
        self.check(b, self.zip_path)
        self.wait_for(b, "[...document.querySelectorAll('#restore-result button')].length > 0", "no preview appeared")
        b.js(f"window.fetch = () => {response}")
        b.click("#restore-result button")

    def test_a_timed_out_import_says_it_may_have_finished_and_offers_no_retry(self):
        for label, response in (
            ("504", "Promise.resolve(new Response('<html>Gateway Timeout</html>', { status: 504 }))"),
            ("network", "Promise.reject(new TypeError('Failed to fetch'))"),
        ):
            with self.subTest(label):
                b = self.open()
                self.preview_then_fail_import(b, response)
                self.wait_for(b, f"document.querySelector('#restore-result').textContent.includes({json.dumps(UNKNOWN_MESSAGE)})",
                              "the may-have-finished message was not shown")
                self.assertEqual(self.result_buttons(b), [])
                self.assertEqual(b.js("document.querySelector('#restore-file').files.length"), 0)
                b.click("#restore-check")
                self.wait_for(b, "document.querySelector('#restore-result').textContent.includes('Choose a zip file')",
                              "a check without choosing the file again was sent")

    def test_a_refused_import_keeps_the_servers_message(self):
        b = self.open()
        body = json.dumps(json.dumps({"error": "collection.json is not shaped as expected"}))
        self.preview_then_fail_import(b, f"Promise.resolve(new Response({body}, {{ status: 400 }}))")
        self.wait_for(b, "document.querySelector('#restore-result').textContent.includes('not shaped as expected')",
                      "the server's message was not shown")
        self.assertNotIn(UNKNOWN_MESSAGE, self.result_text(b))

    def test_a_413_without_a_body_names_the_size_limit(self):
        b = self.open()
        b.js("window.fetch = () => Promise.resolve(new Response('<html>Too Large</html>', { status: 413 }))")
        self.check(b, self.zip_path)
        self.wait_for(b, f"document.querySelector('#restore-result').textContent.includes({json.dumps(TOO_LARGE_MESSAGE)})",
                      "the size-limit message was not shown")

    def test_export_hint_explains_a_tiny_json_download(self):
        b = self.open()
        self.assertTrue(is_visible(b, "#export-hint"))
        self.assertIn("tiny .json file", b.js("document.querySelector('#export-hint').textContent"))

    def test_shared_class_hides_export_and_restore(self):
        # The shared view itself is served only by the hosted app (hosted/tests/test_share_browser.py checks
        # these controls there). Here the stylesheet rule the shared view relies on is checked directly.
        b = self.open()
        b.js("document.body.classList.add('shared')")
        self.assertFalse(is_visible(b, "#export-link"))
        self.assertFalse(is_visible(b, "#export-hint"))
        self.assertFalse(is_visible(b, "#restore-panel"))

    def test_phone_layout_has_no_sideways_scroll(self):
        b = self.open(360, 800, mobile=True)
        self.wait_for(b, "!document.querySelector('#view-import').hidden", "the Import tab did not open")
        self.assertTrue(is_visible(b, "#restore-check"))
        self.assertGreaterEqual(b.js("document.querySelector('#restore-check').getBoundingClientRect().height"), 44)
        self.assertGreaterEqual(b.js("document.querySelector('#export-link').getBoundingClientRect().height"), 44)
        self.assertEqual(overflow(b), 0)


if __name__ == "__main__":
    unittest.main()
