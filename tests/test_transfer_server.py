"""The zip export and import routes of the local server."""

import http.client
import json
import os
import tempfile
import threading
import unittest
from unittest import mock

from support import rich_collection, seed_catalog

from batchall import db, server, transfer


class TransferRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.scratch = os.path.join(self.tmp.name, "scratch")
        os.mkdir(self.scratch)
        # Temp files made by the server land here, so a leftover can be seen.
        patcher = mock.patch.object(tempfile, "tempdir", self.scratch)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.source_path = os.path.join(self.tmp.name, "source.db")
        conn = db.connect(self.source_path)
        seed_catalog(conn)
        rich_collection(conn)
        conn.close()
        self.target_path = os.path.join(self.tmp.name, "target.db")
        conn = db.connect(self.target_path)
        seed_catalog(conn)
        conn.close()

        self.source = self.serve(self.source_path)
        self.target = self.serve(self.target_path)

    def serve(self, path):
        httpd = server.make_server(port=0, db_path=path, art_dir=self.tmp.name)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd.server_address[1]

    def request(self, port, method, path, body=None, content_type=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        headers = {"Content-Type": content_type} if content_type else {}
        conn.request(method, path, body=body, headers=headers)
        res = conn.getresponse()
        data = res.read()
        conn.close()
        return res, data

    def json(self, port, method, path, body=None, content_type=None):
        res, data = self.request(port, method, path, body, content_type)
        return res.status, json.loads(data)

    def exported(self):
        res, data = self.request(self.source, "GET", "/api/collection/export")
        self.assertEqual(res.status, 200)
        return data

    def post_zip(self, data, query="", content_type="application/zip"):
        return self.json(self.target, "POST", "/api/collection/import" + query, data, content_type)

    def collection_size(self):
        return len(self.json(self.target, "GET", "/api/collection")[1])

    def leftovers(self):
        return os.listdir(self.scratch)

    def test_export_downloads_a_zip(self):
        res, data = self.request(self.source, "GET", "/api/collection/export")
        self.assertEqual(res.status, 200)
        self.assertEqual(res.getheader("Content-Type"), "application/zip")
        self.assertEqual(res.getheader("Content-Disposition"), 'attachment; filename="batchall-collection.zip"')
        path = os.path.join(self.tmp.name, "saved.zip")
        with open(path, "wb") as f:
            f.write(data)
        with transfer.open_bundle(path):
            pass
        self.assertEqual(self.leftovers(), [])

    def test_import_round_trip_through_http(self):
        status, result = self.post_zip(self.exported())
        self.assertEqual(status, 200)
        self.assertTrue(result["imported"])
        names = sorted(e["chassis"] for e in self.json(self.target, "GET", "/api/collection")[1])
        self.assertEqual(names, ["Atlas", "Locust"])
        self.assertEqual(self.leftovers(), [])

    def test_dry_run_query_writes_nothing(self):
        status, result = self.post_zip(self.exported(), "?dry_run=1")
        self.assertEqual(status, 200)
        self.assertTrue(result["dry_run"])
        self.assertEqual(self.collection_size(), 0)
        self.assertEqual(self.leftovers(), [])

    def test_import_refuses_other_content_types(self):
        data = self.exported()
        for content_type in ("application/json", "text/plain", "multipart/form-data; boundary=x"):
            with self.subTest(content_type=content_type):
                status, _ = self.post_zip(data, content_type=content_type)
                self.assertEqual(status, 415)
        self.assertEqual(self.collection_size(), 0)
        self.assertEqual(self.leftovers(), [])

    def test_import_accepts_a_media_type_with_parameters_and_case(self):
        status, result = self.post_zip(self.exported(), content_type="Application/ZIP; charset=binary")
        self.assertEqual(status, 200)
        self.assertTrue(result["imported"])

    def test_import_refuses_an_empty_body_411(self):
        status, _ = self.post_zip(b"")
        self.assertEqual(status, 411)
        self.assertEqual(self.leftovers(), [])

    def test_import_refuses_a_body_over_the_limit_413(self):
        with mock.patch.dict(server.UPLOAD_ROUTES, {server.post_collection_import: 1000}):
            status, _ = self.post_zip(b"x" * 1001)
            self.assertEqual(status, 413)
            self.assertEqual(self.collection_size(), 0)
        self.assertEqual(self.leftovers(), [])

    def test_a_taken_slot_gives_429(self):
        self.assertTrue(server.transfer_slot.acquire(blocking=False))
        try:
            self.assertEqual(self.json(self.source, "GET", "/api/collection/export")[0], 429)
            self.assertEqual(self.post_zip(b"PK")[0], 429)
        finally:
            server.transfer_slot.release()
        self.assertEqual(self.leftovers(), [])
        # Released again, so the next request goes through.
        self.assertEqual(self.request(self.source, "GET", "/api/collection/export")[0].status, 200)

    def test_a_garbage_zip_gives_400_and_leaves_no_temp_file(self):
        status, body = self.post_zip(b"this is not a zip")
        self.assertEqual(status, 400)
        self.assertIn("error", body)
        self.assertEqual(self.collection_size(), 0)
        self.assertEqual(self.leftovers(), [])

    def test_a_temp_file_already_gone_keeps_the_handlers_response(self):
        def import_and_remove(conn, zip_path, **kwargs):
            os.unlink(zip_path)
            return {"imported": True}

        with mock.patch.object(transfer, "import_collection", import_and_remove):
            status, result = self.post_zip(self.exported())
        self.assertEqual((status, result), (200, {"imported": True}))
        self.assertEqual(self.leftovers(), [])

    def test_other_mutating_routes_still_need_json(self):
        status, _ = self.json(self.target, "POST", "/api/import", b'{"text": ""}', "application/zip")
        self.assertEqual(status, 415)


class ReceiveUploadTests(unittest.TestCase):
    def test_a_short_stream_is_refused_and_removed(self):
        with tempfile.TemporaryDirectory() as scratch, mock.patch.object(tempfile, "tempdir", scratch):
            chunks = [b"abc", b""]
            with self.assertRaises(server.ApiError) as ctx:
                server.receive_upload(lambda n: chunks.pop(0), 10, "application/zip", 100)
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(os.listdir(scratch), [])

    def test_a_long_stream_is_refused_and_removed(self):
        with tempfile.TemporaryDirectory() as scratch, mock.patch.object(tempfile, "tempdir", scratch):
            with self.assertRaises(server.ApiError) as ctx:
                server.receive_upload(lambda n: b"x" * n, 10, "application/zip", 5)
            self.assertEqual(ctx.exception.status, 413)
            self.assertEqual(os.listdir(scratch), [])


if __name__ == "__main__":
    unittest.main()
