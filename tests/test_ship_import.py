import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import database as db  # noqa: E402
from ship_import import ImportProblem, ShipMatcher, already_owned_lines, plan_catalog_sync, read_fleet_file  # noqa: E402
from ships_seed import RENAMED_SHIPS, SHIP_SEED  # noqa: E402

NAMES = [name for name, _ in SHIP_SEED]
M = ShipMatcher(NAMES)


class Quantities(unittest.TestCase):
    def test_formats(self):
        for text in ["2x Carrack", "2 x Carrack", "2xCarrack", "x2 Carrack", "Carrack x2", "Carrack (2)",
                     "Carrack (x2)", "2 Carrack", "Carrack 2", "Carrack: 2", "- 2x Carrack", "1. Carrack x2",
                     "Carrack\t2"]:
            self.assertEqual(M.split_quantity(text), ("Carrack", 2), text)

    def test_every_catalog_name_survives(self):
        for name in NAMES:
            self.assertEqual(M.parse_text(name), [(name, 1)])
            self.assertEqual(M.parse_text(f"3x {name}"), [(name, 3)])
            self.assertEqual(M.parse_text(f"{name} x3"), [(name, 3)])
            self.assertEqual(M.match(name), (name, []))

    def test_out_of_range(self):
        entries = M.build_entries(M.parse_text("Carrack x0, Carrack x99999, Carrack x2"))
        self.assertEqual([(e.qty, e.valid_qty) for e in entries], [(0, False), (99999, False), (2, True)])


class Matching(unittest.TestCase):
    def test_confident(self):
        for raw, ship in {
            "cutty black": "Cutlass Black", "Drake Cutlas Blak": "Cutlass Black",
            "connie andromeda": "Constellation Mk IV Andromeda", "titan": "Avenger Titan",
            "vultur": "Vulture", "msr": "Mercury Star Runner", "890j": "890 Jump",
            "Hercules C2": "C2 Hercules Starlifter", "Crusader C2 Hercules": "C2 Hercules Starlifter",
            "freelancer": "MISC Freelancer", "aurora mr": "Aurora Mk I MR",
            "santokyai": "San'tok.yāi", "super hornet mk2": "F7C-M Super Hornet Mk II",
            "mole": "MOLE", "idris m": "Idris-M",
        }.items():
            self.assertEqual(M.match(raw)[0], ship, raw)

    def test_ambiguous_asks(self):
        for raw, expected in {"cutlass": "Cutlass Red", "idris": "Idris-P", "Hull F": "Hull E",
                              "Avenger Titan Renegade": "Avenger Titan"}.items():
            ship, candidates = M.match(raw)
            self.assertIsNone(ship, raw)
            self.assertIn(expected, candidates, raw)

    def test_different_ships_are_not_guessed(self):
        small = ShipMatcher(["Sabre", "Sabre Raven", "MOLE", "Stingray", "F7C Hornet Mk II", "Idris-M"])
        for raw in ["Sabre Firebird", "Sabre Raven EX", "MULE", "Stinger", "F7C Hornet Mk I", "Idris-T", "Terrapin"]:
            self.assertIsNone(small.match(raw)[0], raw)

    def test_base_model_preferred_over_variants(self):
        m = ShipMatcher(["Idris-P Wikelo War Special", "Hercules C2", "Hercules C2 Special"])
        self.assertEqual(m.match("c2")[0], "Hercules C2")


