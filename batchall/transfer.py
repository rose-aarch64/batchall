"""Collection zip transfer: safe reading of a Batchall bundle.

A bundle holds `manifest.json`, `collection.json`, `photos/<n>.<ext>` and
`logos/<n>.<ext>`. Members are read into memory and never extracted to disk.
Size caps are enforced while reading, never from zip headers alone.
"""

import datetime
import json
import os
import re
import struct
import zipfile
import zlib

from . import collection, colors, logos, photos

FORMAT = "batchall-collection"
VERSION = 1

MAX_MEMBERS = 20_000
MAX_JSON_BYTES = 64_000_000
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


_EOCD = struct.Struct("<4s4H2LH")
_EOCD_SIG = b"PK\x05\x06"
_EOCD64 = struct.Struct("<4sQ2H2L4Q")
_EOCD64_SIG = b"PK\x06\x06"
_LOCATOR = struct.Struct("<4sLQL")
_LOCATOR_SIG = b"PK\x06\x07"
# A central directory entry is 46 fixed bytes plus its name, extra field and comment. Bundle names
# are under 30 bytes and archivers add well under 200 bytes of extra fields, so this is generous.
_MAX_ENTRY_BYTES = 300


def _directory_extent(f):
    """`(entries, size)` of the central directory as the end records declare it, or None.

    Finds the records the way `zipfile` does, so the size checked here is the size it will read.
    """
    f.seek(0, os.SEEK_END)
    file_size = f.tell()
    if file_size < _EOCD.size:
        return None
    start = max(file_size - (1 << 16) - _EOCD.size, 0)
    f.seek(start)
    tail = f.read()
    pos = len(tail) - _EOCD.size
    if not (tail.startswith(_EOCD_SIG, pos) and tail.endswith(b"\0\0")):
        pos = tail.rfind(_EOCD_SIG)
        if pos < 0 or len(tail) - pos < _EOCD.size:
            return None
    fields = _EOCD.unpack_from(tail, pos)
    entries, size = max(fields[3], fields[4]), fields[5]
    at = start + pos
    if at < _LOCATOR.size:
        return entries, size
    f.seek(at - _LOCATOR.size)
    sig, _disk, record_at, _disks = _LOCATOR.unpack(f.read(_LOCATOR.size))
    if sig != _LOCATOR_SIG:
        return entries, size
    before = at - _LOCATOR.size - _EOCD64.size
    for offset in (record_at, before):
        if 0 <= offset <= before:
            f.seek(offset)
            record = f.read(_EOCD64.size)
            if record.startswith(_EOCD64_SIG):
                fields = _EOCD64.unpack(record)
                return max(fields[6], fields[7]), fields[8]
    return None


def _check_directory(path):
    """Refuse a zip whose central directory is too big before `zipfile` parses it into memory."""
    with open(path, "rb") as f:
        extent = _directory_extent(f)
    if extent is None:
        raise TransferError(_INVALID)
    entries, size = extent
    if entries > MAX_MEMBERS or size > MAX_MEMBERS * _MAX_ENTRY_BYTES:
        raise TransferError("zip has too many files")


def open_bundle(path):
    """Open and validate a bundle; raise TransferError if it is unsafe."""
    _check_directory(path)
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


_MINI_TEXT = ("note", "tag", "faction", "company", "material", "box")
_PHOTO_FILE = re.compile(r"photos/\d+\.(jpg|png|webp)")
_MAX_INT = 2**31 - 1
_LOGO_FILE = re.compile(r"logos/\d+\.(png|jpg|gif|webp|svg)")


def _shape(value, kind, what):
    if not isinstance(value, kind) or isinstance(value, bool):
        raise TransferError(f"collection.json has a malformed {what}")
    return value


def _optional(value, kind, what):
    return None if value is None else _shape(value, kind, what)


