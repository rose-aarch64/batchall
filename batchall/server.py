"""Local web server: a JSON API plus the static UI in ``web/``.

Binds to loopback unless told otherwise. Mutating requests must send ``Content-Type: application/json``
(which browsers will not send cross-origin without a preflight). The one exception is the zip import,
which sends exactly ``application/zip``, a type that also needs a preflight cross-origin. The Host header must
name this machine (localhost, or the exact address the server was started on), which blocks
DNS-rebinding attempts. There is no login, so anyone who can reach a non-loopback address can
change the collection.
"""

import contextlib
import json
import mimetypes
import os
import re
import tempfile
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import (
    art, availability, boxes, builder, catalog, collection, colors, config, copies, db, details, export,
    formations, forces, logos, palette, photos, transfer,
)
from .kinds import KIND_LABELS, KINDS

MAX_BODY_BYTES = 14_000_000  # a mini photo is sent as base64, and the biggest one we keep is 8 MB

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
WILDCARD_HOSTS = {"0.0.0.0", "::", ""}

# Where cached artwork lives. make_server sets it; None means the default data folder.
art_cache_dir = None


class RawResponse:
    """A handler result that is sent as-is instead of as JSON (used for images)."""

    def __init__(self, data, content_type, cache_seconds=0, filename=None):
        self.data = data
        self.content_type = content_type
        self.cache_seconds = cache_seconds
        self.filename = filename  # a fixed name set by the handler, never user input


class ApiError(Exception):
    def __init__(self, message, status=HTTPStatus.BAD_REQUEST):
        super().__init__(message)
        self.status = status


def _bool(value):
    return str(value).lower() in ("1", "true", "yes", "on")


def _first(query, key, default=None):
    values = query.get(key)
    return values[0] if values and values[0] != "" else default


def _int(value, label):
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError(f"{label} must be a whole number")


# --- route handlers: each takes (conn, query, body, *path_args) and returns JSON data -----


def get_meta(conn, query, body):
    return {
        "catalog": catalog.status(conn),
        "box_catalog": conn.execute("SELECT COUNT(*) FROM boxes").fetchone()[0],
        "kinds": [{"key": k, "label": KIND_LABELS[k]} for k in KINDS],
        "formations": formations.describe_all(),
        "factions": availability.list_factions(conn),
        "eras": availability.list_eras(conn),
    }


def get_catalog_search(conn, query, body):
    return catalog.search(
        conn,
        _first(query, "q", ""),
        kind=_first(query, "kind"),
        limit=min(_int(_first(query, "limit", 25), "limit"), 100),
    )


def get_collection(conn, query, body):
    return collection.list_collection(
        conn,
        q=_first(query, "q"),
        kind=_first(query, "kind"),
        painted_only=_bool(_first(query, "painted_only", "")),
        faction=_first(query, "faction"),
        era=_first(query, "era"),
        tech_base=_first(query, "tech_base"),
        box=_first(query, "box"),
        tag=_first(query, "tag"),
        copy_faction=_first(query, "copy_faction"),
        copy_company=_first(query, "copy_company"),
        material=_first(query, "material"),
    )


def get_boxes(conn, query, body):
    return collection.list_boxes(conn)


def patch_copy(conn, query, body, copy_id):
    return copies.update(
        conn, int(copy_id), note=body.get("note"), tag=body.get("tag"),
        faction=body.get("faction"), company=body.get("company"),
        painted=body.get("painted"), box=body.get("box"), material=body.get("material"),
    )


MAX_BULK_MINIS = 5000


def _mini_ids(body):
    """The ``ids`` of a bulk request, checked: a non-empty list of whole numbers, not too long."""
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        raise ApiError("ids must be a non-empty list of mini ids")
    if len(ids) > MAX_BULK_MINIS:
        raise ApiError(f"at most {MAX_BULK_MINIS} minis can be changed in one request")
    if any(isinstance(i, bool) or not isinstance(i, int) for i in ids):
        raise ApiError("ids must be whole numbers")
    return ids


