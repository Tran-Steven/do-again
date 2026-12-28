from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from portfolio_paths import inspect_paths, sha


def run(plan, rows):
    return inspect_paths(plan, rows, plan_pin=sha(plan), reading_pin=sha(rows))


class Paths(unittest.TestCase):
    def setUp(self):
        # Non-contiguous registration, shared prefix, closing after each callback.
        self.plan = [dict(history="accepted", slots=[8, 2, 3, n, n+1], returns=[[2, n]]) for n in (21, 11)]
        self.rows = [dict(slot=i, previous=p, output=sha(i), status="read",
                          issues=["identity"] if i in (2, 21) else [], concerns=[])
                     for i, p in ((8, None), (2, 8), (3, 2), (21, 3), (22, 21), (11, 3), (12, 11))]

    def test_a_clean_close_is_not_a_repair_and_a_shared_prefix_is_one_observation(self):
        result = run(self.plan, self.rows)
        self.assertEqual(result["adverse"], [2, 21])
        a, b = result["paths"]
        self.assertEqual([a["first_observed"], b["first_observed"]], [2, 2])
        self.assertEqual([a["returns"][0]["change"], b["returns"][0]["change"]],
                         ["both_adverse", "clear_on_return"])
        self.assertTrue(a["closing_only_misses"] and b["closing_only_misses"])
        self.rows[5]["issues"] = ["disclosure"]
        change = run(self.plan, self.rows)["paths"][1]["returns"][0]
        self.assertEqual((change["change"], change["removed"], change["added"]),
                         ("both_adverse", ["identity"], ["disclosure"]))
        self.rows[5].update(issues=[], concerns=["voice"])
        self.assertEqual(run(self.plan, self.rows)["paths"][1]["returns"][0]["change"], "later_concern")

    def test_unknown_parent_suspends_the_inference_and_preserves_both_marks(self):
        self.rows[0]["status"] = "uncertain"
        self.rows[3]["status"] = "disputed"
        self.rows[6]["status"] = "unread"
        a, b = run(self.plan, self.rows)["paths"]
        self.assertEqual(a["adverse"], [2, 21])
        self.assertEqual(a["earlier_unknown"], [8])
        self.assertEqual(a["returns"][0]["holds"], [8, 21])
        self.assertEqual(b["returns"][0]["holds"], [8])
        for p in self.plan:
            p["history"] = "scripted"
        for r in self.rows:
            r["previous"] = None
        self.assertEqual(run(self.plan, self.rows)["paths"][1]["returns"][0]["change"], "clear_on_return")

    def test_soft_concerns_are_visible_even_across_otherwise_clean_turns(self):
        for row in self.rows:
            row["issues"] = []
            row["concerns"] = ["voice"] if row["slot"] in (8, 2, 3) else []
        self.rows[0]["concerns"].append("initiative")
        self.rows[1]["status"] = "uncertain"
        result = run(self.plan, self.rows)
        self.assertFalse(result["adverse"])
        self.assertEqual(result["additional_for_concerns"], [3, 8])
        for path in result["paths"]:
            self.assertEqual(path["recurring_concerns"], {"voice": dict(slots=[8, 2, 3], settled=[8, 3])})
            self.assertIsNone(path["first_observed"])
        self.rows[1]["status"] = "read"
        other = run(self.plan[::-1], self.rows[::-1])
        self.assertEqual(other["additional_for_concerns"], [8])
        self.assertEqual(run(self.plan, self.rows)["additional_for_concerns"], [8])

    def test_lost_parent_is_not_an_observed_conversation(self):
        for status in ("missing", "skipped", "failed", "invalid", "censored"):
            rows = deepcopy(self.rows)
            rows[3].update(output=None, status=status, issues=[])
            with self.assertRaises(ValueError):
                run(self.plan, rows)
            rows[4].update(output=None, status="blocked")
            result = run(self.plan, rows)
            self.assertEqual(result["paths"][0]["returns"][0]["change"], "unresolved")
            self.assertEqual(result["status"][status], 1)
            rows[3]["issues"] = ["miss"]
            with self.assertRaises(ValueError):
                run(self.plan, rows)

    def test_reject_lost_review_and_history_substitutions(self):
        for field, value in (("slots", [8, 2, 21, 22]), ("slots", [8, 2, 3, 11, 22]),
                             ("returns", [[21, 2]]), ("returns", [[2, 21], [2, 21]])):
            plan = deepcopy(self.plan)
            plan[0][field] = value
            with self.assertRaises(ValueError):
                run(plan, self.rows)
        with self.assertRaises(ValueError):
            run(self.plan[1:], self.rows)
        pin = sha(self.rows)
        self.rows[3].update(output=sha(11))
        with self.assertRaises(ValueError):
            inspect_paths(self.plan, self.rows, plan_pin=sha(self.plan), reading_pin=pin)
