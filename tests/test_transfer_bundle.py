"""Reading a collection bundle safely."""

import json
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import support  # noqa: F401  (puts the repo on sys.path)

from batchall import transfer

EOCD = struct.Struct("<4s4H2LH")
EOCD64 = struct.Struct("<4sQ2H2L4Q")
LOCATOR = struct.Struct("<4sLQL")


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

    def eocd(self, raw):
        """The offset and fields of the end-of-central-directory record of a zip with no comment."""
        at = len(raw) - EOCD.size
        self.assertEqual(raw[at : at + 4], b"PK\x05\x06")
        return at, list(EOCD.unpack_from(raw, at))

    def test_too_many_members_is_refused_before_the_directory_is_parsed(self):
        self.make(self.valid([("photos/1.jpg", b"a"), ("photos/2.jpg", b"b")]))
        with mock.patch.object(transfer, "MAX_MEMBERS", 3):
            with mock.patch("zipfile.ZipFile", side_effect=AssertionError("ZipFile was built")):
                with self.assertRaisesRegex(transfer.TransferError, "too many files"):
                    transfer.open_bundle(self.path)

    def test_a_large_directory_is_refused_even_when_the_entry_count_lies(self):
        self.make(self.valid([(f"photos/{n}.jpg", b"a") for n in range(1, 11)]))
        raw = bytearray(self.path.read_bytes())
        at, fields = self.eocd(raw)
        self.assertGreater(fields[5], 300)  # the directory size
        fields[3] = fields[4] = 1  # the entry counts
        EOCD.pack_into(raw, at, *fields)
        self.path.write_bytes(bytes(raw))
        with mock.patch.object(transfer, "MAX_MEMBERS", 1):
            with mock.patch("zipfile.ZipFile", side_effect=AssertionError("ZipFile was built")):
                with self.assertRaisesRegex(transfer.TransferError, "too many files"):
                    transfer.open_bundle(self.path)

    def make_zip64(self, entries=None):
        """Rewrite the bundle with a zip64 end record and locator before its end record.

        `entries` replaces the entry count in the zip64 record only; the plain end record always
        says 0xFFFF, as a zip64 writer does.
        """
        raw = self.path.read_bytes()
        at, fields = self.eocd(raw)
        count, size, offset = fields[4], fields[5], fields[6]
        if entries is not None:
            count = entries
        record = EOCD64.pack(b"PK\x06\x06", EOCD64.size - 12, 45, 45, 0, 0, count, count, size, offset)
        locator = LOCATOR.pack(b"PK\x06\x07", 0, at, 1)
        end = EOCD.pack(b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
        self.path.write_bytes(raw[:at] + record + locator + end)

    def test_a_zip64_end_record_is_read(self):
        self.make(self.valid([("photos/1.jpg", b"abc")]))
        self.make_zip64()
        with transfer.open_bundle(self.path) as bundle:
            self.assertEqual(bundle.read("photos/1.jpg", 10), b"abc")

    def test_a_zip64_entry_count_over_the_cap_is_refused(self):
        self.make(self.valid([("photos/1.jpg", b"abc")]))
        self.make_zip64(entries=transfer.MAX_MEMBERS + 1)
        with mock.patch("zipfile.ZipFile", side_effect=AssertionError("ZipFile was built")):
            with self.assertRaisesRegex(transfer.TransferError, "too many files"):
                transfer.open_bundle(self.path)

    def test_a_tiny_file_is_not_a_valid_zip(self):
        for content in (b"", b"PK", b"PK\x05\x06" + bytes(10)):
            with self.subTest(content=content):
                self.path.write_bytes(content)
                with self.assertRaisesRegex(transfer.TransferError, "not a valid Batchall zip"):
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
