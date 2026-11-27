"""The collection zip export and import routes in the hosted app."""

import base64
import io
import os
import tempfile
import zipfile
from unittest import mock

from django.conf import settings
from django.test import Client

from batchall import collection, db, photos, server, transfer
from hosted.tests.share_fixture import JPEG, ShareFixture

EXPORT = "/api/collection/export"
IMPORT = "/api/collection/import"
BIG_PHOTO = b"\xff\xd8\xff\xe0" + b"\0" * (7_900_000 - 4)


class TransferApiTests(ShareFixture):
    def setUp(self):
        super().setUp()
        # Temp files made by the upload land here, so a leftover can be seen.
        self.scratch = os.path.join(self._tmp.name, "scratch")
        os.mkdir(self.scratch)
        patcher = mock.patch.object(tempfile, "tempdir", self.scratch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.alice_client = self.signed_in(self.alice)
        self.bob_client = self.signed_in(self.bob)

    def signed_in(self, user):
        client = Client(enforce_csrf_checks=True)
        client.get("/api/auth/me")
        client.force_login(user)
        return client

    def export(self, client):
        response = client.get(EXPORT)
        self.assertEqual(response.status_code, 200, response.content[:200])
        return response

    def upload(self, client, data, path=IMPORT, content_type="application/zip", csrf=True, **extra):
        if csrf:
            extra["HTTP_X_CSRFTOKEN"] = client.cookies["csrftoken"].value
        return client.post(path, data=data, content_type=content_type, **extra)

    def units(self, client):
        return sorted(e["unit_uuid"] for e in client.get("/api/collection").json())

    def bob_minis(self):
        conn = db.connect_user_readonly(self.bob.id, self.shared)
        try:
            return conn.execute("SELECT COUNT(*) FROM copies").fetchone()[0]
        finally:
            conn.close()

    def assertNoTempFiles(self):
        self.assertEqual(os.listdir(self.scratch), [])

    def test_export_requires_sign_in(self):
        response = Client().get(EXPORT)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "sign in required"})

    def test_import_requires_sign_in(self):
        response = Client().post(IMPORT, data=b"PK", content_type="application/zip")
        self.assertEqual(response.status_code, 401)
        self.assertNoTempFiles()

    def test_export_and_import_round_trip_between_two_accounts(self):
        alice_before = self.snapshot_alice()
        response = self.export(self.alice_client)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertEqual(response["Content-Disposition"], 'attachment; filename="batchall-collection.zip"')
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response["Content-Security-Policy"], "default-src 'none'; style-src 'unsafe-inline'; sandbox")

        result = self.upload(self.bob_client, response.content)
        self.assertEqual(result.status_code, 200, result.content)
        body = result.json()
        self.assertTrue(body["imported"])
        self.assertEqual(body["added"]["minis"], 1)
        self.assertEqual(body["added"]["photos"], 1)
        self.assertEqual(self.units(self.bob_client), ["u-atlas", "u-locust"])
        self.assertEqual(self.units(self.alice_client), ["u-atlas"])
        self.assertEqual(self.snapshot_alice(), alice_before)
        self.assertNoTempFiles()

    def test_dry_run_writes_nothing(self):
        data = self.export(self.alice_client).content
        before = self.bob_minis()
        result = self.upload(self.bob_client, data, path=IMPORT + "?dry_run=1")
        self.assertEqual(result.status_code, 200, result.content)
        body = result.json()
        self.assertFalse(body["imported"])
        self.assertTrue(body["dry_run"])
        self.assertEqual(body["added"]["minis"], 1)
        self.assertEqual(self.bob_minis(), before)
        self.assertEqual(self.units(self.bob_client), ["u-locust"])
        self.assertNoTempFiles()

    def test_import_without_the_csrf_header_is_refused(self):
        data = self.export(self.alice_client).content
        before = self.bob_minis()
        result = self.upload(self.bob_client, data, csrf=False)
        self.assertEqual(result.status_code, 403)
        self.assertEqual(result.json(), {"error": "CSRF check failed"})
        self.assertEqual(self.bob_minis(), before)
        self.assertNoTempFiles()

    def test_import_with_the_wrong_content_type_gives_415(self):
        data = self.export(self.alice_client).content
        for content_type in ("application/json", "application/octet-stream", "application/zipx"):
            with self.subTest(content_type=content_type):
                result = self.upload(self.bob_client, data, content_type=content_type)
                self.assertEqual(result.status_code, 415)
                self.assertEqual(result.json(), {"error": "request body must be application/zip"})
        self.assertEqual(self.units(self.bob_client), ["u-locust"])
        self.assertNoTempFiles()

    def test_an_empty_body_gives_411(self):
        # The test client drops the content type of an empty body, so it is set by hand.
        result = self.upload(self.bob_client, b"", CONTENT_TYPE="application/zip")
        self.assertEqual(result.status_code, 411)
        self.assertEqual(result.json(), {"error": "a zip file is required"})
        self.assertNoTempFiles()

    def test_a_malformed_content_length_gives_400(self):
        result = self.upload(self.bob_client, b"PK", CONTENT_LENGTH="two")
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.json(), {"error": "Content-Length is not a number"})
        self.assertNoTempFiles()

    def test_a_body_over_the_limit_gives_413(self):
        with mock.patch.dict(server.UPLOAD_ROUTES, {server.post_collection_import: 1000}):
            result = self.upload(self.bob_client, b"PK" + b"\0" * 1000)
        self.assertEqual(result.status_code, 413)
        self.assertEqual(result.json(), {"error": "the zip file is too large"})
        self.assertNoTempFiles()

    def test_a_garbage_zip_gives_400_and_leaves_no_temp_file(self):
        result = self.upload(self.bob_client, b"this is not a zip file")
        self.assertEqual(result.status_code, 400)
        self.assertIn("error", result.json())
        self.assertEqual(self.units(self.bob_client), ["u-locust"])
        self.assertNoTempFiles()

    def test_a_valid_zip_over_14_million_bytes_imports(self):
        conn = db.connect_user(self.alice.id, self.shared)
        try:
            entry = collection.add(conn, "u-locust", qty=1)
            mini = collection.get(conn, entry["id"])["minis"][0]["id"]
            photos.save(conn, mini, base64.b64encode(JPEG).decode(), 800, 600)
        finally:
            conn.close()
        data = self.with_big_photos(self.export(self.alice_client).content)
        self.assertGreater(len(data), 15_000_000)
        self.assertGreater(len(data), settings.DATA_UPLOAD_MAX_MEMORY_SIZE)

        result = self.upload(self.bob_client, data)
        self.assertEqual(result.status_code, 200, result.content[:200])
        self.assertTrue(result.json()["imported"])
        self.assertEqual(result.json()["added"]["photos"], 2)
        conn = db.connect_user_readonly(self.bob.id, self.shared)
        try:
            sizes = [r[0] for r in conn.execute("SELECT length(data) FROM mini_photos WHERE data != ?", (JPEG,))]
        finally:
            conn.close()
        self.assertEqual(sizes, [len(BIG_PHOTO)] * 2)
        self.assertNoTempFiles()

    def with_big_photos(self, data):
        """The same zip with every photo replaced by a large one, stored uncompressed."""
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as target:
            photo_names = [n for n in source.namelist() if n.startswith("photos/")]
            self.assertEqual(len(photo_names), 2)
            for name in source.namelist():
                target.writestr(name, BIG_PHOTO if name in photo_names else source.read(name))
        return out.getvalue()

    def test_a_temp_file_already_gone_keeps_the_handlers_response(self):
        def import_and_remove(conn, zip_path, **kwargs):
            os.unlink(zip_path)
            return {"imported": True}

        data = self.export(self.alice_client).content
        with mock.patch.object(transfer, "import_collection", import_and_remove):
            result = self.upload(self.bob_client, data)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json(), {"imported": True})
        self.assertNoTempFiles()

    def test_a_taken_slot_gives_429(self):
        data = self.export(self.alice_client).content
        self.assertTrue(server.transfer_slot.acquire(blocking=False))
        try:
            imported = self.upload(self.bob_client, data)
            exported = self.alice_client.get(EXPORT)
        finally:
            server.transfer_slot.release()
        for response in (imported, exported):
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.json(), {"error": "another import or export is running"})
        self.assertEqual(self.units(self.bob_client), ["u-locust"])
        self.assertNoTempFiles()

    def test_share_links_refuse_both_routes(self):
        data = self.export(self.alice_client).content
        before = self.snapshot_alice()
        visitor = Client()
        # A route outside the allow-list, for the refusal every such route gives.
        expected = visitor.delete(f"{self.base}/api/forces/{self.force['id']}")
        self.assertEqual(expected.status_code, 405)
        for client in (visitor, self.alice_client):
            with self.subTest(signed_in=client is self.alice_client):
                exported = client.get(f"{self.base}{EXPORT}")
                imported = client.post(f"{self.base}{IMPORT}", data=data, content_type="application/zip")
                for response in (exported, imported):
                    self.assertEqual(response.status_code, expected.status_code)
                    self.assertEqual(response.content, expected.content)
                    self.assertNotIn("Content-Disposition", response)
        self.assertEqual(self.snapshot_alice(), before)
        self.assertNoTempFiles()
