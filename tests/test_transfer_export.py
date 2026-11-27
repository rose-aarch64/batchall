import os
import tempfile
import unittest
from unittest import mock

from support import make_db, rich_collection

from batchall import forces, photos, transfer


def _all_keys(value):
    if isinstance(value, dict):
        for key, inner in value.items():
            yield key
            yield from _all_keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _all_keys(inner)


class ExportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.out = os.path.join(self._tmp.name, "export.zip")
        self.conn = make_db()
        self.ids = rich_collection(self.conn)

    def export(self):
        return transfer.export_collection(self.conn, self.out)

    def test_manifest_and_counts(self):
        counts = self.export()
        expected = {"entries": 2, "minis": 4, "photos": 1, "forces": 1, "logos": 1, "colors": 1}
        self.assertEqual(counts, expected)
        with transfer.open_bundle(self.out) as bundle:
            self.assertEqual(bundle.manifest["format"], transfer.FORMAT)
            self.assertEqual(bundle.manifest["version"], transfer.VERSION)
            self.assertEqual(bundle.manifest["counts"], expected)
            self.assertTrue(bundle.manifest["exported_at"].endswith("Z") or "+00:00" in bundle.manifest["exported_at"])

    def test_every_mini_field_is_in_collection_json(self):
        self.export()
        with transfer.open_bundle(self.out) as bundle:
            entries = bundle.data["entries"]
            self.assertEqual(entries[0]["unit"]["chassis"], "Atlas")
            self.assertEqual(entries[1]["unit"]["chassis"], "Locust")
            minis = entries[0]["minis"]
            self.assertEqual(len(minis), 3)
            first = minis[0]
            for field, value in (
                ("note", "Blue squad"), ("tag", "A1"), ("faction", "Federated Suns"),
                ("company", "Kell Hounds"), ("material", "Resin"), ("painted", True), ("box", "Starter"),
            ):
                self.assertEqual(first[field], value, field)
            self.assertEqual(first["photo"]["zoom"], 2.5)
            self.assertEqual(first["photo"]["cx"], 0.25)
            self.assertEqual(first["photo"]["cy"], 0.75)
            self.assertEqual((first["photo"]["width"], first["photo"]["height"]), (800, 600))
            self.assertEqual(first["photo"]["content_type"], "image/jpeg")
            self.assertIsNone(minis[1]["photo"])
            self.assertIsNone(minis[2]["photo"])
            self.assertIsNone(entries[1]["minis"][0]["photo"])

    def test_photo_and_logo_bytes_are_in_the_zip(self):
        self.export()
        with transfer.open_bundle(self.out) as bundle:
            photo = bundle.data["entries"][0]["minis"][0]["photo"]
            self.assertEqual(photo["file"], "photos/1.jpg")
            self.assertEqual(bundle.read(photo["file"], 1000), b"\xff\xd8\xff\xe0photo")
            logo = bundle.data["company_logos"][0]
            self.assertEqual(logo["file"], "logos/2.png")
            self.assertEqual(bundle.read(logo["file"], 1000), b"\x89PNG\r\n\x1a\nlogo")
            self.assertEqual(logo["name"], "Kell Hounds")
            self.assertEqual(logo["source_url"], "https://example.test/kh.png")
            self.assertEqual(bundle.data["company_colors"], [{"name": "Kell Hounds", "color": "#AA0000"}])

    def test_the_force_refers_to_entries_by_position(self):
        self.export()
        with transfer.open_bundle(self.out) as bundle:
            force = bundle.data["forces"][0]
            self.assertEqual(force["name"], "Rose lance")
            self.assertEqual(force["formation"], "lance")
            self.assertEqual(force["target_bv"], 3000)
            self.assertEqual(force["faction"], {"id": 1, "name": "Federated Suns"})
            self.assertEqual(force["era"]["name"], "Clan Invasion")
            self.assertEqual([(u["entry"], u["qty"]) for u in force["units"]], [(0, 2), (1, 1)])
            self.assertIsNone(force["units"][0]["as_unit"])

    def _field_atlas_as_variant(self):
        with self.conn:
            self.conn.execute(
                "INSERT INTO units (uuid, mul_id, chassis, model, kind, type, subtype, tons, weight_class, "
                "bv, pv, year, tech_base, role) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("u-atlas-s", 11, "Atlas", "AS7-S", "mech", "t", "s", 100, "w", 2000, 10, 3025,
                 "Inner Sphere", "Juggernaut"),
            )
        forces.save(
            self.conn, "Proxy lance", "lance",
            [{"collection_id": self.ids["atlas"], "qty": 1, "unit_uuid": "u-atlas-s"}],
        )

    def _proxy_unit(self):
        with transfer.open_bundle(self.out) as bundle:
            force = bundle.data["forces"][1]
        self.assertEqual(force["name"], "Proxy lance")
        return force["units"][0]["as_unit"]

    def test_a_proxy_unit_in_the_catalog_keeps_all_four_fields(self):
        self._field_atlas_as_variant()
        self.export()
        self.assertEqual(
            self._proxy_unit(),
            {"uuid": "u-atlas-s", "mul_id": 11, "chassis": "Atlas", "model": "AS7-S"},
        )

    def test_a_proxy_unit_gone_from_the_catalog_keeps_its_uuid(self):
        self._field_atlas_as_variant()
        with self.conn:
            self.conn.execute("DELETE FROM units WHERE uuid = 'u-atlas-s'")
        self.export()
        self.assertEqual(
            self._proxy_unit(),
            {"uuid": "u-atlas-s", "mul_id": None, "chassis": None, "model": None},
        )

    def test_no_database_ids_leak(self):
        self.export()
        with transfer.open_bundle(self.out) as bundle:
            data = bundle.data
        # A force's faction and era carry the shared catalog id by design, so they are checked apart.
        catalog_refs = [
            ref for force in data["forces"] for ref in (force["faction"], force["era"]) if ref is not None
        ]
        self.assertEqual(len(catalog_refs), 2)
        for force in data["forces"]:
            force["faction"] = force["era"] = None
        keys = set(_all_keys(data))
        self.assertFalse(keys & {"id", "copy_id", "collection_id"}, keys)

    def test_an_empty_collection_exports_a_valid_zip(self):
        empty = make_db()
        counts = transfer.export_collection(empty, self.out)
        self.assertEqual(counts, {"entries": 0, "minis": 0, "photos": 0, "forces": 0, "logos": 0, "colors": 0})
        with transfer.open_bundle(self.out) as bundle:
            self.assertEqual(bundle.data["entries"], [])
            self.assertEqual(bundle.manifest["counts"], counts)

    def test_a_failed_export_leaves_no_file(self):
        with mock.patch.object(photos, "get", side_effect=RuntimeError("disk")):
            with self.assertRaises(RuntimeError):
                self.export()
        self.assertFalse(os.path.exists(self.out))
        self.assertFalse(os.path.exists(self.out + ".part"))
        self.assertFalse(self.conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
