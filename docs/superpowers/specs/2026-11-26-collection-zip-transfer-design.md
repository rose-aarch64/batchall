# Collection zip export and import

Date: 2026-11-26
Status: approved 2026-11-26. One amendment after approval: the hosted `manage.py` commands were dropped,
because the CLI already acts on a hosted account through `--user HANDLE`.

## Intent

The owner is moving her collection to a different Batchall server instance and needs everything she
would otherwise lose by starting fresh to come across: every mini with its own fields, the photos of
her painted figures with their crops, company logos and colors, and saved forces.

Today nothing exports a collection. The Import tab and `collection import` read only a list of unit
names or MUL ids, so a rebuilt collection loses per-mini notes, tags, factions, companies, materials,
painted flags, per-mini boxes and photos.

The fix is one `.zip` file that carries all of it, plus an import that reads it back.

## Goals

- Export one account's collection to a single zip. Import that zip into another instance and get the
  same collection back.
- Carry the owner's own images: mini photos (with crop) and company logos.
- Work in the single-user app and the hosted multi-user app.
- Survive catalog drift. Two instances may have imported the catalog at different times.
- Report everything that could not be restored. Nothing is dropped or guessed silently.

## Non-goals

- Catalog data, unit art, faction icons, the box catalog, accounts, invites and share links are not
  exported. The new instance has its own catalog and re-fetches art on demand. The README says MekBay's
  data and images are not redistributable, so they stay out of the zip.
- No merge or dedupe on import. The destination is expected to be empty. If it is not, import adds
  alongside and never overwrites (see Import).
- No compatibility with other tools' formats, no encryption, no incremental sync.
- The existing name and MUL-id text import is unchanged and stays on the Import tab.

## Anti-goals

Failures even if the feature appears to work:

- A mini, photo, logo or force that is missing after import with no mention in the result.
- A half-finished import left in the database after an error.
- Any MekBay art or catalog row inside the zip.
- An upload route that weakens how the hosted server protects mutating requests.

## Constraints from the existing code

- Python standard library only. `zipfile` is enough.
- `server.py` and `hosted/api.py` accept only `application/json` bodies, capped at 14,000,000 bytes
  (`MAX_BODY_BYTES`). The JSON-only rule is part of how mutating requests are protected. A zip upload
  needs its own route and size limit, and must keep an equivalent protection.
- Hosted accounts are invite-only (`hosted/accounts.py`), so uploads come from trusted people. Size
  and count caps are still needed against mistakes and stolen logins.
- `collection.unit_uuid` is UNIQUE: one entry per unit, with its minis in `copies`. `qty` and `painted`
  are derived from `copies` by `collection.recount`.
- `force_units` points at `collection.id` (the entry), with an optional `as_uuid` proxy variant.
  `forces.faction_id` and `forces.era_id` point at shared catalog tables whose ids may differ between
  instances.
- Photos: up to 8,000,000 bytes (`photos.MAX_BYTES`), JPEG, PNG or WebP, with zoom, cx and cy.
  Logos: up to 2,000,000 bytes, `logos.sniff` rejects unsafe SVG.
- Tests are stdlib `unittest` in `tests/` and `hosted/tests/`.

## Approaches considered

1. **Core module, CLI and UI (chosen).** One shared module builds and reads the zip. It is exposed as
   a CLI command (which also reaches hosted accounts through `--user`) and the UI. Cost: a new binary upload route in two
   servers.
2. **Core module and command line only.** Same core, no upload route and no new attack surface. It
   covers the owner's migration, but friends on the hosted version could not use it, and the "rework
   import" request stays unmet in the UI.
3. **Build and read the zip in the browser,** reusing the existing JSON endpoints. Rejected: it needs a
   browser zip library or hand-written zip code, many requests for photos, and the CLI could not share it.

Rose picked option 1 after discussing the upload risk. Hosted sign-up is invite-only, so hostile
uploads are not the main concern. The cheap safety checks below stay in.

Build in two stages. Stage 1 is the core, CLI and `manage.py` command, and is enough to migrate.
Stage 2 is the UI and the upload and download routes.

## Zip layout

```
batchall-collection.zip
  manifest.json          {"format": "batchall-collection", "version": 1, "exported_at": "...", "counts": {...}}
  collection.json        entries, minis, forces, company colors, logo list
  photos/<n>.<ext>       one file per photo, <n> is a number local to the zip
  logos/<n>.<ext>        one file per logo
```

`collection.json`, in outline:

- `entries[]` in collection id order. Each has `unit` (`uuid`, `mul_id`, `chassis`, `model`), `box`,
  `notes`, and `minis[]` in mini id order.
- Each mini: `note`, `tag`, `faction`, `company`, `material`, `painted`, `box`, and `photo` (null, or
  `file`, `content_type`, `width`, `height`, `zoom`, `cx`, `cy`).
- `forces[]`: `name`, `formation`, `target_bv`, `notes`, `faction` (`id`, `name`), `era` (`id`, `name`),
  and `units[]` of `entry` (an index into `entries[]`), `as_unit` (same shape as `unit`, or null), `qty`.
