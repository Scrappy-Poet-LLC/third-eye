import copy
import json
import math
import unittest

import _path  # noqa: F401
from bridge import exif_map as em
from bridge.exif_map import MissingCameraSettings, describe

LONDON = json.loads((_path.FIXTURES / "london.exif.json").read_text())
BARCELONA = json.loads((_path.FIXTURES / "barcelona.exif.json").read_text())


def t_for_bpm(bpm: float) -> float:
    """Exposure time whose mapped BPM is exactly `bpm` (inverse of the shutter formula)."""
    return 2 ** -(5.04 + (bpm - 68) / 11.27)


def base(**over) -> dict:
    """Minimal valid EXIF (required fields only) plus overrides."""
    d = {"ExposureTime": 1 / 33, "FNumber": 2.0, "ISO": 200}
    d.update(over)
    return d


def phrase(table, value):
    return em._band(value, table)


class Anchors(unittest.TestCase):
    def test_london(self):
        d = describe(LONDON)
        self.assertEqual(d["bpm"], 68)
        T, G, L, M = em.TRANSIENTS, em.GRAIN, em.LIGHT, em.MOOD
        soft, tape, dusk, subdued = T[0][1], G[2][1], L[1][1], M[1][1]
        balanced, wide = em.DEPTH[1][1], em.WIDTH[1][1]
        self.assertEqual(d["capture"], [soft, tape, dusk, balanced, wide, "afternoon"])
        self.assertEqual(d["score"], [soft, tape, dusk, subdued, "afternoon"])
        self.assertEqual(d["express"], [soft, tape, dusk, subdued, balanced, wide])
        self.assertEqual(d["context"], {"approx_location": "51.5, -0.1"})
        self.assertEqual(d["settings"]["hour"], 15)
        self.assertFalse(d["settings"]["flash_fired"])
        self.assertAlmostEqual(d["settings"]["equivalent_f_number"], 8.16, places=2)

    def test_barcelona(self):
        d = describe(BARCELONA)
        self.assertEqual(d["bpm"], 116)
        brisk, pristine = em.TRANSIENTS[3][1], em.GRAIN[0][1]
        daylight, lively = em.LIGHT[4][1], em.MOOD[4][1]
        balanced, wide = em.DEPTH[1][1], em.WIDTH[1][1]
        self.assertEqual(d["capture"], [brisk, pristine, daylight, balanced, wide, "afternoon"])
        self.assertEqual(d["score"], [brisk, pristine, daylight, lively, "afternoon"])
        self.assertEqual(d["express"], [brisk, pristine, daylight, lively, balanced, wide])
        self.assertEqual(d["context"], {"approx_location": "41.4, 2.1"})  # 2.15 is 2.1499... in binary

    def test_spec_anchor_shutters(self):
        self.assertEqual(em.bpm_from_shutter(1 / 33), 68)
        self.assertEqual(em.bpm_from_shutter(1 / 632), 116)