class _Importer:
    """Writes one bundle into a database. Runs inside the caller's transaction and never commits.

    `entry_ids[n]` is the destination `collection.id` for the zip's entry at position `n`, or None
    for an entry that was skipped as unresolved. Force units refer to entries by that position.
    """

    def __init__(self, conn, bundle):
        self.conn = conn
        self.bundle = bundle
        self.added = {"entries": 0, "minis": 0, "photos": 0, "forces": 0, "logos": 0, "colors": 0}
        self.unresolved = []
        self.warnings = []
        self.entry_ids = []
        self._uuids = set()
        self._by_mul = {}
        self._by_name = {}
        for r in conn.execute("SELECT uuid, mul_id, chassis, model FROM units"):
            self._uuids.add(r["uuid"])
            if r["mul_id"] is not None:
                self._by_mul.setdefault(int(r["mul_id"]), []).append(r["uuid"])
            self._by_name.setdefault(self._name_key(r["chassis"], r["model"]), []).append(r["uuid"])

    @staticmethod
    def _name_key(chassis, model):
        return collection._norm(f"{chassis or ''} {model or ''}".strip())

    def resolve(self, ref):
        """`(uuid, None)` for a unit reference found in this catalog, or `(None, reason)`."""
        _shape(ref, dict, "unit")
        uuid = _shape(ref["uuid"], str, "unit uuid")
        mul_id = _optional(ref["mul_id"], int, "unit MUL id")
        chassis = _optional(ref["chassis"], str, "unit chassis")
        model = _optional(ref["model"], str, "unit model")
        if uuid in self._uuids:
            return uuid, None
        shared = None
        if mul_id is not None:
            hits = self._by_mul.get(mul_id, [])
            if len(hits) == 1:
                return hits[0], None
            if hits:  # several units share it: never pick one, let the name decide
                shared = f"MUL id {mul_id} is shared by several units in this catalog and "
        if chassis is None and model is None:
            if shared:
                return None, shared + "the unit has no name to tell them apart"
            return None, "the unit is known only by a uuid that is not in this catalog"
        hits = self._by_name.get(self._name_key(chassis, model), [])
        if len(hits) == 1:
            return hits[0], None
        if shared:
            return None, shared + ("the name matches several units too" if hits else "the name matches no unit")
        if hits:
            return None, "the name matches several units in this catalog"
        return None, "no unit in this catalog matches"

    @staticmethod
    def unit_name(ref):
        name = f"{ref['chassis'] or ''} {ref['model'] or ''}".strip()
        return name or ref["uuid"]

    def import_entries(self, entries):
        for entry in _shape(entries, list, "entry list"):
            _shape(entry, dict, "entry")
            minis = _shape(entry["minis"], list, "mini list")
            for mini in minis:
                self._check_mini(mini)
            box = _shape(entry["box"], str, "entry box")
            notes = _shape(entry["notes"], str, "entry notes")
            uuid, reason = self.resolve(entry["unit"])
            if uuid is None:
                self.unresolved.append({
                    "kind": "entry", "name": self.unit_name(entry["unit"]), "qty": len(minis), "reason": reason,
                })
                self.entry_ids.append(None)
                continue
            entry_id = self._entry_for(uuid, box, notes, self.unit_name(entry["unit"]))
            for mini in minis:
                self._insert_mini(entry_id, mini)
            collection.recount(self.conn, entry_id)
            self.entry_ids.append(entry_id)

    def _entry_for(self, uuid, box, notes, name):
        """The destination entry for a unit. An owned unit keeps its own box and notes, with a warning."""
        row = self.conn.execute("SELECT id, box, notes FROM collection WHERE unit_uuid = ?", (uuid,)).fetchone()
        if row is not None:
            for field, value in (("box", box), ("notes", notes)):
                if value and value != row[field]:
                    self.warnings.append(
                        f"{name}: {field} {value!r} from the zip was not applied, "
                        f"the unit is already owned with {field} {row[field]!r}"
                    )
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO collection (unit_uuid, qty, painted, notes, box) VALUES (?, 0, 0, ?, ?)",
            (uuid, notes, box),
        )
        self.added["entries"] += 1
        return cur.lastrowid

    @staticmethod
    def _check_mini(mini):
        _shape(mini, dict, "mini")
        for field in _MINI_TEXT:
            _shape(mini[field], str, f"mini {field}")
        if not isinstance(mini["painted"], bool):
            raise TransferError("collection.json has a malformed mini painted")
        photo = _optional(mini["photo"], dict, "mini photo")
        if photo is not None and not _PHOTO_FILE.fullmatch(_shape(photo["file"], str, "photo file")):
            raise TransferError("collection.json has a malformed photo file")

    def _insert_mini(self, entry_id, mini):
        cur = self.conn.execute(
            "INSERT INTO copies (collection_id, note, tag, faction, company, material, painted, box) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (entry_id, *(mini[f] for f in _MINI_TEXT[:5]), int(mini["painted"]), mini["box"]),
        )
        self.added["minis"] += 1
        photo = mini["photo"]
        if photo is None:
            return
        data = self.bundle.read(photo["file"], photos.MAX_BYTES)
        prepared = photos.prepare(data, photo["width"], photo["height"], photo["zoom"], photo["cx"], photo["cy"])
        photos.store(self.conn, cur.lastrowid, prepared)
        self.added["photos"] += 1

    def _named_id(self, table, ref, force_name, what):
        """The destination id of a faction or era found by exact name, or None with a warning."""
        if ref is None:
            return None
        _shape(ref, dict, f"force {what}")
        name = _shape(ref["name"], str, f"force {what} name")
        rows = self.conn.execute(f"SELECT id FROM {table} WHERE name = ?", (name,)).fetchall()
        if len(rows) == 1:
            return rows[0]["id"]
        self.warnings.append(f"Force {force_name!r}: {what} {name!r} not found in this catalog, left blank")
        return None

    def _proxy_uuid(self, entry_id, as_unit, qty, force_name):
        """The proxy variant to keep for a force unit, '' to field it as owned.

        A proxy that cannot be kept is listed as unresolved, so by default it blocks the import.
        """
        if as_unit is None:
            return ""
        uuid, _reason = self.resolve(as_unit)
        own = self.conn.execute(
            "SELECT c.unit_uuid AS uuid, u.chassis AS chassis, u.model AS model "
            "FROM collection c JOIN units u ON u.uuid = c.unit_uuid WHERE c.id = ?",
            (entry_id,),
        ).fetchone()
        if uuid == own["uuid"]:
            return ""
        if uuid is None:
            reason = "the proxy unit is not in this catalog"
        elif uuid not in {v["uuid"] for v in collection.variants(self.conn, entry_id)}:
            reason = "the proxy unit is not a variant available for the owned unit"
        else:
            return uuid
        name = self.unit_name(as_unit)
        self.unresolved.append({"kind": "force_unit", "name": name, "qty": qty, "reason": reason})
        self.warnings.append(
            f"Force {force_name!r}: {name} is not a variant available for "
            f"{self.unit_name(own)}, fielded as owned"
        )
        return ""

    def import_forces(self, forces):
        for force in _shape(forces, list, "force list"):
            _shape(force, dict, "force")
            name = _shape(force["name"], str, "force name")
            formation = _shape(force["formation"], str, "force formation")
            target_bv = _optional(force["target_bv"], int, "force target BV")
            if target_bv is not None and not 0 <= target_bv <= _MAX_INT:
                raise TransferError("collection.json has a force target BV out of range")
            notes = _shape(force["notes"], str, "force notes")
            faction_id = self._named_id("factions", force["faction"], name, "faction")
            era_id = self._named_id("eras", force["era"], name, "era")
            merged = {}
            for unit in _shape(force["units"], list, "force unit list"):
                _shape(unit, dict, "force unit")
                position = _shape(unit["entry"], int, "force unit entry")
                qty = _shape(unit["qty"], int, "force unit quantity")
                if not 0 <= position < len(self.entry_ids):
                    raise TransferError("collection.json has a malformed force unit entry")
                if not 1 <= qty <= _MAX_INT:
                    raise TransferError("collection.json has a force unit quantity out of range")
                entry_id = self.entry_ids[position]
                if entry_id is None:
                    self.warnings.append(f"Force {name!r}: a unit was dropped because its entry was skipped")
                    continue
                key = (entry_id, self._proxy_uuid(entry_id, unit["as_unit"], qty, name))
                merged[key] = merged.get(key, 0) + qty
            if not merged:
                self.warnings.append(f"Force {name!r} was skipped because none of its units were imported")
                continue
            cur = self.conn.execute(
                "INSERT INTO forces (name, formation, target_bv, faction_id, era_id, notes) VALUES (?, ?, ?, ?, ?, ?)",
                (name, formation, target_bv, faction_id, era_id, notes),
            )
            for (entry_id, as_uuid), qty in merged.items():
                self.conn.execute(
                    "INSERT INTO force_units (force_id, collection_id, as_uuid, qty) VALUES (?, ?, ?, ?)",
                    (cur.lastrowid, entry_id, as_uuid, qty),
                )
            self.added["forces"] += 1

    def import_logos(self, items):
        for item in _shape(items, list, "logo list"):
            _shape(item, dict, "logo")
            name = _shape(item["name"], str, "logo name")
            key = logos.key_of(name)
            source_title = _shape(item["source_title"], str, "logo source title")
            source_url = _shape(item["source_url"], str, "logo source URL")
            file = _shape(item["file"], str, "logo file")
            if not key or not _LOGO_FILE.fullmatch(file):
                raise TransferError("collection.json has a malformed logo")
            if self.conn.execute("SELECT 1 FROM company_logos WHERE key = ?", (key,)).fetchone():
                self.warnings.append(f"Logo {name.strip()!r} was skipped because one already exists for that company")
                continue
            data = self.bundle.read(file, logos.MAX_BYTES)
            content_type = logos.check_bytes(data)
            self.conn.execute(
                "INSERT INTO company_logos (key, name, content_type, data, source_title, source_url) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key, name.strip(), content_type, data, source_title, source_url),
            )
            self.added["logos"] += 1

    def import_colors(self, items):
        for item in _shape(items, list, "color list"):
            _shape(item, dict, "color")
            name = _shape(item["name"], str, "color name")
            key = colors.key_of(name)
            if not key:
                raise TransferError("collection.json has a malformed color")
            color = colors.normalize(item["color"])
            if self.conn.execute("SELECT 1 FROM company_colors WHERE key = ?", (key,)).fetchone():
                self.warnings.append(f"Color for {name.strip()!r} was skipped because one already exists")
                continue
            self.conn.execute(
                "INSERT INTO company_colors (key, name, color) VALUES (?, ?, ?)", (key, name.strip(), color)
            )
            self.added["colors"] += 1

    def run(self, data, skip_unresolved):
        """Write everything; return True if the result may be committed."""
        self.import_entries(data["entries"])
        self.import_forces(data["forces"])
        self.import_logos(data["company_logos"])
        self.import_colors(data["company_colors"])
        return skip_unresolved or not self.unresolved


