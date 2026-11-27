import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import support
from test_cli_multiuser import make_accounts

from batchall import db, multiuser

ROOT = Path(__file__).resolve().parent.parent


class TransferCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.src = self.new_db("src.db")
        self.dst = self.new_db("dst.db")
        self.zip = str(self.dir / "out.zip")

    def new_db(self, name):
        path = str(self.dir / name)
        conn = db.connect(path)
        support.seed_catalog(conn)
        conn.close()
        return path

    def cli(self, database, *args, accounts=None):
        env = dict(os.environ, BATCHALL_DB=database, BATCHALL_DATA_DIR=str(self.dir))
        if accounts:
            env["BATCHALL_ACCOUNTS_DB"] = accounts
        return subprocess.run(
            [sys.executable, "-m", "batchall", *args],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )

    def ok(self, database, *args, **kwargs):
        result = self.cli(database, *args, **kwargs)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def own_some(self, database):
        self.ok(database, "collection", "add", "--uuid", "u-atlas", "--qty", "2", "--painted", "1", "--box", "Shelf A")
        self.ok(database, "collection", "add", "--uuid", "u-locust")
        self.ok(database, "collection", "add", "--uuid", "u-timber")

    @staticmethod
    def strip_ids(listing):
        def clean(value):
            if isinstance(value, dict):
                return {k: clean(v) for k, v in value.items() if k not in ("id", "collection_id")}
            if isinstance(value, list):
                return [clean(v) for v in value]
            return value

        return clean(listing)

    def test_export_then_import_into_a_second_database(self):
        self.own_some(self.src)
        exported = self.ok(self.src, "collection", "export", "--out", self.zip)
        self.assertEqual(exported["exported"], self.zip)
        self.assertEqual(exported["counts"]["minis"], 4)
        result = self.ok(self.dst, "collection", "import", "--zip", self.zip)
        self.assertTrue(result["imported"])
        self.assertEqual(result["added"]["minis"], exported["counts"]["minis"])
        before = self.strip_ids(self.ok(self.src, "collection", "list"))
        after = self.strip_ids(self.ok(self.dst, "collection", "list"))
        self.assertTrue(before)
        self.assertEqual(before, after)

    def test_import_prints_unresolved_and_exits_1(self):
        self.own_some(self.src)
        self.ok(self.src, "collection", "export", "--out", self.zip)
        conn = db.connect(self.dst)
        with conn:
            conn.execute("DELETE FROM units WHERE uuid = 'u-timber'")
        conn.close()
        result = self.cli(self.dst, "collection", "import", "--zip", self.zip)
        self.assertEqual(result.returncode, 1, result.stderr)
        data = json.loads(result.stdout)
        self.assertFalse(data["imported"])
        self.assertEqual(len(data["unresolved"]), 1)
        self.assertEqual(self.ok(self.dst, "collection", "list"), [])

    def test_dry_run_exits_0_and_writes_nothing(self):
        self.own_some(self.src)
        self.ok(self.src, "collection", "export", "--out", self.zip)
        data = self.ok(self.dst, "collection", "import", "--zip", self.zip, "--dry-run")
        self.assertTrue(data["dry_run"])
        self.assertFalse(data["imported"])
        self.assertEqual(self.ok(self.dst, "collection", "list"), [])

    def test_dry_run_with_unresolved_still_exits_0(self):
        self.own_some(self.src)
        self.ok(self.src, "collection", "export", "--out", self.zip)
        conn = db.connect(self.dst)
        with conn:
            conn.execute("DELETE FROM units WHERE uuid = 'u-timber'")
        conn.close()
        data = self.ok(self.dst, "collection", "import", "--zip", self.zip, "--dry-run", "--skip-unresolved")
        self.assertTrue(data["unresolved"])
        self.assertEqual(data["added"]["minis"], 3)
        self.assertEqual(self.ok(self.dst, "collection", "list"), [])

    def test_export_requires_out(self):
        result = self.cli(self.src, "collection", "export")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--out", json.loads(result.stdout)["error"])

    def test_a_directory_as_zip_or_out_is_a_json_error(self):
        folder = self.dir / "folder"
        folder.mkdir()
        for args in (("collection", "import", "--zip", str(folder)), ("collection", "export", "--out", str(folder))):
            with self.subTest(args=args):
                result = self.cli(self.src, *args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertIn("error", json.loads(result.stdout))
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [])
        self.assertFalse((self.dir / "folder.part").exists())

    def test_zip_with_mul_is_an_error(self):
        self.own_some(self.src)
        self.ok(self.src, "collection", "export", "--out", self.zip)
        for extra in (["--mul"], ["--file", "x.txt"], ["--box", "B"], ["--painted", "1"]):
            result = self.cli(self.dst, "collection", "import", "--zip", self.zip, *extra)
            self.assertEqual(result.returncode, 1, extra)
            self.assertIn("error", json.loads(result.stdout), extra)
        self.assertEqual(self.ok(self.dst, "collection", "list"), [])

    def test_zip_only_flags_without_zip_are_errors(self):
        for flag in ("--dry-run", "--skip-unresolved"):
            result = self.cli(self.dst, "collection", "import", flag)
            self.assertEqual(result.returncode, 1, flag)
            self.assertIn("error", json.loads(result.stdout), flag)

    def test_user_flag_moves_a_collection_between_hosted_accounts(self):
        self.own_some(self.src)
        accounts = str(self.dir / "accounts.db")
        multiuser.adopt_data(self.src, 1)
        make_accounts(accounts, [(1, "rose", 1, 1), (2, "bob", 1, 0)])
        rose_before = self.ok(self.src, "--user", "rose", "collection", "list", accounts=accounts)
        exported = self.ok(self.src, "--user", "rose", "collection", "export", "--out", self.zip, accounts=accounts)
        self.assertEqual(exported["counts"]["minis"], 4)
        self.assertEqual(self.ok(self.src, "--user", "bob", "collection", "list", accounts=accounts), [])
        result = self.ok(self.src, "--user", "bob", "collection", "import", "--zip", self.zip, accounts=accounts)
        self.assertTrue(result["imported"])
        bob = self.ok(self.src, "--user", "bob", "collection", "list", accounts=accounts)
        self.assertEqual(self.strip_ids(bob), self.strip_ids(rose_before))
        self.assertEqual(self.ok(self.src, "--user", "rose", "collection", "list", accounts=accounts), rose_before)


if __name__ == "__main__":
    unittest.main()