class BandEdges(unittest.TestCase):
    """Every band is half-open: the edge value belongs to the upper band."""

    def check_edges(self, table, edges, field, make, modes):
        for i, edge in enumerate(edges):
            below, at = table[i][1], table[i + 1][1]
            for value, want in ((edge - 0.01, below), (edge, at)):
                with self.subTest(field=field, value=value):
                    d = describe(make(value))
                    for mode in modes:
                        self.assertIn(want, d[mode], mode)
                        others = {p for _, p in table} - {want}
                        self.assertFalse(others & set(d[mode]), mode)

    def test_bpm_transients(self):
        for b in (72, 88, 104, 120):
            self.assertEqual(em.bpm_from_shutter(t_for_bpm(b)), b)
            self.assertEqual(em.bpm_from_shutter(t_for_bpm(b - 1)), b - 1)
        edges = (72, 88, 104, 120)
        for i, edge in enumerate(edges):
            for bpm, want in ((edge - 1, em.TRANSIENTS[i][1]), (edge, em.TRANSIENTS[i + 1][1])):
                with self.subTest(bpm=bpm):
                    d = describe(base(ExposureTime=t_for_bpm(bpm)))
                    self.assertEqual(d["bpm"], bpm)
                    for mode in em.MODES:
                        self.assertEqual(d[mode][0], want)

    def test_iso_grain(self):
        self.check_edges(em.GRAIN, (100, 400, 1600), "ISO",
                         lambda v: base(ISO=v), em.MODES)

    def test_lv_light_and_mood(self):
        edges = (3, 5, 7, 10, 13)
        self.check_edges(em.LIGHT, edges, "LV", lambda v: base(LightValue=v), em.MODES)
        self.check_edges(em.MOOD, edges, "LV", lambda v: base(LightValue=v), ("score", "express"))
        d = describe(base(LightValue=8))
        for p in (p for _, p in em.MOOD):
            self.assertNotIn(p, d["capture"])

    def test_equivalent_aperture_depth(self):
        # raw FNumber when focal data is missing
        self.check_edges(em.DEPTH, (4, 11), "N", lambda v: base(FNumber=v), ("capture", "express"))
        # FNumber x FL35/FL when present: 2 x 52/26 = 4.0 -> balanced
        d = describe(base(FNumber=2.0, FocalLength=26, FocalLengthIn35mmFormat=52))
        self.assertIn(em.DEPTH[1][1], d["capture"])
        self.assertEqual(d["settings"]["equivalent_f_number"], 4.0)
        d = describe(base(FNumber=1.99, FocalLength=26, FocalLengthIn35mmFormat=52))
        self.assertIn(em.DEPTH[0][1], d["capture"])
        for p in (p for _, p in em.DEPTH):
            self.assertNotIn(p, d["score"])

    def test_fl35_width(self):
        self.check_edges(em.WIDTH, (20, 35, 70), "FL35",
                         lambda v: base(FocalLengthIn35mmFormat=v), ("capture", "express"))
        d = describe(base(FocalLengthIn35mmFormat=50))
        for p in (p for _, p in em.WIDTH):
            self.assertNotIn(p, d["score"])

    def test_hour_time_of_day(self):
        cases = {4: "night", 5: "dawn", 7: "dawn", 8: "morning", 11: "morning", 12: "afternoon",
                 16: "afternoon", 17: "evening", 19: "evening", 20: "night", 23: "night", 0: "night"}
        for hour, want in cases.items():
            with self.subTest(hour=hour):
                d = describe(base(DateTimeOriginal=f"2026:11:28 {hour:02d}:30:00"))
                self.assertEqual(d["settings"]["hour"], hour)
                self.assertEqual(d["capture"][-1], want)
                self.assertEqual(d["score"][-1], want)
                self.assertNotIn(want, d["express"])


class Clamp(unittest.TestCase):
    def test_clamped_low(self):
        self.assertEqual(em.bpm_from_shutter(30), 60)
        self.assertEqual(em.bpm_from_shutter(t_for_bpm(60)), 60)
        self.assertEqual(em.bpm_from_shutter(t_for_bpm(55)), 60)
        self.assertEqual(describe(base(ExposureTime=2.0))["bpm"], 60)

    def test_clamped_high(self):
        self.assertEqual(em.bpm_from_shutter(1 / 64000), 140)
        self.assertEqual(em.bpm_from_shutter(t_for_bpm(140)), 140)
        self.assertEqual(em.bpm_from_shutter(t_for_bpm(150)), 140)

    def test_unclamped_inside(self):
        self.assertEqual(em.bpm_from_shutter(t_for_bpm(61)), 61)
        self.assertEqual(em.bpm_from_shutter(t_for_bpm(139)), 139)


