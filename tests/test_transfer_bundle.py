"""Reading a collection bundle safely."""

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import support  # noqa: F401  (puts the repo on sys.path)

from batchall import transfer


def good_manifest(**over):
    manifest = {
        "format": transfer.FORMAT,
        "version": transfer.VERSION,
        "exported_at": "2026-11-26T00:00:00Z",
        "counts": {},
    }
    manifest.update(over)
    return manifest


class BundleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "bundle.zip"

    def make(self, members, compression=zipfile.ZIP_DEFLATED):
        """members: list of (name, str|bytes). Duplicates are allowed."""
        with zipfile.ZipFile(self.path, "w", compression) as z:
            for name, content in members:
                if isinstance(content, str):
                    content = content.encode()
                z.writestr(name, content)
        return self.path

    def valid(self, extra=()):
        return [
            ("manifest.json", json.dumps(good_manifest())),
            ("collection.json", json.dumps({"entries": []})),
            *extra,
        ]

    def test_a_valid_bundle_opens(self):
        self.make(self.valid([("photos/1.jpg", b"abc")]))
        with transfer.open_bundle(self.path) as bundle:
            self.assertEqual(bundle.manifest["format"], transfer.FORMAT)
            self.assertEqual(bundle.data, {"entries": []})
            self.assertEqual(bundle.read("photos/1.jpg", 10), b"abc")

    def test_not_a_zip_is_refused(self):
        self.path.write_text("just text")
        with self.assertRaises(transfer.TransferError):
            transfer.open_bundle(self.path)

    def test_wrong_format_and_newer_version_are_refused(self):
        for manifest in (
            good_manifest(format="other"),
            good_manifest(version=transfer.VERSION + 1),
        ):
            self.make(
                [
                    ("manifest.json", json.dumps(manifest)),
                    ("collection.json", "{}"),
                ]
            )
            with self.assertRaises(transfer.TransferError):
                transfer.open_bundle(self.path)

    def test_missing_collection_json_is_refused(self):
        self.make([("manifest.json", json.dumps(good_manifest()))])
        with self.assertRaises(transfer.TransferError):
            transfer.open_bundle(self.path)

    def test_collection_json_must_be_an_object(self):
        self.make(
            [
                ("manifest.json", json.dumps(good_manifest())),
                ("collection.json", "[1, 2]"),
            ]
        )
        with self.assertRaises(transfer.TransferError):
            transfer.open_bundle(self.path)

    def test_duplicate_member_names_are_refused(self):
        with self.assertWarns(UserWarning):
            self.make(self.valid([("photos/1.jpg", b"a"), ("photos/1.jpg", b"b")]))
        with self.assertRaises(transfer.TransferError):
            transfer.open_bundle(self.path)

    def test_too_many_members_is_refused(self):
        self.make(self.valid([("photos/1.jpg", b"a"), ("photos/2.jpg", b"b")]))
        with mock.patch.object(transfer, "MAX_MEMBERS", 3):
            with self.assertRaises(transfer.TransferError):
                transfer.open_bundle(self.path)

    def test_read_refuses_names_outside_the_layout(self):
        self.make(self.valid([("photos/1.jpg", b"a"), ("other.txt", b"x")]))
        with transfer.open_bundle(self.path) as bundle:
            for name in ("../x", "photos/a.jpg", "photos/1.exe", "other.txt"):
                with self.subTest(name=name):
                    with self.assertRaises(transfer.TransferError):
                        bundle.read(name, 100)

    def test_read_refuses_a_member_that_is_not_in_the_zip(self):
        self.make(self.valid())
        with transfer.open_bundle(self.path) as bundle:
            with self.assertRaises(transfer.TransferError):
                bundle.read("photos/9.jpg", 100)

    def test_a_member_that_inflates_past_its_limit_stops_at_the_limit(self):
        self.make(self.valid([("photos/1.jpg", bytes(100_000))]))
        with transfer.open_bundle(self.path) as bundle:
            with self.assertRaises(transfer.TransferError):
                bundle.read("photos/1.jpg", 1000)

    def test_total_bytes_read_is_capped(self):
        self.make(
            self.valid([("photos/1.jpg", bytes(1000)), ("photos/2.jpg", bytes(1000))])
        )
        with transfer.open_bundle(self.path) as bundle:
            with mock.patch.object(transfer, "MAX_TOTAL_BYTES", 1500):
                bundle.read("photos/1.jpg", 1000)
                with self.assertRaises(transfer.TransferError):
                    bundle.read("photos/2.jpg", 1000)

    def test_declared_total_size_over_the_cap_is_refused(self):
        self.make(self.valid([("photos/1.jpg", bytes(5000))]))
        with mock.patch.object(transfer, "MAX_TOTAL_BYTES", 1000):
            with self.assertRaises(transfer.TransferError):
                transfer.open_bundle(self.path)


if __name__ == "__main__":
    unittest.main()
