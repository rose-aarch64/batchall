# Collection Zip Export and Import Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Export one account's whole collection (minis, photos, logos, colors, forces) to a single `.zip`, and import that zip into another Batchall instance, through the CLI first and then the UI.

**Architecture:** One standard-library module, `batchall/transfer.py`, builds and reads the zip. The CLI, the single-user server and the hosted Django adapter are thin callers of it. Import runs in a single SQLite transaction and writes rows with its own SQL, because the existing helpers (`collection.add`, `photos.save`, `colors.save`) each commit on their own and would break atomicity.

**Tech Stack:** Python 3.12 standard library (`zipfile`, `sqlite3`, `unittest`), Django for the hosted adapter, plain JS in `web/app.js`.

**Spec:** `docs/superpowers/specs/2026-11-26-collection-zip-transfer-design.md`

## Global Constraints

- Standard library only. No new dependency.
- Zip layout, exact member names: `manifest.json`, `collection.json`, `photos/<n>.<ext>` (ext `jpg`, `png` or `webp`), `logos/<n>.<ext>` (ext `png`, `jpg`, `gif`, `webp` or `svg`). `<n>` is a number local to the zip. Nothing else is ever read. Members are never extracted to disk.
- `manifest.json`: `{"format": "batchall-collection", "version": 1, "exported_at": ISO-8601 UTC, "counts": {"entries", "minis", "photos", "forces", "logos", "colors"}}`.
- Source database ids are never written to the zip. Cross-references use positions in arrays.
- Caps, as module constants in `transfer.py`: `MAX_MEMBERS = 20_000`, `MAX_JSON_BYTES = 64_000_000`, per photo `photos.MAX_BYTES` (8,000,000), per logo `logos.MAX_BYTES` (2,000,000), `MAX_TOTAL_BYTES = 2_000_000_000`. Upload limit `MAX_ZIP_BYTES = 1_000_000_000`. Caps are enforced while reading, not from zip headers.
- Unit matching order: catalog uuid, then `mul_id` (exactly one match), then normalized chassis+model via `collection._norm` (exactly one match). Never guess.
- Import is all or nothing by default. `skip_unresolved` imports the rest. `dry_run` writes nothing.
- Add alongside, never overwrite. An owned unit keeps its entry `box` and `notes`.
- Catalog data, unit art, faction icons and the box catalog are never exported.
- Tests are stdlib `unittest`. Run `python3 -m unittest discover -s tests` and, for hosted, `.venv/bin/python manage.py test hosted`.
- Code, comments, docs and commit messages stay professional. Commit messages are short and imperative, as in `git log`. Do not add `Co-Authored-By` or any other attribution trailer to commits (the owner's CLAUDE.md forbids it).
- Create and change files with the Write and Edit tools, never through shell redirects or `sed -i`.

## Review Focus

Failure modes the spec implies that no single requirement names, most likely to bite first. Each has a test in the task that owns the code.

1. **A bad value found halfway through an import.** A tampered `collection.json` (photo zoom `0`, a photo member that is not an image) must leave zero rows behind. Task 4.
2. **A zip that lies about sizes.** A member whose header says 10 bytes but inflates past its cap must stop at the cap. Task 2.
3. **An empty collection.** Export gives a valid zip, import of it is a no-op, not an error. Tasks 3 and 4.
4. **Awkward text.** Emoji, quotes, newlines and non-Latin characters in notes, company names and box labels survive the round trip. Task 4.
5. **The same zip imported twice.** Minis double and forces duplicate, by design. A test pins this so nobody "fixes" it silently. Task 4.

---

## Stage 1: core and CLI

### Task 1: Image checks that do not commit

**Files:**
- Modify: `batchall/photos.py`, `batchall/logos.py`
- Test: `tests/test_mini_photos.py`, `tests/test_company_logos.py`

**Interfaces:**
- Produces, in `photos.py`:
  - `prepare(data: bytes, width, height, zoom=1, cx=0.5, cy=0.5) -> dict` with keys `data, content_type, width, height, zoom, cx, cy`. Raises `PhotoError` for size over `MAX_BYTES`, a type outside `ALLOWED_TYPES`, or any number outside the ranges `save` already enforces.
  - `store(conn, copy_id: int, prepared: dict) -> None`. Runs the same upsert `save` runs today. Does not commit and does not check the mini exists.
- Produces, in `logos.py`: `check_bytes(data: bytes) -> str`. Returns the content type from `sniff`. Raises `LogoError` when over `MAX_BYTES` or when `sniff` returns None.
- `photos.save` and `_decode` keep their signatures and behavior and are rebuilt on top of `prepare` and `store`.

- [ ] **Step 1: Write failing tests.** In `tests/test_mini_photos.py`: `test_prepare_returns_the_checked_fields` (JPEG bytes, zoom 2.5 gives `content_type == "image/jpeg"` and the numbers unchanged); `test_prepare_rejects_a_non_image_and_a_bad_crop` (`PhotoError` for `b"hello"`, for `zoom=0`, for `cx=1.5`); `test_store_does_not_commit` (call `store` on a mini, then `conn.rollback()`, and `photos.get` returns None). In `tests/test_company_logos.py`: `test_check_bytes_returns_the_type_and_rejects_unsafe_svg` (PNG signature gives `"image/png"`, an SVG containing `<script` raises `LogoError`, 2,000,001 bytes of PNG raises).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_mini_photos tests.test_company_logos` (from the repo root, with `tests/` on the path as the existing runs do). Expected: the new tests fail with `AttributeError`.
- [ ] **Step 3: Implement** `prepare`, `store` and `check_bytes` as specified. Move the body of `save`'s validation into `prepare` and its `INSERT ... ON CONFLICT` into `store`. `save` becomes: decode base64, `prepare`, `_check_copy`, `with conn: store(...)`, return `get_summary`.
- [ ] **Step 4: Run** the full suite `python3 -m unittest discover -s tests`. Expected: all pass, including every existing photo and logo test.
- [ ] **Step 5: Commit** `Split photo and logo checks from their commits`.

### Task 2: Reading a bundle safely

**Files:**
- Create: `batchall/transfer.py`
- Test: `tests/test_transfer_bundle.py`

**Interfaces:**
- Produces in `transfer.py`: constants `FORMAT`, `VERSION`, the caps from Global Constraints; `class TransferError(ValueError)`; and
  - `class Bundle`: a context manager. Attributes `manifest: dict`, `data: dict` (parsed `collection.json`). Method `read(name: str, limit: int) -> bytes`.
  - `open_bundle(path) -> Bundle`.
- `open_bundle` raises `TransferError` for: not a zip, encrypted members, duplicate member names, more than `MAX_MEMBERS` members, declared total size over `MAX_TOTAL_BYTES`, `collection.json` or `manifest.json` missing, `manifest["format"] != FORMAT`, `manifest["version"] > VERSION`, or a `collection.json` that is not a JSON object.
- `read(name, limit)` raises `TransferError` when `name` does not match one of the allowed member patterns, is not in the zip, inflates past `limit`, or pushes the running bytes read past `MAX_TOTAL_BYTES`. It reads at most `limit + 1` bytes and never trusts `ZipInfo.file_size`.

- [ ] **Step 1: Write failing tests** in `tests/test_transfer_bundle.py`, building zips with `zipfile` directly in a temp dir: `test_a_valid_bundle_opens`; `test_not_a_zip_is_refused` (plain text file); `test_wrong_format_and_newer_version_are_refused`; `test_missing_collection_json_is_refused`; `test_duplicate_member_names_are_refused`; `test_too_many_members_is_refused` (patch `transfer.MAX_MEMBERS` to 3); `test_read_refuses_names_outside_the_layout` (`../x`, `photos/a.jpg`, `photos/1.exe`, `other.txt`); `test_a_member_that_inflates_past_its_limit_stops_at_the_limit` (store 100,000 zero bytes deflated, call `read("photos/1.jpg", 1000)`, expect `TransferError`; this is Review Focus 2); `test_total_bytes_read_is_capped` (patch `MAX_TOTAL_BYTES` to 1500, two reads of 1000 bytes, the second raises).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_transfer_bundle`. Expected: import error, module missing.
- [ ] **Step 3: Implement** `transfer.py` with the items above. Allowed names by regex: `^photos/\d+\.(jpg|png|webp)$`, `^logos/\d+\.(png|jpg|gif|webp|svg)$`. Catch `zipfile.BadZipFile`, `RuntimeError` and `NotImplementedError` and re-raise as `TransferError("not a valid Batchall zip")`.
- [ ] **Step 4: Run** the new tests. Expected: PASS.
- [ ] **Step 5: Commit** `Read collection bundles with size and name limits`.

### Task 3: Export

**Files:**
- Modify: `batchall/transfer.py`, `tests/support.py`
- Test: `tests/test_transfer_export.py`

**Interfaces:**
- Consumes: `open_bundle`, `Bundle` (Task 2).
- Produces:
  - `export_collection(conn, out_path) -> dict` returning the manifest `counts`. Writes the zip to `out_path + ".part"` and `os.replace`s it on success. On any exception it deletes the partial file and re-raises.
  - In `tests/support.py`: `rich_collection(conn) -> dict` with keys `atlas` (entry id), `locust` (entry id), `photo_mini` (copy id), `force` (force id). It builds this fixture on top of `seed_catalog`:
    - Atlas qty 3. Mini 1: note `"Blue squad"`, tag `"A1"`, faction `"Federated Suns"`, company `"Kell Hounds"`, material `"Resin"`, painted, box `"Starter"`, photo bytes `b"\xff\xd8\xff\xe0photo"` at 800x600, zoom 2.5, cx 0.25, cy 0.75. Minis 2 and 3 plain.
    - Locust qty 1, plain.
    - Logo `kell hounds` (name `"Kell Hounds"`, `image/png`, data `b"\x89PNG\r\n\x1a\nlogo"`, source_title `"Kell Hounds"`, source_url `"https://example.test/kh.png"`), inserted with SQL.
    - Color `"Kell Hounds"` `#aa0000` via `colors.save`.
    - Force `"Rose lance"`, formation `lance`, target_bv 3000, faction_id 1, era_id 13, units: atlas qty 2 and locust qty 1, saved with `forces.save`.
- Export reads everything inside one explicit `BEGIN` and ends with `ROLLBACK`. Entries in collection id order, minis in mini id order, forces in id order. Photo files and logo files are stored uncompressed (`ZIP_STORED`), the JSON deflated.

- [ ] **Step 1: Write failing tests** in `tests/test_transfer_export.py` using `rich_collection` and `open_bundle`: `test_manifest_and_counts` (`counts == {"entries": 2, "minis": 4, "photos": 1, "forces": 1, "logos": 1, "colors": 1}`, format and version set); `test_every_mini_field_is_in_collection_json` (the atlas entry's first mini has all seven fields and a `photo` with `zoom == 2.5`; the plain minis have `photo is None`); `test_photo_and_logo_bytes_are_in_the_zip` (the file named by `photo.file` reads back the exact bytes); `test_the_force_refers_to_entries_by_position` (force `units[0]["entry"] == 0`, faction `{"id": 1, "name": "Federated Suns"}`, era name `Clan Invasion`); `test_no_database_ids_leak` (no key named `id`, `copy_id`, or `collection_id` anywhere in `collection.json`); `test_an_empty_collection_exports_a_valid_zip` (Review Focus 3: counts all zero, `open_bundle` succeeds); `test_a_failed_export_leaves_no_file` (patch a photo read to raise, assert neither `out` nor `out.part` exists).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_transfer_export`. Expected: FAIL, `export_collection` missing.
- [ ] **Step 3: Implement** `rich_collection` in `tests/support.py` and `export_collection` in `transfer.py`. `unit` objects are `{uuid, mul_id, chassis, model}` from `units`. A force unit's `as_unit` is the same shape from `force_units.as_uuid`, or null. Photo and logo numbering is a running counter in write order.
- [ ] **Step 4: Run** the new tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `Export a collection to a zip`.

### Task 4: Import entries, minis and photos

**Files:**
- Modify: `batchall/transfer.py`
- Test: `tests/test_transfer_import.py`

**Interfaces:**
- Consumes: `open_bundle`, `Bundle.read` (Task 2), `photos.prepare` and `photos.store` (Task 1), `collection._norm`, `collection.recount`.
- Produces: `import_collection(conn, zip_path, dry_run=False, skip_unresolved=False) -> dict`:
  - `{"imported": bool, "dry_run": bool, "added": {"entries", "minis", "photos", "forces", "logos", "colors"}, "unresolved": [{"kind": "entry" | "force_unit", "name": str, "qty": int, "reason": str}], "warnings": [str]}`.
  - `imported` is True only when rows were committed. With unresolved items and `skip_unresolved` False, nothing is written and `imported` is False. With `dry_run`, nothing is written and `added` shows what would be added.
  - For this task `added["forces"]`, `["logos"]` and `["colors"]` are 0 (Task 5 fills them).
- Rules: build the three lookup maps (uuid set, `mul_id` to uuids, normalized name to uuids) once from `units`. Insert a new `collection` row for an unowned unit, or append to the existing entry for an owned one. Insert each mini as a `copies` row with its seven fields, in the zip's order, then `collection.recount`. Insert photos through `photos.prepare` and `photos.store`, reading the member with `bundle.read(name, photos.MAX_BYTES)`. Everything runs inside one `with conn:` and never calls `collection.add`, `photos.save`, `copies.*` or any other helper that opens its own `with conn:`. A `TransferError` or `PhotoError` raised anywhere rolls the whole import back and surfaces as `TransferError`. Dry run runs the same code and then rolls back.

- [ ] **Step 1: Write failing tests** in `tests/test_transfer_import.py`. Helper: export `rich_collection` from one `make_db()` connection, import into a second fresh `make_db()`. Tests: `test_round_trip_restores_every_mini_field_and_photo` (all seven fields, photo bytes, zoom, cx, cy equal); `test_qty_and_painted_follow_the_minis` (atlas qty 3 painted 1 after recount); `test_match_by_mul_id_when_the_uuid_differs` (rewrite the zip's atlas `uuid` to `"other"`, import still resolves by `mul_id` 1); `test_match_by_name_when_uuid_and_mul_id_are_unknown` (null `mul_id` and wrong uuid, name `Atlas AS7-D` resolves); `test_two_units_with_one_mul_id_is_unresolved` (never guessed); `test_unresolved_blocks_everything_by_default` (`imported False`, zero rows in `collection`, `unresolved[0]["name"]`); `test_skip_unresolved_imports_the_rest` (locust imported, atlas listed, no photo orphaned: `mini_photos` has zero rows); `test_dry_run_writes_nothing_and_reports_counts`; `test_add_alongside_an_owned_unit_keeps_its_box_and_notes` (destination already owns 1 atlas with box `"Mine"`, after import qty 4 and box still `"Mine"`); `test_importing_twice_doubles_the_minis` (Review Focus 5, atlas qty 6); `test_a_bad_photo_rolls_everything_back` (zoom set to 0 in `collection.json`, expect `TransferError`, zero rows in `collection`, `copies`, `mini_photos`; Review Focus 1); `test_a_non_image_photo_member_rolls_everything_back`; `test_awkward_text_survives` (note `"line1\nline2 \"quoted\" 🐕 日本語"`, company with emoji and a box label with a comma; Review Focus 4); `test_an_empty_export_imports_as_a_no_op` (Review Focus 3).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_transfer_import`. Expected: FAIL, `import_collection` missing.
- [ ] **Step 3: Implement** `import_collection` per the rules above. Keep the three result lists as plain dicts and lists so the CLI and server can return them unchanged.
- [ ] **Step 4: Run** the new tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `Import a collection zip with unit matching`.

### Task 5: Import forces, logos and colors

**Files:**
- Modify: `batchall/transfer.py`
- Test: `tests/test_transfer_import.py`

**Interfaces:**
- Consumes: `import_collection` internals from Task 4 (the map from zip entry position to destination `collection.id`), `collection.variants(conn, collection_id)`, `logos.check_bytes` (Task 1), `logos.key_of`, `colors.key_of`, `colors.normalize`.
- Produces: the same `import_collection` result with `added["forces"]`, `["logos"]`, `["colors"]` filled.
- Rules, all inside the same transaction as Task 4:
  - Each force is inserted as a new force. `faction_id` and `era_id` are looked up by exact `name` in `factions` and `eras`. No single match gives NULL and a warning.
  - Each force unit maps its `entry` position to the destination entry id. A skipped entry drops that force unit with a warning. `as_unit` is resolved with the same matching order and kept only if its uuid appears in `collection.variants(conn, entry_id)`; otherwise it is dropped with a warning and the unit is fielded as owned. Force units that collide on `(collection_id, as_uuid)` sum their `qty`. A force left with no units is skipped with a warning.
  - A logo is inserted unless its `logos.key_of(name)` exists, in which case it is skipped with a warning. Bytes are checked with `logos.check_bytes` and read with limit `logos.MAX_BYTES`. A color is inserted the same way after `colors.normalize`.

- [ ] **Step 1: Write failing tests** appended to `tests/test_transfer_import.py`: `test_force_round_trips_with_faction_and_era` (name, formation, target_bv 3000, faction 1, era 13, atlas qty 2 and locust qty 1); `test_force_faction_found_by_name_when_ids_differ` (destination factions inserted with different ids, force gets the destination id); `test_force_with_an_unknown_era_keeps_the_force_and_warns`; `test_proxy_variant_is_kept_when_it_is_a_variant_of_the_entry` (add unit `u-atlas-s`, chassis `Atlas`, model `AS7-S`, kind `mech` to both catalogs, force fields the atlas as that variant, the destination `force_units.as_uuid == "u-atlas-s"`); `test_proxy_variant_missing_in_the_destination_is_dropped_with_a_warning`; `test_force_units_of_a_skipped_entry_are_dropped_with_a_warning` (`skip_unresolved=True`); `test_logos_and_colors_round_trip`; `test_an_existing_logo_or_color_is_kept_and_warned_about`; `test_an_svg_with_script_in_the_logo_member_rolls_everything_back`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_transfer_import`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** the rules in `import_collection`.
- [ ] **Step 4: Run** the new tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `Import forces, logos and colors from a collection zip`.

### Task 6: CLI, README, and the hosted round trip

**Files:**
- Modify: `batchall/cli.py` (the `collection` parser near line 357 and `cmd_collection` near line 180), `README.md`
- Test: `tests/test_transfer_cli.py`

**Interfaces:**
- Consumes: `transfer.export_collection`, `transfer.import_collection`, `transfer.TransferError`.
- Produces CLI behavior:
  - `collection export --out FILE` prints `{"exported": FILE, "counts": {...}}`. `--out` is required.
  - `collection import --zip FILE [--dry-run] [--skip-unresolved]` prints the `import_collection` result. Exit code 1 when `imported` is False and `--dry-run` is not set. `--zip` together with `--file`, `--mul`, `--box` or `--painted` is an error.
  - New arguments on the `collection` parser: `--out`, `--zip`, `--dry-run`, `--skip-unresolved`. `export` is added to the `action` choices. `TransferError` is a `ValueError`, so `main` already reports it.
- The existing text import is unchanged.

- [ ] **Step 1: Write failing tests** in `tests/test_transfer_cli.py`, following `tests/test_cli_multiuser.py` (subprocess, temp database, `BATCHALL_DB` and `BATCHALL_DATA_DIR` env): `test_export_then_import_into_a_second_database` (counts match, `collection list` output equal apart from ids); `test_import_prints_unresolved_and_exits_1` (zip with an unknown unit); `test_dry_run_exits_0_and_writes_nothing`; `test_export_requires_out`; `test_zip_with_mul_is_an_error`; `test_user_flag_moves_a_collection_between_hosted_accounts` (adopt a database as in `CliMultiuserTests`, export with `--user rose`, import with `--user` a second account made by `make_accounts`, assert the second account has the minis and the first is unchanged).
- [ ] **Step 2: Run** `python3 -m unittest tests.test_transfer_cli`. Expected: FAIL (`invalid choice: 'export'`).
- [ ] **Step 3: Implement** the parser arguments and the two branches in `cmd_collection`.
- [ ] **Step 4: Document** in `README.md`: a "Moving a collection between instances" section covering `collection export`, `collection import --zip` with `--dry-run` and `--skip-unresolved`, `--user HANDLE` for hosted accounts, what the zip holds, that logos came from Sarna and the zip is a personal backup not to be published, that importing the same zip twice adds the minis twice, and that the catalog should be imported on the new instance first. Add one line to the CLI reference near line 190.
- [ ] **Step 5: Run** the full suite `python3 -m unittest discover -s tests` and `.venv/bin/python manage.py test hosted`. Expected: PASS.
- [ ] **Step 6: Commit** `Add collection zip export and import to the CLI`.

Stage 1 ends here. The owner can migrate from this point.

---

## Stage 2: routes and UI

### Task 7: Single-user server routes

**Files:**
- Modify: `batchall/server.py` (the `RawResponse` class near line 32, the route table near line 436, `_send_raw` near line 500, `_api` near line 540, the module docstring at line 3)
- Test: `tests/test_transfer_server.py`

**Interfaces:**
- Consumes: `transfer.export_collection`, `transfer.import_collection`, `transfer.MAX_ZIP_BYTES`.
- Produces in `server.py`:
  - `RawResponse(data, content_type, cache_seconds=0, filename=None)`. When `filename` is set, both servers send `Content-Disposition: attachment; filename="<filename>"`.
  - `UPLOAD_ROUTES: dict` mapping a handler to its byte limit. `{post_collection_import: transfer.MAX_ZIP_BYTES}`.
  - `receive_upload(read, length: int, content_type: str, limit: int) -> str`: streams the body to a temp file in 1 MB chunks and returns its path; the caller deletes it. Raises `ApiError` 415 unless the media type (text before `;`, lowercased) is exactly `application/zip`, 411 when `length` is 0, 413 when `length` exceeds `limit` or more than `limit` bytes arrive.
  - `transfer_slot = threading.Lock()`. Both handlers take it non-blocking and raise `ApiError(..., HTTPStatus.TOO_MANY_REQUESTS)` when it is held. The slot is released in a `finally`.
  - `get_collection_export(conn, query, body) -> RawResponse` (zip bytes, `application/zip`, `filename="batchall-collection.zip"`). Route `("GET", r"/api/collection/export", ...)`.
  - `post_collection_import(conn, query, body) -> dict`, where `body == {"zip_path": str}` as set by the adapter. Reads `dry_run` and `skip_unresolved` from the query with the existing `_bool` and `_first`. Returns the `import_collection` result as JSON with status 200 (the UI reads `imported`). Maps `TransferError` to a 400 through the existing `ValueError` path. Route `("POST", r"/api/collection/import", ...)`.
  - In `_api`, a handler found in `UPLOAD_ROUTES` skips `_read_body`, calls `receive_upload(self.rfile.read, length, content_type, limit)` and always deletes the temp file.
- Update the module docstring so it says mutating requests send JSON, except the zip import, which sends exactly `application/zip`.

- [ ] **Step 1: Write failing tests** in `tests/test_transfer_server.py`, following the live-server pattern in `tests/test_mini_photos.py` (`http.client`, threaded server): `test_export_downloads_a_zip` (200, `application/zip`, `Content-Disposition` has the filename, `open_bundle` accepts the saved bytes); `test_import_round_trip_through_http` (POST the zip with `Content-Type: application/zip`, JSON result has `imported: true`, `GET /api/collection` shows the minis); `test_dry_run_query_writes_nothing`; `test_import_refuses_other_content_types` (`application/json`, `text/plain`, `multipart/form-data` each give 415 and write nothing); `test_import_refuses_an_empty_body_411` and `test_import_refuses_a_body_over_the_limit_413` (patch the limit to 1000); `test_a_taken_slot_gives_429` (hold `server.transfer_slot` in the test, both routes answer 429); `test_a_garbage_zip_gives_400_and_leaves_no_temp_file`.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_transfer_server`. Expected: FAIL, 404 no such endpoint.
- [ ] **Step 3: Implement** the items above.
- [ ] **Step 4: Run** the new tests and the full suite. Expected: PASS.
- [ ] **Step 5: Commit** `Add zip export and import routes to the local server`.

### Task 8: Hosted adapter routes

**Files:**
- Modify: `hosted/api.py` (`_send` near line 61, `_read_body` and `dispatch` near line 89)
- Test: `hosted/tests/test_transfer_api.py`

**Interfaces:**
- Consumes: `server.UPLOAD_ROUTES`, `server.receive_upload`, `server.get_collection_export`, `server.post_collection_import`, `RawResponse.filename`.
- Produces: the two routes work for a signed-in account on `/api/collection/export` and `/api/collection/import`. In `dispatch`, a handler in `server.UPLOAD_ROUTES` skips `_read_body`; the adapter calls `server.receive_upload(request.read, content_length, request.META.get("CONTENT_TYPE", ""), limit)` and deletes the temp file in a `finally`. The adapter never touches `request.body` or `request.POST` for these routes, because `DATA_UPLOAD_MAX_MEMORY_SIZE` (14,000,000) applies to those and would reject a real zip. `_send` sends `Content-Disposition` when `RawResponse.filename` is set.
- Requirements already enforced by the stack and to be proven by tests: `CsrfViewMiddleware` rejects the POST without the `X-CSRFToken` header; the share-link allow-list (`hosted/shared.py` `ALLOWED`) does not include either route.

- [ ] **Step 1: Write failing tests** in `hosted/tests/test_transfer_api.py`, mirroring `hosted/tests/test_api_dispatch.py` and `test_api_isolation.py` for setup (signed-in `Client`, an adopted shared database) and using `Client(enforce_csrf_checks=True)` where CSRF matters: `test_export_requires_sign_in` (401); `test_export_and_import_round_trip_between_two_accounts` (alice exports, bob imports, bob's `/api/collection` has alice's minis, alice's is unchanged); `test_import_without_the_csrf_header_is_refused`; `test_import_with_the_wrong_content_type_gives_415`; `test_a_body_over_the_limit_gives_413` (patch the limit to 1000); `test_a_valid_zip_over_14_million_bytes_imports` (two minis, each with a photo of 7,900,000 bytes that starts with the JPEG signature, stored uncompressed so the zip is about 15.8 MB; assert the import succeeds, proving `DATA_UPLOAD_MAX_MEMORY_SIZE` does not apply); `test_a_taken_slot_gives_429`; `test_share_links_refuse_both_routes` (use `ShareFixture`, both give the same 404 or 405 the other write routes give; check what `test_share_endpoints.py` expects for a non-allowed route and match it).
- [ ] **Step 2: Run** `.venv/bin/python manage.py test hosted.tests.test_transfer_api`. Expected: FAIL.
- [ ] **Step 3: Implement** the `dispatch` branch and the `_send` header. Stream with `request.read(1_000_000)`.
- [ ] **Step 4: Run** `.venv/bin/python manage.py test hosted` and the stdlib suite. Expected: PASS.
- [ ] **Step 5: Commit** `Add zip export and import to the hosted API`.

### Task 9: UI

**Files:**
- Modify: `web/index.html` (Import tab at line 160), `web/app.js` (import section near line 2220, `api()` near line 232), `web/style.css`, `README.md`
- Test: `tests/test_transfer_browser.py`

**Interfaces:**
- Consumes: the two routes from Tasks 7 and 8. The result shape is Task 4's.
- Produces in the page:
  - An **Export collection** link on the Import tab: `<a href="/api/collection/export" download>`. Hidden when `SHARED` is true (shared view).
  - A **Restore from zip** block below the text import: a file input (`accept=".zip,application/zip"`) and a button. Choosing a file and pressing the button posts it with `Content-Type: application/zip` to `/api/collection/import?dry_run=1`, shows the result (counts to add, the `unresolved` list, the `warnings`), and then offers two buttons: **Import now** (posts the same file without `dry_run`) and, only when `unresolved` is not empty, **Import the rest** (posts with `skip_unresolved=1`). After a real import the page calls `loadCollection()`.
  - `uploadZip(path, file) -> Promise<object>` in `app.js`: `fetch` with the file as the body, header `Content-Type: application/zip`, `X-CSRFToken` from `csrfToken()` when present; throws `Error(json.error)` on a non-2xx response. `api()` is not used, because it JSON-encodes bodies.
- The existing text import UI and `runImport` do not change.

- [ ] **Step 1: Write a failing browser test** in `tests/test_transfer_browser.py`, following `tests/browser.py` and `tests/test_mobile_layout.py`: start the local server on a database holding `rich_collection`, open the Import tab, assert the Export link's `href` ends with `/api/collection/export`; set a zip on the file input through the DevTools protocol, press the button, wait for the result block, assert it shows the counts and an **Import now** button, press it, and assert `GET /api/collection` now has the doubled atlas minis.
- [ ] **Step 2: Run** `python3 -m unittest tests.test_transfer_browser`. Expected: FAIL (element missing). If Chrome is not installed the existing browser tests skip, and this one skips the same way; say so in the report.
- [ ] **Step 3: Implement** the markup, `uploadZip`, the dry-run-then-confirm flow and a few lines of CSS reusing the `import-group` classes.
- [ ] **Step 4: Document** in `README.md`: a short "Export and restore in the UI" paragraph under the section from Task 6, and a deployment note that a reverse proxy in front of the hosted server must allow request bodies up to the upload limit (for nginx, `client_max_body_size 1g`).
- [ ] **Step 5: Run** both full suites. Expected: PASS.
- [ ] **Step 6: Commit** `Add zip export and restore to the Import tab`.

---

## Self-review

- **Spec coverage:** layout, no ids, positions (Tasks 2, 3). Matching order, all or nothing, dry run, skip, add alongside (Task 4). Forces by name, proxy, logos, colors (Task 5). Caps (Task 2). CLI incl. hosted via `--user` (Task 6). Routes, content type, slot, share-link refusal, CSRF (Tasks 7, 8). UI with dry run first (Task 9). README (Tasks 6, 9). The spec's two `manage.py` commands were dropped by amendment.
- **Left to the builder, decided here:** CLI flag names (`--out`, `--zip`, `--dry-run`, `--skip-unresolved`); export held in memory for the HTTP response (acceptable at this scale, noted for a later stream); `created_at` not preserved.
- **Type consistency:** `import_collection`'s result shape is defined once in Task 4 and consumed unchanged by Tasks 5, 6, 7 and 9. `RawResponse.filename` is defined in Task 7 and used in Task 8.