class Flash(unittest.TestCase):
    def test_not_fired(self):
        for v in (16, 24, 0):
            with self.subTest(flash=v):
                d = describe(base(Flash=v))
                self.assertNotIn(em.FLASH_PHRASE, d["express"])
                self.assertFalse(d["settings"]["flash_fired"])

    def test_fired(self):
        for v in (25, 9, 1):
            with self.subTest(flash=v):
                d = describe(base(Flash=v))
                self.assertIn(em.FLASH_PHRASE, d["express"])
                self.assertTrue(d["settings"]["flash_fired"])
                self.assertNotIn(em.FLASH_PHRASE, d["capture"])
                self.assertNotIn(em.FLASH_PHRASE, d["score"])

    def test_missing(self):
        d = describe(base())
        self.assertNotIn(em.FLASH_PHRASE, d["express"])
        self.assertFalse(d["settings"]["flash_fired"])


class LightValue(unittest.TestCase):
    def test_computed_matches_exiftool(self):
        for fixture in (LONDON, BARCELONA):
            with self.subTest(model=fixture["Model"]):
                exif = copy.deepcopy(fixture)
                exiftool_lv = exif.pop("LightValue")
                self.assertAlmostEqual(em.light_value(exif), exiftool_lv, delta=0.01)
                self.assertAlmostEqual(describe(exif)["settings"]["light_value"], exiftool_lv, delta=0.01)

    def test_present_value_used(self):
        self.assertEqual(em.light_value(base(LightValue=9.5)), 9.5)


class Optional(unittest.TestCase):
    def test_required_only(self):
        d = describe(base())
        self.assertEqual(d["context"], {})
        self.assertIsNone(d["settings"]["focal_35mm"])
        self.assertIsNone(d["settings"]["hour"])
        # transients, grain, light, depth -- no width, no time of day
        self.assertEqual(len(d["capture"]), 4)
        self.assertEqual(len(d["score"]), 4)
        self.assertEqual(len(d["express"]), 5)
        for m in em.MODES:
            self.assertTrue(all(isinstance(p, str) and p for p in d[m]))
        json.dumps(d)  # serialisable

    def test_each_optional_removed_from_fixture(self):
        for key in ("LightValue", "FocalLength", "FocalLengthIn35mmFormat", "DateTimeOriginal",
                    "OffsetTimeOriginal", "Flash", "Orientation", "Make", "Model",
                    "GPSLatitude", "GPSLongitude"):
            with self.subTest(removed=key):
                exif = copy.deepcopy(LONDON)
                del exif[key]
                d = describe(exif)
                self.assertEqual(d["bpm"], 68)

    def test_focal_missing_uses_raw_fnumber(self):
        exif = copy.deepcopy(LONDON)
        del exif["FocalLength"]
        self.assertEqual(describe(exif)["settings"]["equivalent_f_number"], 1.6)
        self.assertIn(em.DEPTH[0][1], describe(exif)["capture"])

    def test_bad_optional_values_ignored(self):
        d = describe(base(DateTimeOriginal="garbage", Flash="yes", FocalLengthIn35mmFormat=0,
                          GPSLatitude="51.5", GPSLongitude=None))
        self.assertIsNone(d["settings"]["hour"])
        self.assertFalse(d["settings"]["flash_fired"])
        self.assertIsNone(d["settings"]["focal_35mm"])
        self.assertEqual(d["context"], {})


class Required(unittest.TestCase):
    def test_missing_each(self):
        for key in em.REQUIRED:
            with self.subTest(missing=key):
                exif = copy.deepcopy(LONDON)
                del exif[key]
                with self.assertRaises(MissingCameraSettings) as cm:
                    describe(exif)
                self.assertIn(key, str(cm.exception))

    def test_zero_or_bad_each(self):
        for key in em.REQUIRED:
            for bad in (0, -1, None, "", "1/60", True, math.nan, math.inf):
                with self.subTest(key=key, value=bad):
                    exif = copy.deepcopy(LONDON)
                    exif[key] = bad
                    with self.assertRaises(MissingCameraSettings):
                        describe(exif)
                    with self.assertRaises(MissingCameraSettings):
                        em.require_settings(exif)

    def test_empty(self):
        with self.assertRaises(MissingCameraSettings) as cm:
            describe({})
        for key in em.REQUIRED:
            self.assertIn(key, str(cm.exception))
        self.assertIsInstance(cm.exception, ValueError)


if __name__ == "__main__":
    unittest.main()