def patch_minis(conn, query, body):
    """Set the same fields on many minis at once. Nothing changes unless every id is valid."""
    updated = copies.update_many(
        conn, _mini_ids(body), note=body.get("note"), tag=body.get("tag"), faction=body.get("faction"),
        company=body.get("company"), painted=body.get("painted"), box=body.get("box"),
        material=body.get("material"),
    )
    return {"updated": updated}


def delete_minis(conn, query, body):
    """Remove many minis at once. Nothing is removed unless every id is valid."""
    return {"removed": copies.delete_many(conn, _mini_ids(body))}


def delete_mini(conn, query, body, copy_id):
    copies.delete_mini(conn, int(copy_id))
    return {"removed": int(copy_id)}


def post_copy_swap(conn, query, body, copy_id):
    if not body.get("unit_uuid"):
        raise ApiError("unit_uuid is required")
    return copies.swap(conn, int(copy_id), body["unit_uuid"])


def get_copy_tags(conn, query, body):
    return copies.list_tags(conn)


def get_copy_factions(conn, query, body):
    return copies.list_values(conn, "faction")


def get_copy_companies(conn, query, body):
    return copies.list_values(conn, "company")


def get_copy_materials(conn, query, body):
    return copies.list_values(conn, "material")


def post_collection(conn, query, body):
    uuid = body.get("unit_uuid")
    if not uuid:
        raise ApiError("unit_uuid is required")
    return collection.add(
        conn, uuid, qty=int(body.get("qty", 1)), painted=int(body.get("painted", 0)),
        notes=body.get("notes", ""), box=body.get("box", ""),
    )


def patch_collection(conn, query, body, entry_id):
    return collection.update(
        conn,
        int(entry_id),
        qty=body.get("qty"),
        painted=body.get("painted"),
        notes=body.get("notes"),
        box=body.get("box"),
    )


def delete_collection(conn, query, body, entry_id):
    collection.remove(conn, int(entry_id))
    return {"removed": int(entry_id)}


def get_box_catalog(conn, query, body):
    return boxes.search_boxes(
        conn, _first(query, "q", ""), limit=min(_int(_first(query, "limit", 15), "limit"), 50)
    )


def get_entry_boxes(conn, query, body, entry_id):
    return boxes.for_unit(conn, collection.get(conn, int(entry_id))["unit_uuid"])


def get_box_detail(conn, query, body, box_id):
    return boxes.get_box(conn, int(box_id))


def post_box_add(conn, query, body, box_id):
    only = body.get("only")
    if only is not None and not isinstance(only, dict):
        raise ApiError("only must be an object of item id to unit uuid or null")
    return boxes.add_box(conn, int(box_id), only=only)


def get_unit_art(conn, query, body, unit_uuid):
    found = art.get_art(conn, unit_uuid, cache=art_cache_dir)
    if found is None:
        raise ApiError("no art for this unit", HTTPStatus.NOT_FOUND)
    data, content_type = found
    return RawResponse(data, content_type, cache_seconds=86400)


def get_faction_icon(conn, query, body, faction_id):
    found = art.get_faction_icon(conn, int(faction_id), cache=art_cache_dir)
    if found is None:
        raise ApiError("no logo for this faction", HTTPStatus.NOT_FOUND)
    data, content_type = found
    return RawResponse(data, content_type, cache_seconds=86400)


def get_company_logos(conn, query, body):
    return logos.list_all(conn)


def get_company_logo_candidates(conn, query, body):
    try:
        return logos.candidates(_first(query, "name", ""))
    except OSError as exc:
        raise ApiError(f"could not reach Sarna: {exc}", HTTPStatus.BAD_GATEWAY)


def get_company_logo(conn, query, body):
    found = logos.get(conn, _first(query, "name", ""))
    if found is None:
        raise ApiError("no logo for this company", HTTPStatus.NOT_FOUND)
    data, content_type = found
    return RawResponse(data, content_type, cache_seconds=86400)