def import_collection(conn, zip_path, dry_run=False, skip_unresolved=False):
    """Add the collection in a Batchall zip to `conn`, all in one transaction.

    Each entry's unit is matched by uuid, then by MUL id, then by normalized chassis and model, each
    only when it finds exactly one unit. A force unit's proxy variant must resolve the same way and be
    a variant of its entry. With any entry or force unit unresolved nothing is written, unless
    `skip_unresolved` is set, in which case the rest is imported and such force units are fielded as
    owned. `dry_run` runs the same code and rolls it back. `added` counts what was written, or what
    would be written for a dry run; it is all zeros when unresolved items block the import. Malformed input raises TransferError and leaves
    nothing behind.

    `conn` must not have a transaction open: the import begins its own.
    """
    if conn.in_transaction:
        raise RuntimeError("import_collection needs a connection with no open transaction")
    with open_bundle(zip_path) as bundle:
        conn.execute("BEGIN")
        try:
            importer = _Importer(conn, bundle)
            allowed = importer.run(bundle.data, skip_unresolved)
            imported = allowed and not dry_run
            if imported:
                conn.commit()
            else:
                conn.rollback()
        except BaseException as exc:
            conn.rollback()
            if isinstance(exc, TransferError):
                raise
            if isinstance(exc, photos.PhotoError):
                raise TransferError(f"a mini's photo is not acceptable: {exc}") from None
            if isinstance(exc, logos.LogoError):
                raise TransferError(f"a logo is not acceptable: {exc}") from None
            if isinstance(exc, colors.ColorError):
                raise TransferError(f"a company color is not acceptable: {exc}") from None
            if isinstance(exc, (KeyError, TypeError, AttributeError, ValueError, OverflowError)):
                raise TransferError("collection.json is not shaped as expected") from exc
            raise
    added = importer.added if allowed else dict.fromkeys(importer.added, 0)
    return {
        "imported": imported,
        "dry_run": dry_run,
        "added": added,
        "unresolved": importer.unresolved,
        "warnings": importer.warnings,
    }
