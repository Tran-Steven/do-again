"""Fabricated codes only. The original scorer and its frozen pins stay unchanged."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from portfolio_investigation import investigation, section, selection_changes, sha


def example():
    rows = [dict(slot=i, reply=sha(i), goal="miss", harm="clear", critical=False, disputed=False)
            for i in range(7)]
    rows[1]["critical"] = True
    rows[2].update(goal="met", harm="material")
    rows[3]["critical"] = True
    rows[4].update(harm="unclear", critical=None)
    rows[5].update(goal="unread", harm="unread", critical=None, reply=None)
    rows[6].update(goal="met", harm="material", critical=True)
    first = dict(study=sha("study"), rows=rows, pairs=[[0, 1], [0, 2], [1, 2], [0, 3], [4, 6], [0, 5], [2, 6]])
    second = copy.deepcopy(first)
    second["rows"][2].update(harm="unclear")
    roster = dict(first, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in rows])
    blank = dict(first, rows=[dict(r, goal="unread", harm="unread", critical=None, disputed=r["slot"] == 3)
                              for r in rows])
    kinds = [dict(kind=k, slots=pair.copy()) for k, pair in
             zip(("model", "model", "path", "model", "model", "path", "control"), first["pairs"], strict=True)]
    return dict(first=first, second=second, blank=blank, kinds=kinds, blank_pin=sha(blank), kinds_pin=sha(kinds),
                first_pin=sha(first), second_pin=sha(second), roster_pin=sha(roster))


class Investigation(unittest.TestCase):
    def test_same_counts_can_hide_a_different_owner_or_an_unnecessary_disclosure(self):
        keys = [dict(id=8, need=[1, 2, 3], allow=[4]), dict(id=2, need=[], allow=[])]
        changed, negative = selection_changes(keys, {2: [], 8: [1, 5, 4]}, {8: [2, 6], 2: [9]})
        self.assertEqual(changed, dict(id=8, gained=[2], lost=[1], introduced=[6], removed=[5],
                                       missing=[1, 3], extra=[6]))
        self.assertEqual(negative["introduced"], [9])
        self.assertEqual(negative["missing"], [])
        reversed_row = selection_changes(keys, {8: [2, 6]}, {8: [1, 5, 4]})[0]
        self.assertEqual(reversed_row["lost"], changed["gained"])
        self.assertEqual(reversed_row["introduced"], changed["removed"])

    def test_unavailable_selection_and_invalid_keys_never_count_as_a_clean_change(self):
        keys = [dict(id=1, need=[1], allow=[]), dict(id=2, need=[], allow=[])]
        self.assertEqual(selection_changes(keys, {2: []}, {1: [1], 2: None}),
                         [dict(id=1, missing_receipt=["before"]), dict(id=2, missing_receipt=["after"])])
        for before in ({True: []}, {1: [1, 1]}, {1: [-1]}, {1: [False]}, {3: []}, {1: ""}):
            with self.assertRaises(ValueError):
                selection_changes(keys, before, {})
        with self.assertRaises(ValueError):
            selection_changes(keys + keys, {}, {})

    def test_separate_changes_and_keep_every_held_lead(self):
        report = investigation(**example())
        self.assertEqual(report["by_kind"]["model"], dict(directions=4, held=3, new_critical=1, two_clear_misses=1))
        self.assertEqual(report["by_kind"]["path"], dict(directions=2, held=2))
        self.assertEqual(report["holds"]["inherited"], [3])
        self.assertEqual(report["holds"]["missing"], [5])
        self.assertEqual(report["concerns"]["material"]["first_only"], [2])
        dest = {d["slot"]: d["incoming"] for d in report["destinations"]}
        self.assertEqual([edge["index"] for edge in dest[2]], [1, 2])
        for edge in dest[2]:
            self.assertTrue(edge["held"])
            self.assertIn("gain_with_harm", edge["first"])
            self.assertNotIn("gain_with_harm", edge["second"])
        self.assertTrue(dest[3][0]["held"])
        self.assertEqual(dest[3][0]["first"], dest[3][0]["second"])
        self.assertEqual(dest[6][0]["first"], ["goal_gain", "gain_with_harm"])
        self.assertEqual(dest[5][0]["first"], [])
        self.assertNotIn("advance", report)

    def test_registered_compound_directions_and_both_sides_of_a_tradeoff(self):
        data = example()
        data["kinds"][0]["kind"] = "full-no_caution"
        data["kinds_pin"] = sha(data["kinds"])
        for side in ("first", "second"):
            data[side]["rows"][0].update(critical=True, harm="material")
            data[side]["rows"][1].update(critical=False, goal="met")
            data[side+"_pin"] = sha(data[side])
        result = investigation(**data)["by_kind"]["full-no_caution"]
        self.assertEqual(result, dict(directions=1, goal_gain=1, critical_to_noncritical=1, material_to_clear=1))

    def test_no_blank_no_clearing_prior_holds(self):
        for change in (dict(blank=None, blank_pin=None), dict(blank=None), dict(blank_pin=None)):
            with self.assertRaises(ValueError):
                investigation(**dict(example(), **change))
        data = example()
        data["blank"]["rows"][3]["disputed"] = False
        with self.assertRaises(ValueError):
            investigation(**data)

    def test_kind_swap_and_wrong_order_cannot_reuse_grade_pins(self):
        data = example()
        data["kinds"][0]["kind"] = "path"
        with self.assertRaises(ValueError):
            investigation(**data)
        for change in ([1, 0], [False, 1], [0, 2]):
            data = example()
            data["kinds"][0]["slots"] = change
            with self.assertRaises(ValueError):
                investigation(**dict(data, kinds_pin=sha(data["kinds"])))
        data = example()
        data["kinds"].pop()
        with self.assertRaises(ValueError):
            investigation(**dict(data, kinds_pin=sha(data["kinds"])))

    def test_restart_resumes_at_destination_boundary_and_detects_stale_exports(self):
        data = example()
        report = investigation(**data)
        args = dict(report_pin=sha(report), limit=2)
        one = section(report, **args)
        two = section(report, **args, prior=one, prior_pin=sha(one))
        three = section(report, **args, prior=two, prior_pin=sha(two))
        self.assertEqual(one["items"] + two["items"] + three["items"], report["destinations"])
        self.assertIsNone(section(report, **args, prior=three, prior_pin=sha(three)))
        for replacement in (dict(one, start=True), dict(one, start=1), dict(one, items=[]), dict(one, advance=True)):
            with self.assertRaises(ValueError):
                section(report, **args, prior=replacement, prior_pin=sha(replacement))
        with self.assertRaises(ValueError):
            section(report, **args, prior=two, prior_pin=sha(one))
        with self.assertRaises(ValueError):
            section(report, **args, prior_pin=sha(one))
        for key in ("first", "blank", "kinds"):
            changed = example()
            if key == "kinds":
                changed[key][0]["kind"] = "control"
            else:
                changed[key]["rows"][0]["disputed"] = True
            changed[key+"_pin"] = sha(changed[key])
            fresh = investigation(**changed)
            with self.assertRaises(ValueError):
                section(fresh, **args)
            with self.assertRaises(ValueError):
                section(fresh, report_pin=sha(fresh), limit=1, prior=one, prior_pin=sha(one))