def put_company_logo(conn, query, body):
    try:
        return logos.save(conn, body.get("name"), body.get("image_url"), source_title=body.get("source_title") or "")
    except OSError as exc:
        raise ApiError(f"could not download the image: {exc}", HTTPStatus.BAD_GATEWAY)


def delete_company_logo(conn, query, body):
    if not logos.remove(conn, _first(query, "name", "")):
        raise ApiError("no logo for this company", HTTPStatus.NOT_FOUND)
    return {"removed": True}


def get_mini_photo(conn, query, body, copy_id):
    found = photos.get(conn, int(copy_id))
    if found is None:
        raise ApiError("this mini has no photo", HTTPStatus.NOT_FOUND)
    data, content_type = found
    return RawResponse(data, content_type, cache_seconds=86400)  # the page adds the photo's version to the address


def put_mini_photo(conn, query, body, copy_id):
    return photos.save(
        conn, int(copy_id), body.get("image"), body.get("width"), body.get("height"),
        zoom=body.get("zoom", 1), cx=body.get("cx", 0.5), cy=body.get("cy", 0.5),
    )


def patch_mini_photo(conn, query, body, copy_id):
    try:
        return photos.set_crop(conn, int(copy_id), body.get("zoom"), body.get("cx"), body.get("cy"))
    except LookupError as exc:
        raise ApiError(str(exc), HTTPStatus.NOT_FOUND)


def delete_mini_photo(conn, query, body, copy_id):
    if not photos.remove(conn, int(copy_id)):
        raise ApiError("this mini has no photo", HTTPStatus.NOT_FOUND)
    return {"removed": True}


def get_faction_colors(conn, query, body):
    return palette.faction_colors(conn, cache=art_cache_dir)


def get_company_colors(conn, query, body):
    return colors.list_all(conn)


def put_company_color(conn, query, body):
    return colors.save(conn, body.get("name"), body.get("color"))


def delete_company_color(conn, query, body):
    if not colors.remove(conn, _first(query, "name", "")):
        raise ApiError("no color for this company", HTTPStatus.NOT_FOUND)
    return {"removed": True}


def get_unit_detail(conn, query, body, unit_uuid):
    unit = details.get(conn, unit_uuid)
    if unit is None:
        raise ApiError("no such unit", HTTPStatus.NOT_FOUND)
    return unit


def get_variants(conn, query, body, entry_id):
    return collection.variants(conn, int(entry_id))


def post_swap(conn, query, body, entry_id):
    if not body.get("unit_uuid"):
        raise ApiError("unit_uuid is required")
    return collection.swap(conn, int(entry_id), body["unit_uuid"])


def post_import(conn, query, body):
    return collection.import_text(
        conn, body.get("text", ""), painted=bool(body.get("painted")), box=body.get("box", ""),
        mode=body.get("mode") or "name",
    )


def post_build(conn, query, body):
    mix = body.get("mix")
    return builder.build(
        conn,
        target_bv=_int(body.get("target_bv"), "target_bv"),
        formation=body.get("formation") or "lance",
        size=int(body["size"]) if body.get("size") else None,
        mix=formations.parse_mix(mix) if isinstance(mix, str) and mix else None,
        faction=body.get("faction") or None,
        era=body.get("era") or None,
        tech_base=body.get("tech_base") or None,
        painted_only=bool(body.get("painted_only")),
        weights=body.get("weights"),
        exclude=body.get("exclude"),
        slack_pct=float(body.get("slack_pct", 3.0)),
        variants=min(int(body.get("variants", 1)), 5),
        seed=body.get("seed"),
        box=body.get("box") or None,
    )


def get_forces(conn, query, body):
    return forces.list_forces(conn)


def post_force(conn, query, body):
    return forces.save(
        conn,
        body.get("name"),
        body.get("formation") or "lance",
        body.get("units") or [],
        target_bv=body.get("target_bv"),
        faction_id=body.get("faction_id"),
        era_id=body.get("era_id"),
        notes=body.get("notes", ""),
    )


