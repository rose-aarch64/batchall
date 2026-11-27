import json
import os
import tempfile
import unittest
import zipfile

from support import make_db, name_mini, own, rich_collection

from batchall import transfer


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _entry(conn, uuid):
    return conn.execute("SELECT * FROM collection WHERE unit_uuid = ?", (uuid,)).fetchone()


def _minis(conn, entry_id):
    return conn.execute("SELECT * FROM copies WHERE collection_id = ? ORDER BY id", (entry_id,)).fetchall()


class ImportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.zip = os.path.join(self._tmp.name, "export.zip")
        self.src = make_db()
        self.addCleanup(self.src.close)
        self.ids = rich_collection(self.src)
        self.dst = make_db()
        self.addCleanup(self.dst.close)

    def export(self):
        transfer.export_collection(self.src, self.zip)

    def rewrite(self, change):
        """Apply `change` to the zip's collection.json (and member dict) and write the zip back."""
        with zipfile.ZipFile(self.zip) as zf:
            members = {name: zf.read(name) for name in zf.namelist()}
        data = json.loads(members[transfer.COLLECTION])
        change(data, members)
        members[transfer.COLLECTION] = json.dumps(data, ensure_ascii=False).encode("utf-8")
        with zipfile.ZipFile(self.zip, "w") as zf:
            for name, value in members.items():
                zf.writestr(name, value)

    def run_import(self, **kwargs):
        return transfer.import_collection(self.dst, self.zip, **kwargs)

    def assert_empty(self):
        for table in ("collection", "copies", "mini_photos"):
            self.assertEqual(_count(self.dst, table), 0, table)
        self.assertFalse(self.dst.in_transaction)

    def test_round_trip_restores_every_mini_field_and_photo(self):
        self.export()
        result = self.run_import()
        self.assertTrue(result["imported"])
        self.assertEqual(result["added"], {"entries": 2, "minis": 4, "photos": 1, "forces": 1, "logos": 1, "colors": 1})
        self.assertEqual(result["unresolved"], [])
        fields = ("note", "tag", "faction", "company", "material", "painted", "box")
        src_minis = [tuple(m[f] for f in fields) for m in _minis(self.src, self.ids["atlas"])]
        dst_atlas = _entry(self.dst, "u-atlas")
        dst_minis = _minis(self.dst, dst_atlas["id"])
        self.assertEqual([tuple(m[f] for f in fields) for m in dst_minis], src_minis)
        src_photo = self.src.execute("SELECT * FROM mini_photos").fetchone()
        dst_photo = self.dst.execute("SELECT * FROM mini_photos").fetchone()
        named = [m for m in dst_minis if m["note"] == "Blue squad"][0]
        self.assertEqual(dst_photo["copy_id"], named["id"])
        for field in ("data", "content_type", "width", "height", "zoom", "cx", "cy"):
            self.assertEqual(dst_photo[field], src_photo[field], field)
        self.assertFalse(self.dst.in_transaction)

    def test_qty_and_painted_follow_the_minis(self):
        self.export()
        self.run_import()
        atlas = _entry(self.dst, "u-atlas")
        self.assertEqual((atlas["qty"], atlas["painted"]), (3, 1))
        locust = _entry(self.dst, "u-locust")
        self.assertEqual((locust["qty"], locust["painted"]), (1, 0))

    def test_match_by_mul_id_when_the_uuid_differs(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other"))
        result = self.run_import()
        self.assertTrue(result["imported"])
        self.assertEqual(_entry(self.dst, "u-atlas")["qty"], 3)

    def test_match_by_name_when_uuid_and_mul_id_are_unknown(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=None))
        result = self.run_import()
        self.assertTrue(result["imported"])
        self.assertEqual(_entry(self.dst, "u-atlas")["qty"], 3)

    def test_an_unknown_mul_id_falls_back_to_the_name(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=999))
        self.assertTrue(self.run_import()["imported"])
        self.assertEqual(_entry(self.dst, "u-atlas")["qty"], 3)

    def _share_atlas_mul_id(self):
        with self.dst:
            self.dst.execute(
                "INSERT INTO units (uuid, mul_id, chassis, model, kind, type, subtype, tons, weight_class, bv, pv, "
                "year, tech_base, role) SELECT 'u-atlas-2', mul_id, chassis, 'AS7-K', kind, type, subtype, tons, "
                "weight_class, bv, pv, year, tech_base, role FROM units WHERE uuid = 'u-atlas'"
            )

    def test_a_shared_mul_id_falls_through_to_a_unique_name(self):
        self.export()
        self._share_atlas_mul_id()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other"))
        result = self.run_import()
        self.assertTrue(result["imported"])
        self.assertEqual(result["unresolved"], [])
        self.assertEqual(_entry(self.dst, "u-atlas")["qty"], 3)
        self.assertIsNone(_entry(self.dst, "u-atlas-2"))

    def test_a_shared_mul_id_with_an_ambiguous_name_is_unresolved(self):
        self.export()
        self._share_atlas_mul_id()
        with self.dst:
            self.dst.execute("UPDATE units SET chassis = 'Atlas', model = 'AS7 D' WHERE uuid = 'u-wolfhound'")
        for model in ("AS7-D", "AS7-X"):  # a name matching several units, then one matching none
            with self.subTest(model):
                self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", model=model))
                result = self.run_import()
                self.assertFalse(result["imported"])
                self.assertEqual(len(result["unresolved"]), 1)
                self.assertIn("MUL id 1", result["unresolved"][0]["reason"])
                self.assertIn("several units", result["unresolved"][0]["reason"])
                self.assert_empty()

    def test_two_units_with_one_name_is_unresolved(self):
        self.export()
        with self.dst:
            self.dst.execute("UPDATE units SET chassis = 'Atlas', model = 'AS7 D' WHERE uuid = 'u-wolfhound'")
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=None))
        result = self.run_import()
        self.assertFalse(result["imported"])
        self.assertIn("several", result["unresolved"][0]["reason"])
        self.assert_empty()

    def test_a_unit_known_only_by_uuid_that_is_not_here_is_unresolved(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0].update(
            unit={"uuid": "gone", "mul_id": None, "chassis": None, "model": None}
        ))
        result = self.run_import()
        self.assertFalse(result["imported"])
        item = result["unresolved"][0]
        self.assertEqual((item["kind"], item["name"], item["qty"]), ("entry", "gone", 3))
        self.assertIn("uuid", item["reason"])
        self.assert_empty()

    def test_unresolved_blocks_everything_by_default(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=None, model="AS7-X"))
        result = self.run_import()
        self.assertFalse(result["imported"])
        self.assertFalse(result["dry_run"])
        self.assertEqual(result["unresolved"][0]["name"], "Atlas AS7-X")
        self.assertEqual(result["unresolved"][0]["kind"], "entry")
        self.assertEqual(result["unresolved"][0]["qty"], 3)
        self.assertEqual(result["added"]["entries"], 0)
        self.assertEqual(result["added"]["minis"], 0)
        self.assert_empty()

    def test_skip_unresolved_imports_the_rest(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=None, model="AS7-X"))
        result = self.run_import(skip_unresolved=True)
        self.assertTrue(result["imported"])
        self.assertEqual(result["unresolved"][0]["name"], "Atlas AS7-X")
        self.assertEqual(result["added"]["entries"], 1)
        self.assertEqual(result["added"]["minis"], 1)
        self.assertEqual(result["added"]["photos"], 0)
        self.assertEqual(_entry(self.dst, "u-locust")["qty"], 1)
        self.assertIsNone(_entry(self.dst, "u-atlas"))
        self.assertEqual(_count(self.dst, "mini_photos"), 0)

    def test_dry_run_writes_nothing_and_reports_counts(self):
        self.export()
        result = self.run_import(dry_run=True)
        self.assertFalse(result["imported"])
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["added"], {"entries": 2, "minis": 4, "photos": 1, "forces": 1, "logos": 1, "colors": 1})
        self.assert_empty()

    def test_dry_run_leaves_an_owned_entry_unchanged(self):
        own(self.dst, "u-atlas", qty=1)
        self.export()
        self.run_import(dry_run=True)
        self.assertEqual(_entry(self.dst, "u-atlas")["qty"], 1)
        self.assertEqual(_count(self.dst, "copies"), 1)
        self.assertFalse(self.dst.in_transaction)

    def test_dry_run_with_skip_reports_what_would_be_added(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=None, model="AS7-X"))
        result = self.run_import(dry_run=True, skip_unresolved=True)
        self.assertFalse(result["imported"])
        self.assertEqual(result["added"]["entries"], 1)
        self.assertEqual(len(result["unresolved"]), 1)
        self.assert_empty()

    def test_add_alongside_an_owned_unit_keeps_its_box_and_notes(self):
        from batchall import collection

        entry = collection.add(self.dst, "u-atlas", qty=1, notes="My notes", box="Mine")
        with self.src:
            self.src.execute("UPDATE collection SET box = 'Theirs', notes = 'Their notes' WHERE id = ?", (self.ids["atlas"],))
        self.export()
        result = self.run_import()
        self.assertEqual(result["added"]["entries"], 1)
        self.assertEqual(result["added"]["minis"], 4)
        atlas = _entry(self.dst, "u-atlas")
        self.assertEqual(atlas["id"], entry["id"])
        self.assertEqual((atlas["qty"], atlas["box"], atlas["notes"]), (4, "Mine", "My notes"))
        self.assertIn(
            "Atlas AS7-D: box 'Theirs' from the zip was not applied, the unit is already owned with box 'Mine'",
            result["warnings"],
        )
        self.assertIn(
            "Atlas AS7-D: notes 'Their notes' from the zip was not applied, "
            "the unit is already owned with notes 'My notes'",
            result["warnings"],
        )

    def test_a_matching_or_empty_box_and_notes_give_no_warning(self):
        from batchall import collection

        collection.add(self.dst, "u-atlas", qty=1, notes="Same", box="")
        with self.src:
            self.src.execute("UPDATE collection SET box = '', notes = 'Same' WHERE id = ?", (self.ids["atlas"],))
        self.export()
        result = self.run_import()
        self.assertEqual([w for w in result["warnings"] if "from the zip was not applied" in w], [])

    def test_a_failing_commit_rolls_back_and_leaves_no_transaction(self):
        import sqlite3

        self.export()

        class FailingCommit:
            def __init__(self, conn):
                self._conn = conn

            def __getattr__(self, name):
                return getattr(self._conn, name)

            def commit(self):
                raise sqlite3.OperationalError("disk I/O error")

        with self.assertRaises(sqlite3.OperationalError):
            transfer.import_collection(FailingCommit(self.dst), self.zip)
        self.assert_empty()

    def test_a_mapped_shape_error_keeps_its_cause(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][1]["minis"][0].pop("note"))
        with self.assertRaises(transfer.TransferError) as ctx:
            self.run_import()
        self.assertEqual(str(ctx.exception), "collection.json is not shaped as expected")
        self.assertIsInstance(ctx.exception.__cause__, KeyError)

    def test_a_new_entry_takes_the_zips_box_and_notes(self):
        with self.src:
            self.src.execute("UPDATE collection SET box = 'Shelf, top', notes = 'Theirs' WHERE id = ?", (self.ids["atlas"],))
        self.export()
        self.run_import()
        atlas = _entry(self.dst, "u-atlas")
        self.assertEqual((atlas["box"], atlas["notes"]), ("Shelf, top", "Theirs"))

    def test_importing_twice_doubles_the_minis(self):
        self.export()
        self.run_import()
        self.run_import()
        atlas = _entry(self.dst, "u-atlas")
        self.assertEqual((atlas["qty"], atlas["painted"]), (6, 2))
        self.assertEqual(_count(self.dst, "collection"), 2)
        self.assertEqual(_count(self.dst, "mini_photos"), 2)

    def test_a_bad_photo_rolls_everything_back(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["minis"][0]["photo"].update(zoom=0))
        with self.assertRaises(transfer.TransferError):
            self.run_import()
        self.assert_empty()

    def test_a_bad_photo_rolls_back_even_with_skip_unresolved(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["minis"][0]["photo"].update(zoom=0))
        with self.assertRaises(transfer.TransferError):
            self.run_import(skip_unresolved=True)
        self.assert_empty()

    def test_a_non_image_photo_member_rolls_everything_back(self):
        self.export()

        def change(data, members):
            members[data["entries"][0]["minis"][0]["photo"]["file"]] = b"not an image at all"

        self.rewrite(change)
        with self.assertRaises(transfer.TransferError):
            self.run_import()
        self.assert_empty()

    def test_a_missing_photo_member_rolls_everything_back(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["minis"][0]["photo"].update(file="photos/99.jpg"))
        with self.assertRaises(transfer.TransferError):
            self.run_import()
        self.assert_empty()

    def test_a_photo_pointing_at_a_logo_member_is_refused(self):
        self.export()

        def change(data, members):
            members["logos/7.png"] = b"\x89PNG\r\n\x1a\nlogo"
            data["entries"][0]["minis"][0]["photo"]["file"] = "logos/7.png"

        self.rewrite(change)
        with self.assertRaises(transfer.TransferError):
            self.run_import()
        self.assert_empty()

    def test_a_dry_run_with_a_bad_photo_also_fails(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["minis"][0]["photo"].update(cx=2))
        with self.assertRaises(transfer.TransferError):
            self.run_import(dry_run=True)
        self.assert_empty()

    def test_a_wrongly_shaped_collection_json_rolls_everything_back(self):
        self.export()
        shapes = {
            "mini missing its note": lambda d, m: d["entries"][1]["minis"][0].pop("note"),
            "entry is a string": lambda d, m: d["entries"].append("Atlas AS7-D"),
            "mini is a list": lambda d, m: d["entries"][1]["minis"].append([]),
            "minis is a string": lambda d, m: d["entries"][1].update(minis="none"),
            "unit is missing": lambda d, m: d["entries"][1].pop("unit"),
            "note is a number": lambda d, m: d["entries"][1]["minis"][0].update(note=5),
            "painted is a string": lambda d, m: d["entries"][1]["minis"][0].update(painted="yes"),
            "box is null": lambda d, m: d["entries"][1].update(box=None),
            "entries is missing": lambda d, m: d.pop("entries"),
            "photo is a string": lambda d, m: d["entries"][0]["minis"][0].update(photo="photos/1.jpg"),
            "mul_id is a string": lambda d, m: d["entries"][0]["unit"].update(uuid="x", mul_id="1"),
        }
        pristine = None
        with open(self.zip, "rb") as f:
            pristine = f.read()
        for label, change in shapes.items():
            with self.subTest(label):
                with open(self.zip, "wb") as f:
                    f.write(pristine)
                self.rewrite(change)
                with self.assertRaises(transfer.TransferError):
                    self.run_import(skip_unresolved=True)
                self.assert_empty()

    def _force_rows(self, conn):
        return conn.execute("SELECT * FROM forces ORDER BY id").fetchall()

    def _force_units(self, conn):
        return conn.execute(
            "SELECT u.name AS name, fu.as_uuid AS as_uuid, fu.qty AS qty FROM force_units fu "
            "JOIN (SELECT c.id AS id, c.unit_uuid AS name FROM collection c) u ON u.id = fu.collection_id "
            "ORDER BY u.name, fu.as_uuid"
        ).fetchall()

    def test_force_round_trips_with_faction_and_era(self):
        self.export()
        result = self.run_import()
        self.assertEqual(result["added"]["forces"], 1)
        (force,) = self._force_rows(self.dst)
        self.assertEqual((force["name"], force["formation"], force["target_bv"]), ("Rose lance", "lance", 3000))
        self.assertEqual((force["faction_id"], force["era_id"]), (1, 13))
        units = [(r["name"], r["as_uuid"], r["qty"]) for r in self._force_units(self.dst)]
        self.assertEqual(units, [("u-atlas", "", 2), ("u-locust", "", 1)])

    def test_force_faction_found_by_name_when_ids_differ(self):
        self.export()
        with self.dst:
            self.dst.execute("UPDATE factions SET id = 51 WHERE id = 1")
            self.dst.execute("UPDATE eras SET id = 63 WHERE id = 13")
        self.run_import()
        (force,) = self._force_rows(self.dst)
        self.assertEqual((force["faction_id"], force["era_id"]), (51, 63))

    def test_force_with_an_unknown_era_keeps_the_force_and_warns(self):
        self.export()
        with self.dst:
            self.dst.execute("DELETE FROM eras WHERE id = 13")
        result = self.run_import()
        (force,) = self._force_rows(self.dst)
        self.assertEqual((force["faction_id"], force["era_id"]), (1, None))
        self.assertTrue(any("Clan Invasion" in w for w in result["warnings"]))

    def _add_variant(self, conn):
        with conn:
            conn.execute(
                "INSERT INTO units (uuid, mul_id, chassis, model, kind, type, subtype, tons, weight_class, bv, pv, "
                "year, tech_base, role) SELECT 'u-atlas-s', 90, chassis, 'AS7-S', kind, type, subtype, tons, "
                "weight_class, bv, pv, year, tech_base, role FROM units WHERE uuid = 'u-atlas'"
            )

    def _proxy_force(self):
        from batchall import forces

        self._add_variant(self.src)
        forces.save(
            self.src, "Proxy lance", "lance",
            [{"collection_id": self.ids["atlas"], "qty": 1, "unit_uuid": "u-atlas-s"}],
        )

    def test_proxy_variant_is_kept_when_it_is_a_variant_of_the_entry(self):
        self._proxy_force()
        self._add_variant(self.dst)
        self.export()
        result = self.run_import()
        self.assertEqual(result["added"]["forces"], 2)
        proxies = [r for r in self._force_units(self.dst) if r["as_uuid"]]
        self.assertEqual([(r["name"], r["as_uuid"], r["qty"]) for r in proxies], [("u-atlas", "u-atlas-s", 1)])

    def test_proxy_variant_missing_in_the_destination_blocks_the_import(self):
        self._proxy_force()
        self.export()
        result = self.run_import()
        self.assertFalse(result["imported"])
        self.assertEqual(len(result["unresolved"]), 1)
        (item,) = result["unresolved"]
        self.assertEqual((item["kind"], item["name"], item["qty"]), ("force_unit", "Atlas AS7-S", 1))
        self.assertIn("not in this catalog", item["reason"])
        self.assert_empty()
        self.assertEqual(_count(self.dst, "forces"), 0)

    def test_skip_unresolved_fields_a_missing_proxy_as_owned(self):
        self._proxy_force()
        self.export()
        result = self.run_import(skip_unresolved=True)
        self.assertTrue(result["imported"])
        self.assertEqual(result["added"]["forces"], 2)
        self.assertEqual([item["kind"] for item in result["unresolved"]], ["force_unit"])
        self.assertEqual([r for r in self._force_units(self.dst) if r["as_uuid"]], [])
        warnings = [w for w in result["warnings"] if "Proxy lance" in w]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Atlas AS7-D", warnings[0])
        self.assertNotIn("u-atlas", warnings[0])
        proxy_force = [f for f in self._force_rows(self.dst) if f["name"] == "Proxy lance"][0]
        count = self.dst.execute(
            "SELECT SUM(qty) FROM force_units WHERE force_id = ?", (proxy_force["id"],)
        ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_a_proxy_that_is_not_a_variant_of_the_entry_is_unresolved(self):
        self.export()

        def change(data, members):
            locust = next(e["unit"] for e in data["entries"] if e["unit"]["uuid"] == "u-locust")
            atlas_unit = next(u for u in data["forces"][0]["units"] if data["entries"][u["entry"]]["unit"]["uuid"] == "u-atlas")
            atlas_unit["as_unit"] = dict(locust)

        self.rewrite(change)
        result = self.run_import()
        self.assertFalse(result["imported"])
        (item,) = result["unresolved"]
        self.assertEqual((item["kind"], item["qty"]), ("force_unit", 2))
        self.assertIn("not a variant", item["reason"])
        self.assert_empty()

    def test_force_units_collide_on_the_same_unit_and_sum(self):
        self.export()

        def change(data, members):
            units = data["forces"][0]["units"]
            units.append({"entry": units[0]["entry"], "as_unit": None, "qty": 3})

        self.rewrite(change)
        self.run_import()
        units = [(r["name"], r["as_uuid"], r["qty"]) for r in self._force_units(self.dst)]
        self.assertEqual(units, [("u-atlas", "", 5), ("u-locust", "", 1)])

    def test_a_proxy_that_is_the_entrys_own_unit_is_stored_empty(self):
        self.export()

        def change(data, members):
            unit = data["entries"][data["forces"][0]["units"][0]["entry"]]["unit"]
            data["forces"][0]["units"][0]["as_unit"] = dict(unit)

        self.rewrite(change)
        self.run_import()
        units = [(r["name"], r["as_uuid"], r["qty"]) for r in self._force_units(self.dst)]
        self.assertEqual(units, [("u-atlas", "", 2), ("u-locust", "", 1)])

    def test_force_units_of_a_skipped_entry_are_dropped_with_a_warning(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=None, model="AS7-X"))
        result = self.run_import(skip_unresolved=True)
        units = [(r["name"], r["qty"]) for r in self._force_units(self.dst)]
        self.assertEqual(units, [("u-locust", 1)])
        self.assertEqual(result["added"]["forces"], 1)
        self.assertTrue(any("Rose lance" in w for w in result["warnings"]))

    def test_a_force_left_with_no_units_is_skipped_with_a_warning(self):
        self.export()
        self.rewrite(lambda d, m: (
            d["entries"][0]["unit"].update(uuid="other", mul_id=None, model="AS7-X"),
            d["entries"][1]["unit"].update(uuid="other2", mul_id=None, model="X"),
        ))
        result = self.run_import(skip_unresolved=True)
        self.assertEqual(result["added"]["forces"], 0)
        self.assertEqual(_count(self.dst, "forces"), 0)
        self.assertTrue(any("Rose lance" in w for w in result["warnings"]))

    def test_logos_and_colors_round_trip(self):
        self.export()
        result = self.run_import()
        self.assertEqual((result["added"]["logos"], result["added"]["colors"]), (1, 1))
        src = self.src.execute("SELECT * FROM company_logos").fetchone()
        dst = self.dst.execute("SELECT * FROM company_logos").fetchone()
        for field in ("key", "name", "content_type", "data", "source_title", "source_url"):
            self.assertEqual(dst[field], src[field], field)
        color = self.dst.execute("SELECT * FROM company_colors").fetchone()
        self.assertEqual((color["key"], color["name"], color["color"]), ("kell hounds", "Kell Hounds", "#AA0000"))

    def test_an_existing_logo_or_color_is_kept_and_warned_about(self):
        with self.dst:
            self.dst.execute(
                "INSERT INTO company_logos (key, name, content_type, data) VALUES ('kell hounds', 'kell hounds', "
                "'image/png', ?)", (b"\x89PNG\r\n\x1a\nmine",),
            )
            self.dst.execute("INSERT INTO company_colors (key, name, color) VALUES ('kell hounds', 'kell hounds', '#112233')")
        self.export()
        result = self.run_import()
        self.assertEqual((result["added"]["logos"], result["added"]["colors"]), (0, 0))
        self.assertEqual(self.dst.execute("SELECT data FROM company_logos").fetchone()[0], b"\x89PNG\r\n\x1a\nmine")
        self.assertEqual(self.dst.execute("SELECT color FROM company_colors").fetchone()[0], "#112233")
        self.assertEqual(len([w for w in result["warnings"] if "Kell Hounds" in w]), 2)

    def test_dry_run_reports_forces_logos_and_colors_without_writing(self):
        self.export()
        result = self.run_import(dry_run=True)
        self.assertEqual(
            (result["added"]["forces"], result["added"]["logos"], result["added"]["colors"]), (1, 1, 1)
        )
        for table in ("forces", "force_units", "company_logos", "company_colors"):
            self.assertEqual(_count(self.dst, table), 0, table)

    def test_blocked_import_reports_zero_forces_logos_and_colors(self):
        self.export()
        self.rewrite(lambda d, m: d["entries"][0]["unit"].update(uuid="other", mul_id=None, model="AS7-X"))
        result = self.run_import()
        self.assertEqual((result["added"]["forces"], result["added"]["logos"], result["added"]["colors"]), (0, 0, 0))
        for table in ("forces", "company_logos", "company_colors"):
            self.assertEqual(_count(self.dst, table), 0, table)

    def test_an_svg_with_script_in_the_logo_member_rolls_everything_back(self):
        self.export()

        def change(data, members):
            name = data["company_logos"][0]["file"]
            members[name] = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"

        self.rewrite(change)
        with self.assertRaises(transfer.TransferError):
            self.run_import()
        self.assert_empty()
        for table in ("forces", "force_units", "company_logos", "company_colors"):
            self.assertEqual(_count(self.dst, table), 0, table)

    def test_wrongly_shaped_force_logo_and_color_data_rolls_everything_back(self):
        self.export()
        shapes = {
            "force name is a number": lambda d, m: d["forces"][0].update(name=5),
            "force units is a string": lambda d, m: d["forces"][0].update(units="x"),
            "force unit entry is out of range": lambda d, m: d["forces"][0]["units"][0].update(entry=99),
            "force unit entry is negative": lambda d, m: d["forces"][0]["units"][0].update(entry=-1),
            "force unit qty is zero": lambda d, m: d["forces"][0]["units"][0].update(qty=0),
            "force faction is a string": lambda d, m: d["forces"][0].update(faction="Federated Suns"),
            "force target_bv is a string": lambda d, m: d["forces"][0].update(target_bv="3000"),
            "force is missing units": lambda d, m: d["forces"][0].pop("units"),
            "logo file is a photo path": lambda d, m: d["company_logos"][0].update(file="photos/1.jpg"),
            "logo name is empty": lambda d, m: d["company_logos"][0].update(name="  "),
            "logo list is a dict": lambda d, m: d.update(company_logos={}),
            "color is not hex": lambda d, m: d["company_colors"][0].update(color="red"),
            "color is a number": lambda d, m: d["company_colors"][0].update(color=5),
            "color name is missing": lambda d, m: d["company_colors"][0].pop("name"),
        }
        with open(self.zip, "rb") as f:
            pristine = f.read()
        for label, change in shapes.items():
            with self.subTest(label):
                with open(self.zip, "wb") as f:
                    f.write(pristine)
                self.rewrite(change)
                with self.assertRaises(transfer.TransferError):
                    self.run_import(skip_unresolved=True)
                self.assert_empty()
                for table in ("forces", "force_units", "company_logos", "company_colors"):
                    self.assertEqual(_count(self.dst, table), 0, table)

    def _assert_rejected_and_empty(self, change):
        self.export()
        self.rewrite(change)
        with self.assertRaises(transfer.TransferError):
            self.run_import()
        self.assert_empty()
        for table in ("forces", "force_units", "company_logos", "company_colors"):
            self.assertEqual(_count(self.dst, table), 0, table)

    def test_a_huge_force_unit_qty_is_a_transfer_error(self):
        self._assert_rejected_and_empty(lambda d, m: d["forces"][0]["units"][0].update(qty=10**30))

    def test_a_huge_force_target_bv_is_a_transfer_error(self):
        self._assert_rejected_and_empty(lambda d, m: d["forces"][0].update(target_bv=10**30))

    def test_a_negative_force_target_bv_is_a_transfer_error(self):
        self._assert_rejected_and_empty(lambda d, m: d["forces"][0].update(target_bv=-1))

    def test_a_str_force_unit_qty_is_a_transfer_error(self):
        self._assert_rejected_and_empty(lambda d, m: d["forces"][0]["units"][0].update(qty="2"))

    def test_a_bool_force_unit_qty_is_a_transfer_error(self):
        self._assert_rejected_and_empty(lambda d, m: d["forces"][0]["units"][0].update(qty=True))

    def test_a_logo_file_missing_from_the_zip_is_a_transfer_error(self):
        self._assert_rejected_and_empty(lambda d, m: d["company_logos"][0].update(file="logos/99.png"))

    def test_two_logos_with_one_key_import_the_first_and_warn(self):
        self.export()

        def change(data, members):
            data["company_logos"].append(dict(data["company_logos"][0], name="  KELL HOUNDS "))

        self.rewrite(change)
        result = self.run_import()
        self.assertEqual(result["added"]["logos"], 1)
        self.assertEqual(_count(self.dst, "company_logos"), 1)
        self.assertEqual(self.dst.execute("SELECT name FROM company_logos").fetchone()[0], "Kell Hounds")
        self.assertEqual(len([w for w in result["warnings"] if "KELL HOUNDS" in w]), 1)

    def test_two_colors_with_one_key_import_the_first_and_warn(self):
        self.export()

        def change(data, members):
            data["company_colors"].append({"name": " kell HOUNDS", "color": "#00ff00"})

        self.rewrite(change)
        result = self.run_import()
        self.assertEqual(result["added"]["colors"], 1)
        self.assertEqual(self.dst.execute("SELECT color FROM company_colors").fetchone()[0], "#AA0000")
        self.assertEqual(len([w for w in result["warnings"] if "kell HOUNDS" in w]), 1)

    def test_an_open_transaction_is_refused(self):
        self.export()
        self.dst.execute("BEGIN")
        try:
            with self.assertRaises(RuntimeError):
                self.run_import()
        finally:
            self.dst.execute("ROLLBACK")

    def test_awkward_text_survives(self):
        note = "line1\nline2 \"quoted\" 🐕 日本語"
        company = "Wolf's Dragoons 🐺"
        box = "Shelf 2, left"
        name_mini(self.src, self.ids["locust"], note=note, company=company, box=box)
        with self.src:
            self.src.execute("UPDATE collection SET notes = ? WHERE id = ?", (note, self.ids["locust"]))
        self.export()
        self.run_import()
        locust = _entry(self.dst, "u-locust")
        mini = _minis(self.dst, locust["id"])[0]
        self.assertEqual((mini["note"], mini["company"], mini["box"]), (note, company, box))
        self.assertEqual(locust["notes"], note)

    def test_an_empty_export_imports_as_a_no_op(self):
        empty = make_db()
        self.addCleanup(empty.close)
        transfer.export_collection(empty, self.zip)
        result = self.run_import()
        self.assertTrue(result["imported"])
        self.assertEqual(result["added"], {"entries": 0, "minis": 0, "photos": 0, "forces": 0, "logos": 0, "colors": 0})
        self.assertEqual(result["unresolved"], [])
        self.assertEqual(result["warnings"], [])
        self.assert_empty()

    def test_an_invalid_zip_is_a_transfer_error(self):
        with open(self.zip, "wb") as f:
            f.write(b"not a zip")
        with self.assertRaises(transfer.TransferError):
            self.run_import()
        self.assert_empty()


if __name__ == "__main__":
    unittest.main()