- `company_logos[]`: `name`, `file`, `content_type`, `source_title`, `source_url`.
- `company_colors[]`: `name`, `color`.

Ids from the source database are never written to the zip. Cross-references use positions in the
arrays, so the zip is self-contained.

## Export

- Reads one user's database, in one read transaction so a running server cannot change it halfway.
- Writes the zip to a file path (CLI) or a temporary file (server), not into a Python string.
- A mini whose photo cannot be read is an error for the whole export, not a skipped photo.

## Import

- Reads `manifest.json` first. A different `format`, or a `version` newer than the code knows, is
  refused with a plain message.
- **Unit matching**, per entry: catalog uuid first; then `mul_id`, only if it matches exactly one
  catalog unit; then normalized chassis and model, only if it matches exactly one. Anything else is
  unresolved. This is the same "never guess" rule as the text import.
- **Default is all or nothing.** The whole import runs in one transaction. If any entry or force unit
  is unresolved, nothing is written and the result lists them. `--skip-unresolved` imports the rest and
  lists what was skipped. `--dry-run` runs the matching and validation and writes nothing. This
  matters because re-running a successful import adds the minis a second time.
- **Add alongside.** If the destination already owns a unit, the zip's minis are added to that entry
  and the entry keeps its own `box` and `notes`, as `collection.add` does today. Forces are always
  added as new forces, even when the name already exists.
- Minis are inserted as `copies` rows directly with their fields, in the zip's order, then
  `collection.recount` runs for each affected entry.
- Forces: `faction` and `era` are matched by name in the destination's shared tables. No match means
  null, with a warning in the result. A force that ends up with no resolvable units is skipped with a
  warning.
- Photos go through the same checks as `photos.save` (type sniffing, size, dimension, crop ranges),
  factored so both paths share them. Logos go through `logos.sniff` and the 2,000,000 byte limit. An
  existing logo or color with the same key in the destination is kept, and the zip's is skipped with a
  warning.
- The result is JSON: counts of entries, minis, photos, forces, logos and colors added; `unresolved[]`;
  `warnings[]`.

## Zip safety limits

Applied while reading, not by trusting the zip's own headers:

- A cap on member count, a cap on any one member's size, and a cap on total uncompressed size. Reading
  stops at the cap even if a header claims a smaller size.
- Only the exact member names above are read. Members are never extracted to disk, and no name from the
  zip is used as a file path.
- Photo and logo members must be referenced by `collection.json`. An unreferenced member is ignored.

## Stage 1: core and CLI

- New module `batchall/transfer.py` with `export_collection(conn, out_path)` and
  `import_collection(conn, zip_path, dry_run=False, skip_unresolved=False)`.
- CLI: `python3 -m batchall collection export --out FILE` and `collection import --zip FILE
  [--dry-run] [--skip-unresolved]`. The existing text import path stays as is.
- Hosted: no new command. `python3 -m batchall --user HANDLE collection export ...` already opens that
  account's database (`cli._open`, `accountsdb.lookup_user_id`).
- Tests: round trip into a fresh database (every field, photo bytes and crop, logos, colors, forces
  with proxy variants); catalog drift (same unit under a different uuid, found by MUL id); unresolved
  and atomicity; limits; add-alongside onto an existing entry.

## Stage 2: UI and routes

- `GET /api/collection/export` returns the zip as a download.
- `POST /api/collection/import` takes the zip as the raw request body with
  `Content-Type: application/zip`, with its own size limit. Both `server.py` and `hosted/api.py` need it.
  It must keep an equivalent of the JSON-only protection for mutating requests: require the exact
  content type, which a cross-site HTML form cannot send. The hosted settings load Django's
  `CsrfViewMiddleware`; check how `hosted/api.py` interacts with it before wiring the route.
- Signed-in API calls have no rate limit today (`batchall/ratelimit.py` guards sign-in attempts, and
  share links have their own). Import and export each get a one-at-a-time slot per process, like the
  share-link build slot, and answer 429 when it is taken. This is a new, small piece of code.
- Neither route is added to the share-link allow-list (`/s/<token>/api` must stay read-only and must
  not expose export).
- UI: an Export button on the collection page, and a "Restore from zip" section on the Import tab that
  runs a dry run first, shows the result, then confirms. The text import is unchanged.
- Tests: route tests for both servers, share links refuse both routes, one browser test for the Import tab.

## README

Add a short section on moving a collection between instances, both CLI and UI. Say that the zip holds
the owner's own photos and logos, and that the logos came from Sarna and are for personal use, so the zip
is a personal backup, not something to publish.

## Left to the builder

- Exact cap values. Starting points: 20,000 members, 64 MB for `collection.json`, 8,000,000 per photo
  (the existing limit), 2,000,000 per logo, 2 GB total uncompressed, and an upload limit near 1 GB.
- Whether the export is streamed or written to a temporary file and then sent.
- CLI flag names if the ones above clash with existing parser options.
- Whether mini `created_at` is preserved (default: no, order is kept).
- Wording of results and errors.