def put_force(conn, query, body, force_id):
    return forces.save(
        conn,
        body.get("name"),
        body.get("formation") or "lance",
        body.get("units") or [],
        target_bv=body.get("target_bv"),
        faction_id=body.get("faction_id"),
        era_id=body.get("era_id"),
        notes=body.get("notes", ""),
        force_id=int(force_id),
    )


def get_force_export(conn, query, body, force_id):
    return export.export(forces.get(conn, int(force_id)))


def delete_force(conn, query, body, force_id):
    forces.delete(conn, int(force_id))
    return {"deleted": int(force_id)}


def get_auth_me(conn, query, body):
    # The local server has no accounts. The page asks this first and treats the answer as "no sign-in".
    return {"mode": "local"}


# One zip export or import runs at a time. A zip is held on disk or in memory while it is worked on.
transfer_slot = threading.Lock()

UPLOAD_CHUNK_BYTES = 1_000_000


def receive_upload(read, length, content_type, limit):
    """Stream a zip request body to a temporary file and return its path. The caller deletes the file."""
    media_type = (content_type or "").split(";")[0].strip().lower()
    if media_type != "application/zip":
        raise ApiError("request body must be application/zip", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
    if not length or length < 0:
        raise ApiError("a zip file is required", HTTPStatus.LENGTH_REQUIRED)
    if length > limit:
        raise ApiError("the zip file is too large", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".zip")
    try:
        with handle:
            remaining = length
            while remaining:
                chunk = read(min(UPLOAD_CHUNK_BYTES, remaining))
                if not chunk:
                    raise ApiError("the upload ended early")
                remaining -= len(chunk)
                if length - remaining > limit:
                    raise ApiError("the zip file is too large", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                handle.write(chunk)
    except BaseException:
        os.unlink(handle.name)
        raise
    return handle.name


def _take_transfer_slot():
    if not transfer_slot.acquire(blocking=False):
        raise ApiError("another import or export is running", HTTPStatus.TOO_MANY_REQUESTS)


def get_collection_export(conn, query, body):
    _take_transfer_slot()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "collection.zip")
            transfer.export_collection(conn, path)
            with open(path, "rb") as f:
                data = f.read()
    finally:
        transfer_slot.release()
    return RawResponse(data, "application/zip", filename="batchall-collection.zip")


def post_collection_import(conn, query, body):
    _take_transfer_slot()
    try:
        return transfer.import_collection(
            conn, body["zip_path"],
            dry_run=_bool(_first(query, "dry_run", "")),
            skip_unresolved=_bool(_first(query, "skip_unresolved", "")),
        )
    finally:
        transfer_slot.release()


# Handlers that take a streamed zip body instead of JSON, with the byte limit for each.
UPLOAD_ROUTES = {post_collection_import: transfer.MAX_ZIP_BYTES}


ROUTES = [
    ("GET", r"/api/auth/me", get_auth_me),
    ("GET", r"/api/meta", get_meta),
    ("GET", r"/api/catalog/search", get_catalog_search),
    ("GET", r"/api/collection", get_collection),
    ("GET", r"/api/collection/export", get_collection_export),
    ("GET", r"/api/boxes", get_boxes),
    ("GET", r"/api/collection/(\d+)/boxes", get_entry_boxes),
    ("GET", r"/api/box-catalog", get_box_catalog),
    ("GET", r"/api/box-catalog/(\d+)", get_box_detail),
    ("POST", r"/api/box-catalog/(\d+)/add", post_box_add),
    ("GET", r"/api/art/([^/]+)", get_unit_art),
    ("GET", r"/api/faction-icon/(\d+)", get_faction_icon),
    ("GET", r"/api/company-logos", get_company_logos),
    ("GET", r"/api/company-logos/candidates", get_company_logo_candidates),
    ("GET", r"/api/company-logos/image", get_company_logo),
    ("PUT", r"/api/company-logos", put_company_logo),
    ("DELETE", r"/api/company-logos", delete_company_logo),
    ("GET", r"/api/minis/(\d+)/photo", get_mini_photo),
    ("PUT", r"/api/minis/(\d+)/photo", put_mini_photo),
    ("PATCH", r"/api/minis/(\d+)/photo", patch_mini_photo),
    ("DELETE", r"/api/minis/(\d+)/photo", delete_mini_photo),
    ("GET", r"/api/faction-colors", get_faction_colors),
    ("GET", r"/api/company-colors", get_company_colors),
    ("PUT", r"/api/company-colors", put_company_color),
    ("DELETE", r"/api/company-colors", delete_company_color),
    ("GET", r"/api/units/([^/]+)", get_unit_detail),
    ("GET", r"/api/collection/(\d+)/variants", get_variants),
    ("POST", r"/api/collection/(\d+)/swap", post_swap),
    ("PATCH", r"/api/copies/(\d+)", patch_copy),
    ("PATCH", r"/api/minis", patch_minis),
    ("DELETE", r"/api/minis", delete_minis),
    ("POST", r"/api/copies/(\d+)/swap", post_copy_swap),
    ("GET", r"/api/copy-tags", get_copy_tags),
    ("GET", r"/api/copy-factions", get_copy_factions),
    ("GET", r"/api/copy-companies", get_copy_companies),
    ("GET", r"/api/copy-materials", get_copy_materials),
    ("DELETE", r"/api/minis/(\d+)", delete_mini),
    ("POST", r"/api/collection", post_collection),
    ("PATCH", r"/api/collection/(\d+)", patch_collection),
    ("DELETE", r"/api/collection/(\d+)", delete_collection),
    ("POST", r"/api/collection/import", post_collection_import),
    ("POST", r"/api/import", post_import),
    ("POST", r"/api/build", post_build),
    ("GET", r"/api/forces", get_forces),
    ("POST", r"/api/forces", post_force),
    ("GET", r"/api/forces/(\d+)/export", get_force_export),
    ("PUT", r"/api/forces/(\d+)", put_force),
    ("DELETE", r"/api/forces/(\d+)", delete_force),
]
ROUTES = [(m, re.compile(f"^{p}$"), h) for m, p, h in ROUTES]

# Handlers whose first path group is the id of a row in one of the user's own tables. The hosted API
# checks that the row exists in the signed-in user's database before calling the handler.
OWNED_ID_ROUTES = {
    get_entry_boxes: "collection",
    get_variants: "collection",
    post_swap: "collection",
    patch_collection: "collection",
    delete_collection: "collection",
    patch_copy: "copies",
    post_copy_swap: "copies",
    delete_mini: "copies",
    get_mini_photo: "copies",
    put_mini_photo: "copies",
    patch_mini_photo: "copies",
    delete_mini_photo: "copies",
    get_force_export: "forces",
    put_force: "forces",
    delete_force: "forces",
}

# Handlers whose id names a row of the shared catalog, the same for every user.
SHARED_ID_ROUTES = frozenset({get_box_detail, post_box_add, get_faction_icon})


class Handler(BaseHTTPRequestHandler):
    server_version = "batchall/0.1"

    def log_message(self, fmt, *args):  # keep the terminal quiet
        pass

    # -- plumbing --

    def _host_ok(self):
        try:
            host = urlparse("//" + (self.headers.get("Host") or "")).hostname
        except ValueError:
            return False
        return host in self.server.allowed_hosts

    def _send_json(self, data, status=HTTPStatus.OK):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _send_raw(self, raw):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", raw.content_type)
        self.send_header("Content-Length", str(len(raw.data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if raw.filename:
            self.send_header("Content-Disposition", f'attachment; filename="{raw.filename}"')
        # An image opened on its own page (an SVG could carry script) gets no script, no network and no origin.
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; sandbox")
        self.send_header(
            "Cache-Control", f"private, max-age={raw.cache_seconds}" if raw.cache_seconds else "no-store"
        )
        self.end_headers()
        self.wfile.write(raw.data)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        if length > MAX_BODY_BYTES:
            raise ApiError("request body is too large", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ApiError("request body must be application/json", HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        try:
            body = json.loads(self.rfile.read(length))
        except json.JSONDecodeError:
            raise ApiError("request body is not valid JSON")
        if not isinstance(body, dict):
            raise ApiError("request body must be a JSON object")
        return body

    def _dispatch(self, method):
        if not self._host_ok():
            return self._send_json({"error": "forbidden host"}, HTTPStatus.FORBIDDEN)
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/"):
            return self._api(method, path, parse_qs(parsed.query))
        if method != "GET":
            return self._send_json({"error": "method not allowed"}, HTTPStatus.METHOD_NOT_ALLOWED)
        return self._static(path)

    def _api(self, method, path, query):
        matched_path = False
        for route_method, pattern, handler in ROUTES:
            m = pattern.match(path)
            if not m:
                continue
            matched_path = True
            if route_method != method:
                continue
            conn = db.connect(self.server.db_path)
            upload_path = None
            try:
                if handler in UPLOAD_ROUTES:
                    # The server speaks HTTP/1.0, so the connection closes after each response and
                    # an upload refused before its body is read cannot leak into the next request.
                    upload_path = receive_upload(
                        self.rfile.read, int(self.headers.get("Content-Length") or 0),
                        self.headers.get("Content-Type", ""), UPLOAD_ROUTES[handler],
                    )
                    body = {"zip_path": upload_path}
                else:
                    body = self._read_body() if method in ("POST", "PUT", "PATCH", "DELETE") else {}
                result = handler(conn, query, body, *m.groups())
                if isinstance(result, RawResponse):
                    return self._send_raw(result)
                return self._send_json(result)
            except ApiError as exc:
                return self._send_json({"error": str(exc)}, exc.status)
            except (ValueError, KeyError, TypeError) as exc:
                return self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            finally:
                try:
                    conn.close()
                finally:
                    if upload_path:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(upload_path)
        status = HTTPStatus.METHOD_NOT_ALLOWED if matched_path else HTTPStatus.NOT_FOUND
        return self._send_json({"error": "no such endpoint"}, status)

    def _static(self, path):
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        target = (config.WEB_DIR / rel).resolve()
        if config.WEB_DIR.resolve() not in target.parents or not target.is_file():
            return self._send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        data = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8" if ctype.startswith("text/") or ctype.endswith("javascript") else ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")


def make_server(port=config.DEFAULT_PORT, host="127.0.0.1", db_path=None, art_dir=None):
    global art_cache_dir
    art_cache_dir = art_dir
    server = ThreadingHTTPServer((host, port), Handler)
    server.db_path = db_path
    # Started on a specific address (a LAN address, to reach it from a phone), the server also answers
    # to that address. A wildcard bind names none, so only localhost works there.
    named = host.lower() if host and host not in WILDCARD_HOSTS else None
    server.allowed_hosts = LOCAL_HOSTS | ({named} if named else set())
    return server


def server_url(host, port):
    """The address to open for a server started with `host`. A wildcard or loopback bind is opened as
    localhost, since that is the only name a wildcard bind accepts; any other host is shown as given."""
    name = (host or "").lower()
    if name in WILDCARD_HOSTS or name in LOCAL_HOSTS:
        name = "localhost"
    elif ":" in name:
        name = f"[{name}]"  # an IPv6 address
    return f"http://{name}:{port}/"


def serve(port=config.DEFAULT_PORT, host="127.0.0.1", db_path=None, art_dir=None):
    conn = db.connect(db_path)
    try:
        catalog.fill_missing_faction_icons(conn)  # databases from before logos were stored get them without a re-import
    finally:
        conn.close()
    server = make_server(port, host, db_path, art_dir)
    print(f"Batchall running at {server_url(host, server.server_address[1])}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
