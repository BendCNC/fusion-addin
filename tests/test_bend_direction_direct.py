"""Direct per-bend direction measurement (inner cylinder skin vs. anchored top skin)
on synthetic parts in both world orientations; the outline-chirality method is run
as well and its misses are reported, not asserted."""
import unittest

from synthetic_parts import PARTS, T, K, build_part
from test_export_geometry import EXPORTER

CHIRALITY_REPORT = []


def direct_directions(part):
    spans = EXPORTER._folded_bend_spans(part["faces"], part["neighbors"], T)
    labels = EXPORTER._sheet_side_labels(spans)
    top, conf, detail = EXPORTER._anchor_top_label(part["faces"], labels, part["anchor"], T)
    if top is None:
        return {}, detail
    dirs = EXPORTER._direct_span_directions(spans, labels, top)
    return {spans[i]["inner"].split("_")[0][1:]: d for i, d in dirs.items()}, conf


class DirectBendDirectionTest(unittest.TestCase):
    def test_synthetic_parts_both_orientations(self):
        for name, spec in PARTS.items():
            for flip in (False, True):
                with self.subTest(part=name, flipped=flip):
                    part = build_part(spec, flip=flip)
                    got, conf = direct_directions(part)
                    self.assertEqual(conf, "clear")
                    self.assertEqual(got, part["expected"])

    def test_flat_pattern_offset_from_folded_body(self):
        # Fusion can place the flat pattern away from the folded body along its normal.
        for name, spec in PARTS.items():
            for flip in (False, True):
                with self.subTest(part=name, flipped=flip):
                    part = build_part(spec, flip=flip)
                    a = dict(part["anchor"])
                    n = a["normal"]
                    a["point"] = [p + 0.6 * v for p, v in zip(a["point"], n)]
                    got, conf = direct_directions(dict(part, anchor=a))
                    self.assertEqual(conf, "offset")
                    self.assertEqual(got, part["expected"])

    def test_full_geometry_uses_direct_and_reports_chirality(self):
        for name, spec in PARTS.items():
            for flip in (False, True):
                part = build_part(spec, flip=flip)
                geo = EXPORTER._folded_body_bend_geometry(part["graph"], part["faces"], part["neighbors"],
                                                          T, K, anchor=part["anchor"])
                old = EXPORTER._folded_body_bend_geometry(part["graph"], part["faces"], part["neighbors"], T, K)
                chir = {k: v["direction"] for k, v in old["bends"].items()}
                wrong = sorted(k for k, d in part["expected"].items() if chir.get(k) not in (None, d))
                unresolved = sorted(k for k in part["expected"] if chir.get(k) is None)
                CHIRALITY_REPORT.append((name, flip, wrong, unresolved))
                with self.subTest(part=name, flipped=flip):
                    for sid, rec in geo["bends"].items():
                        # direct wins whenever the bend is resolved; conflicts surface as warnings
                        self.assertEqual(rec["direction"], part["expected"][sid])
                        self.assertIn(rec["directionMethod"], ("direct", "direct+chirality", "conflict"))
                        if rec["conflict"]:
                            self.assertTrue(any(w.startswith("B%s:" % sid) for w in geo["warnings"]))

    def test_no_global_side_never_guesses(self):
        # Without chirality and without a clear anchor the global side is unknown;
        # the direct relative directions must not be applied (a wrong bit mirrors the part).
        for name in ("Z bracket", "L bracket", "open box"):
            part = build_part(PARTS[name])
            offset = dict(part["anchor"], point=[p + 0.6 * v for p, v in
                                                 zip(part["anchor"]["point"], part["anchor"]["normal"])])
            for a in (None, offset):
                with self.subTest(part=name, anchor="none" if a is None else "offset"):
                    geo = EXPORTER._folded_body_bend_geometry(part["graph"], part["faces"],
                                                              part["neighbors"], T, K, anchor=a)
                    self.assertEqual(geo["diag"]["directGlobalSide"]["source"], "undetermined")
                    for rec in geo["bends"].values():
                        self.assertIsNone(rec["directDirection"])

    def test_conflict_marks_bend(self):
        bends = [{"id": 1, "angle_deg": 90.0, "direction": "UP"}]
        EXPORTER._apply_folded_body_geometry(bends, {"bends": {"1": {
            "angle_deg": 90.0, "turn_deg": 90.0, "radius_in": 0.03, "direction": "DOWN",
            "directDirection": "DOWN", "chiralityDirection": "UP", "conflict": True,
            "directionMethod": "conflict"}}})
        self.assertEqual((bends[0]["direction"], bends[0]["directionSource"]), ("DOWN", "conflict"))
        self.assertEqual(bends[0]["directionConflict"], {"direct": "DOWN", "chirality": "UP"})

    def test_inconsistent_tangency_rejected(self):
        spans = [{"innerPlanes": ["a", "b"], "outerPlanes": ["c", "d"]},
                 {"innerPlanes": ["a", "c"], "outerPlanes": ["e", "f"]}]
        self.assertIsNone(EXPORTER._sheet_side_labels(spans))

    @classmethod
    def tearDownClass(cls):
        if CHIRALITY_REPORT:
            print("\nOutline-chirality method on synthetic parts:")
            for name, flip, wrong, unresolved in CHIRALITY_REPORT:
                print("  %-14s %-8s wrong=[%s] unresolved=[%s]" % (
                    name, "flipped" if flip else "upright", ",".join(wrong), ",".join(unresolved)))


if __name__ == "__main__":
    unittest.main()