class Files(unittest.TestCase):
    def read(self, text):
        return read_fleet_file(text.encode() if isinstance(text, str) else text, M)

    def test_starjump(self):
        data = {"type": "starjumpFleetviewer", "canvasItems": [
            {"itemType": "SHIP", "shipSlug": "polaris", "defaultText": "Polaris"},
            {"itemType": "TEXTGROUP", "text": "Carrack"},
            {"itemType": "SHIP", "shipSlug": "constellation-taurus"}]}
        self.assertEqual(self.read(json.dumps(data)), [("Polaris", 1), ("constellation taurus", 1)])

    def test_other_formats(self):
        want = [("Carrack", 2), ("Vulture", 1)]
        for text in ['[{"name":"Carrack","quantity":2},{"name":"Vulture"}]',
                     '{"ships":[{"Ship Name":"Carrack","qty":"2"},"Vulture"]}',
                     "Ship,Quantity\nCarrack,2\nVulture,\n", "Name\tCount\nCarrack\t2\nVulture\t1",
                     "\ufeffCarrack x2\r\nVulture\r\n", "Carrack x2\nVulture".encode("utf-16")]:
            self.assertEqual(self.read(text), want, text)

    def test_bad_files(self):
        for data in [b"", b"{", b"[]", b'{"a":1}', b"\x89PNG\r\n\x00\xff", b"[" * 200_000, b"a" * 1_000_001,
                     b'{"canvasItems":[]}']:
            with self.assertRaises(ImportProblem, msg=data[:20]):
                self.read(data)

    def test_too_many(self):
        with self.assertRaises(ImportProblem):
            M.build_entries([(f"ship {i}", 1) for i in range(301)])


class AlreadyOwned(unittest.TestCase):
    def test_lines(self):
        self.assertEqual(
            already_owned_lines({"Galaxy": 1, "Carrack": 2, "Vulture": 1}, {"Galaxy": 1, "Carrack": 3, "Nomad": 1}),
            ["Galaxy: you have 1, adding makes 2", "Carrack: you have 3, adding makes 5"])
        self.assertEqual(already_owned_lines({"Galaxy": 1}, {}), [])


class CatalogSync(unittest.TestCase):
    def test_plan(self):
        added, renames = plan_catalog_sync(
            ["Hull D", "Spirit E1", "Sabre", "Custom Ship"],
            [("MISC Hull D", "M"), ("E1 Spirit", "C"), ("Sabre", "A"), ("sabre", "A"), ("Sabre Raven", "A"),
             ("Old Name", "X")],
            {"old name": "Sabre"})
        self.assertEqual(renames, {"Hull D": "MISC Hull D", "Spirit E1": "E1 Spirit"})
        self.assertEqual([n for n, _ in added], ["MISC Hull D", "E1 Spirit", "Sabre Raven"])

    def test_seed_has_no_old_names(self):
        self.assertFalse(set(RENAMED_SHIPS) & set(NAMES))


class Merge(unittest.TestCase):
    def test_merge(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "t.db")

            async def run():
                await db.init_db(path)
                for name in ["Hercules C2", "C2 Hercules Starlifter", "Carrack"]:
                    await db.catalog_add(path, name)
                await db.fleet_add(path, 1, 10, "Hercules C2", 2)
                await db.fleet_add(path, 1, 10, "C2 Hercules Starlifter", 1)
                await db.fleet_add(path, 1, 11, "Hercules C2", 1)
                await db.fleet_add(path, 1, 11, "Carrack", 1)
                self.assertEqual(await db.apply_renames(path, RENAMED_SHIPS), (1, 2))
                self.assertEqual(await db.fleet_get_user(path, 1, 10), [("C2 Hercules Starlifter", 3)])
                self.assertEqual(dict(await db.fleet_get_user(path, 1, 11)),
                                 {"C2 Hercules Starlifter": 1, "Carrack": 1})
                self.assertEqual(await db.catalog_resolve(path, "hercules c2"), "C2 Hercules Starlifter")
                self.assertFalse(await db.catalog_add(path, "Hercules C2"))
                await db.seed_catalog(path, SHIP_SEED + [("Hercules C2", "x")])
                self.assertNotIn("Hercules C2", await db.catalog_all(path))
                self.assertEqual(await db.apply_renames(path, RENAMED_SHIPS), (0, 0))
                backup = path + ".before-ship-merge.bak"
                self.assertEqual(dict(await db.fleet_get_user(backup, 1, 10)),
                                 {"Hercules C2": 2, "C2 Hercules Starlifter": 1})

            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
