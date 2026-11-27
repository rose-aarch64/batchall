"""Collection zip transfer: safe reading of a Batchall bundle.

A bundle holds `manifest.json`, `collection.json`, `photos/<n>.<ext>` and
`logos/<n>.<ext>`. Members are read into memory and never extracted to disk.
Size caps are enforced while reading, never from zip headers alone.
"""

import datetime
import json
import os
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


_PHOTO_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
_LOGO_EXT = {
    "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp", "image/svg+xml": "svg",
}


class _Writer:
    """Adds numbered photo and logo members to a zip, counting them in write order."""

    def __init__(self, zf):
        self._zf = zf
        self._number = 0

    def add_image(self, folder, extensions, content_type, data):
        ext = extensions.get(content_type)
        if ext is None:
            raise TransferError(f"cannot export an image of type {content_type}")
        self._number += 1
        name = f"{folder}/{self._number}.{ext}"
        self._zf.writestr(name, data, compress_type=zipfile.ZIP_STORED)
        return name

    def add_json(self, name, value):
        text = json.dumps(value, ensure_ascii=False, indent=1)
        self._zf.writestr(name, text.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)


def _unit_ref(row):
    return {"uuid": row["uuid"], "mul_id": row["mul_id"], "chassis": row["chassis"], "model": row["model"]}


def _lookup_unit(conn, uuid):
    row = conn.execute("SELECT uuid, mul_id, chassis, model FROM units WHERE uuid = ?", (uuid,)).fetchone()
    if row is None:  # the catalog no longer has it; keep the uuid so nothing is lost
        return {"uuid": uuid, "mul_id": None, "chassis": None, "model": None}
    return _unit_ref(row)


def _photo_ref(conn, writer, copy_id, row):
    found = photos.get(conn, copy_id)
    if found is None:
        raise TransferError("a mini's photo could not be read")
    data, content_type = found
    return {
        "file": writer.add_image("photos", _PHOTO_EXT, content_type, data),
        "content_type": content_type,
        "width": row["width"], "height": row["height"],
        "zoom": row["zoom"], "cx": row["cx"], "cy": row["cy"],
    }


def _export_entries(conn, writer):
    """The entries with their minis, and the entry position of each collection id."""
    minis = {}
    photo_rows = {r["copy_id"]: r for r in conn.execute(
        "SELECT copy_id, width, height, zoom, cx, cy FROM mini_photos"
    )}
    for c in conn.execute(
        "SELECT id, collection_id, note, tag, faction, company, material, painted, box FROM copies ORDER BY id"
    ):
        photo = photo_rows.get(c["id"])
        minis.setdefault(c["collection_id"], []).append({
            "note": c["note"], "tag": c["tag"], "faction": c["faction"], "company": c["company"],
            "material": c["material"], "painted": bool(c["painted"]), "box": c["box"],
            "photo": _photo_ref(conn, writer, c["id"], photo) if photo else None,
        })
    entries, positions = [], {}
    rows = conn.execute(
        "SELECT c.id AS id, c.unit_uuid AS uuid, c.box AS box, c.notes AS notes, "
        "u.mul_id AS mul_id, u.chassis AS chassis, u.model AS model "
        "FROM collection c LEFT JOIN units u ON u.uuid = c.unit_uuid ORDER BY c.id"
    )
    for r in rows:
        positions[r["id"]] = len(entries)
        entries.append({
            "unit": _unit_ref(r), "box": r["box"], "notes": r["notes"], "minis": minis.get(r["id"], []),
        })
    return entries, positions


def _named(conn, table, row_id):
    if row_id is None:
        return None
    row = conn.execute(f"SELECT id, name FROM {table} WHERE id = ?", (row_id,)).fetchone()
    return {"id": row["id"], "name": row["name"]} if row else None


def _export_forces(conn, positions):
    result = []
    for f in conn.execute("SELECT * FROM forces ORDER BY id"):
        units = [
            {
                "entry": positions[u["collection_id"]],
                "as_unit": _lookup_unit(conn, u["as_uuid"]) if u["as_uuid"] else None,
                "qty": u["qty"],
            }
            for u in conn.execute(
                "SELECT collection_id, as_uuid, qty FROM force_units WHERE force_id = ? "
                "ORDER BY collection_id, as_uuid",
                (f["id"],),
            )
        ]
        result.append({
            "name": f["name"], "formation": f["formation"], "target_bv": f["target_bv"], "notes": f["notes"],
            "faction": _named(conn, "factions", f["faction_id"]),
            "era": _named(conn, "eras", f["era_id"]),
            "units": units,
        })
    return result


def _export_logos(conn, writer):
    return [
        {
            "name": r["name"],
            "file": writer.add_image("logos", _LOGO_EXT, r["content_type"], bytes(r["data"])),
            "content_type": r["content_type"],
            "source_title": r["source_title"],
            "source_url": r["source_url"],
        }
        for r in conn.execute(
            "SELECT name, content_type, data, source_title, source_url FROM company_logos ORDER BY key"
        )
    ]


def _export_colors(conn):
    return [
        {"name": r["name"], "color": r["color"]}
        for r in conn.execute("SELECT name, color FROM company_colors ORDER BY key")
    ]


def _write_bundle(conn, tmp_path):
    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
        writer = _Writer(zf)
        entries, positions = _export_entries(conn, writer)
        data = {
            "entries": entries,
            "forces": _export_forces(conn, positions),
            "company_logos": _export_logos(conn, writer),
            "company_colors": _export_colors(conn),
        }
        counts = {
            "entries": len(entries),
            "minis": sum(len(e["minis"]) for e in entries),
            "photos": sum(1 for e in entries for m in e["minis"] if m["photo"]),
            "forces": len(data["forces"]),
            "logos": len(data["company_logos"]),
            "colors": len(data["company_colors"]),
        }
        manifest = {
            "format": FORMAT,
            "version": VERSION,
            "exported_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "counts": counts,
        }
        writer.add_json(MANIFEST, manifest)
        writer.add_json(COLLECTION, data)
    return counts


def export_collection(conn, out_path):
    """Write the whole collection to a zip at `out_path` and return the manifest counts.

    Everything is read in one transaction, so a running server cannot change it halfway. The zip is
    built beside the target and moved into place only when complete.
    """
    tmp_path = out_path + ".part"
    conn.execute("BEGIN")
    try:
        counts = _write_bundle(conn, tmp_path)
        os.replace(tmp_path, out_path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    finally:
        conn.execute("ROLLBACK")
    return counts
