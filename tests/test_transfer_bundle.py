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

    def corrupt_payload(self, name):
        """Overwrite the start of a member's deflate stream with an invalid
        block header, leaving the zip structure intact."""
        with zipfile.ZipFile(self.path) as z:
            info = z.getinfo(name)
        raw = bytearray(self.path.read_bytes())
        # Local header: 30 fixed bytes, then name and extra field lengths.
        name_len = int.from_bytes(raw[info.header_offset + 26 : info.header_offset + 28], "little")
        extra_len = int.from_bytes(raw[info.header_offset + 28 : info.header_offset + 30], "little")
        start = info.header_offset + 30 + name_len + extra_len
        raw[start : start + 4] = b"\xff\xff\xff\xff"
        self.path.write_bytes(bytes(raw))

    def test_a_corrupt_member_stream_is_a_transfer_error(self):
        self.make(self.valid([("photos/1.jpg", bytes(5000))]))
        self.corrupt_payload("photos/1.jpg")
        with transfer.open_bundle(self.path) as bundle:
            with self.assertRaises(transfer.TransferError):
                bundle.read("photos/1.jpg", 10_000)

    def test_a_corrupt_manifest_or_collection_stream_is_a_transfer_error(self):
        for name in ("manifest.json", "collection.json"):
            with self.subTest(name=name):
                self.make(self.valid())
                self.corrupt_payload(name)
                with self.assertRaises(transfer.TransferError):
                    transfer.open_bundle(self.path)

    def test_declared_total_size_over_the_cap_is_refused(self):
        self.make(self.valid([("photos/1.jpg", bytes(5000))]))
        with mock.patch.object(transfer, "MAX_TOTAL_BYTES", 1000):
            with self.assertRaises(transfer.TransferError):
                transfer.open_bundle(self.path)


if __name__ == "__main__":
    unittest.main()
