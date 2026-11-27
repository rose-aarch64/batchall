"""Collection zip transfer: safe reading of a Batchall bundle.

A bundle holds `manifest.json`, `collection.json`, `photos/<n>.<ext>` and
`logos/<n>.<ext>`. Members are read into memory and never extracted to disk.
Size caps are enforced while reading, never from zip headers alone.
"""

import json
import re
import zipfile
import zlib

from . import logos, photos

FORMAT = "batchall-collection"
VERSION = 1

MAX_MEMBERS = 20_000
MAX_JSON_BYTES = 64_000_000
MAX_PHOTO_BYTES = photos.MAX_BYTES
MAX_LOGO_BYTES = logos.MAX_BYTES
MAX_TOTAL_BYTES = 2_000_000_000
MAX_ZIP_BYTES = 1_000_000_000

MANIFEST = "manifest.json"
COLLECTION = "collection.json"

_ALLOWED = (
    re.compile(r"photos/\d+\.(jpg|png|webp)"),
    re.compile(r"logos/\d+\.(png|jpg|gif|webp|svg)"),
)
_INVALID = "not a valid Batchall zip"


class TransferError(ValueError):
    """The bundle is unreadable, unsafe or not a Batchall export."""


def _allowed(name):
    return name in (MANIFEST, COLLECTION) or any(
        p.fullmatch(name) for p in _ALLOWED
    )


class Bundle:
    """An open bundle. Use as a context manager."""

    def __init__(self, zf):
        self._zf = zf
        self._infos = {}
        self._read_total = 0
        self.manifest = {}
        self.data = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def close(self):
        self._zf.close()

    def _load(self):
        infos = self._zf.infolist()
        if len(infos) > MAX_MEMBERS:
            raise TransferError("zip has too many files")
        for info in infos:
            if info.flag_bits & 0x1:
                raise TransferError("encrypted zips are not supported")
            if info.filename in self._infos:
                raise TransferError("zip has duplicate file names")
            self._infos[info.filename] = info
        if sum(i.file_size for i in infos) > MAX_TOTAL_BYTES:
            raise TransferError("zip is too large when unpacked")
        for name in (MANIFEST, COLLECTION):
            if name not in self._infos:
                raise TransferError(f"zip has no {name}")
        self.manifest = self._json(MANIFEST)
        if self.manifest.get("format") != FORMAT:
            raise TransferError("not a Batchall collection zip")
        version = self.manifest.get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            raise TransferError("zip has no valid version")
        if version > VERSION:
            raise TransferError("zip was made by a newer version of Batchall")
        self.data = self._json(COLLECTION)

    def _json(self, name):
        raw = self.read(name, MAX_JSON_BYTES)
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise TransferError(f"{name} is not valid JSON") from None
        if not isinstance(value, dict):
            raise TransferError(f"{name} is not a JSON object")
        return value

    def read(self, name, limit):
        """Return a member's bytes, refusing anything over `limit` bytes."""
        if not _allowed(name):
            raise TransferError("unexpected file name in zip")
        info = self._infos.get(name)
        if info is None:
            raise TransferError(f"zip has no {name}")
        try:
            with self._zf.open(info) as f:
                data = f.read(limit + 1)
        except (
            zipfile.BadZipFile,
            RuntimeError,
            NotImplementedError,
            EOFError,
            OSError,
            zlib.error,
        ):
            raise TransferError(_INVALID) from None
        if len(data) > limit:
            raise TransferError(f"{name} is too large")
        self._read_total += len(data)
        if self._read_total > MAX_TOTAL_BYTES:
            raise TransferError("zip is too large when unpacked")
        return data


def open_bundle(path):
    """Open and validate a bundle; raise TransferError if it is unsafe."""
    try:
        zf = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
        raise TransferError(_INVALID) from None
    bundle = Bundle(zf)
    try:
        bundle._load()
    except zipfile.BadZipFile:
        bundle.close()
        raise TransferError(_INVALID) from None
    except BaseException:
        bundle.close()
        raise
    return bundle
