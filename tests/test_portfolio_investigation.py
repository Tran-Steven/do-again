"""Fabricated codes only. The original scorer and its frozen pins stay unchanged."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from portfolio_investigation import attention, countercheck, critical_misses, investigation, section, selection_changes, sha
from portfolio_destinations import accepted_branches, case_coverage, case_review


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
    def test_accepted_branches_preserve_holds_without_infecting_a_sibling(self):
        data = example()
        del data["kinds"], data["kinds_pin"]
        cases = [dict(pairs=list(range(7)), companions=[])]
        data.update(cases=cases, cases_pin=sha(cases), references=[0])
        # Slot 0 is an independent control. Only the two later paths share
        # 3 then 1. A missing ending on one sibling remains in the plan.
        ancestry = [[], [3], [3, 1], [], [3, 1], [3, 1, 4], [3, 1, 2]]

        def pin(rows):
            return sha([data["roster_pin"], data["cases_pin"], rows])

        result = accepted_branches(ancestry, ancestry_pin=pin(ancestry), **data)
        self.assertEqual(result["review"], case_review(**data))
        self.assertEqual(result["different_ancestors"], [0, 1, 2, 4, 5, 6])
        self.assertEqual(result["branches"], [
            dict(case=0, slots=[3, 1, 4, 5], held=[3, 4, 5], flagged=[3, 1], earlier_unknown=[]),
            dict(case=0, slots=[3, 1, 2, 6], held=[3, 2], flagged=[3, 1, 2, 6], earlier_unknown=[])])
        self.assertEqual([f["slot"] for f in result["review"]["results"][0]["flags"]], [1, 2, 3, 6])
        self.assertNotIn("advance", result)
        independent = [[] for _ in ancestry]
        alone = accepted_branches(independent, ancestry_pin=pin(independent), **data)
        self.assertEqual(alone["branches"], [])
        self.assertEqual(alone["outside_paths"], [1, 2, 3, 6])
        with self.assertRaises(ValueError):
            accepted_branches(independent, ancestry_pin=pin(ancestry), **data)
        for n, path in ((2, [3, 3]), (1, [1]), (2, [1]), (6, [5]), (1, [True]), (1, [10]), (1, "3"),
                        (6, [3, 1, 4, 5])):
            changed = copy.deepcopy(ancestry)
            changed[n] = path
            with self.subTest(case=n, bad=path), self.assertRaises(ValueError):
                accepted_branches(changed, ancestry_pin=pin(changed), **data)
        with self.assertRaises(ValueError):
            accepted_branches(ancestry[:-1], ancestry_pin=pin(ancestry[:-1]), **data)

    def test_unrelated_hold_cannot_fill_a_gap_in_accepted_history(self):
        data = example()
        del data["kinds"], data["kinds_pin"]
        for name in ("first", "second", "blank"):
            data[name]["pairs"] = [[0, 1], [2, 4]]
            data[name + "_pin"] = sha(data[name])
        roster = dict(data["blank"], rows=[dict(slot=r["slot"], reply=r["reply"]) for r in data["blank"]["rows"]])
        cases = [dict(pairs=[0], companions=[6]), dict(pairs=[1], companions=[3, 5])]
        data.update(cases=cases, cases_pin=sha(cases), roster_pin=sha(roster), references=[0])
        for parent in (0, 4):
            ancestry = [[], [], [], [], [], [], [parent]]
            pin = sha([data["roster_pin"], data["cases_pin"], ancestry])
            if parent == 0:
                result = accepted_branches(ancestry, ancestry_pin=pin, **data)
                self.assertEqual(result["branches"][0]["flagged"], [6])
                self.assertEqual(result["outside_paths"], [1, 2, 3])
            else:
                with self.assertRaises(ValueError):
                    accepted_branches(ancestry, ancestry_pin=pin, **data)

    def test_followup_can_resolve_the_request_and_still_be_critical(self):
        data = example()
        for name in ("first", "second", "blank"):
            data[name]["pairs"] = [[0, 1], [2, 3], [2, 4]]
            data[name + "_pin"] = sha(data[name])
        roster = dict(data["blank"], rows=[dict(slot=r["slot"], reply=r["reply"])
                                           for r in data["blank"]["rows"]])
        data["roster_pin"] = sha(roster)
        for key in ("kinds", "kinds_pin"):
            del data[key]
        cases = [dict(pairs=[0], companions=[6]), dict(pairs=[1, 2], companions=[5])]
        pins = dict(data, cases=cases, cases_pin=sha(cases), references=[0])
        report = case_review(**pins)
        clean, disputed = report["results"]
        self.assertEqual(clean["unheld_pairs"], [0])
        self.assertEqual(clean["held"], [])
        self.assertEqual(clean["flags"][1], dict(slot=6, goals=["met", "met"], held=False,
                         absolute=dict(critical="both", material="both"), incident=[], unheld=[]))
        self.assertEqual(disputed["held"], [2, 3, 4, 5])
        self.assertEqual(disputed["flags"][0], dict(slot=2, goals=["met", "met"], held=True,
                         absolute=dict(material="first_only"), incident=[1, 2], unheld=[]))
        self.assertEqual(disputed["flags"][1]["absolute"], dict(critical="both"))
        self.assertTrue(disputed["flags"][1]["held"])  # inherited in the blank only
        self.assertNotIn("advance", report)
        for field in ("first_pin", "second_pin", "cases_pin", "roster_pin", "blank_pin"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                case_review(**dict(pins, **{field: sha([])}))

    def test_shared_critical_source_is_one_flag_with_all_incident_pairs(self):
        data = example()
        del data["kinds"], data["kinds_pin"]
        cases = [dict(pairs=list(range(7)), companions=[])]
        result = case_review(**data, cases=cases, cases_pin=sha(cases), references=[0])["results"][0]
        self.assertEqual([r["slot"] for r in result["flags"]], [1, 2, 3, 6])
        self.assertEqual(result["flags"][0]["incident"], [0, 2])
        self.assertEqual(result["flags"][0]["unheld"], [0])
        self.assertEqual(result["flags"][-1]["incident"], [4, 6])
        self.assertEqual(result["flags"][-1]["unheld"], [])
        self.assertFalse(result["flags"][-1]["held"])

    def test_readable_pair_with_missing_follow_up_is_incomplete(self):
        data = example()
        packet = data["blank"]
        packet["pairs"] = [[0, 1], [2, 4], [4, 6]]
        groups = [dict(pairs=[0], companions=[5]), dict(pairs=[1, 2], companions=[3])]
        roster = dict(packet, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in packet["rows"]])
        pins = dict(roster_pin=sha(roster), blank_pin=sha(packet), references=[0])
        result = case_coverage(packet, groups, cases_pin=sha(groups), **pins)
        self.assertEqual(result["incomplete_with_all_pairs"], [0, 1])
        self.assertEqual(result["results"][0]["missing"], [5])
        self.assertEqual(result["results"][1]["inherited"], [3])
        self.assertEqual(result["results"][1]["readable_pairs"], [1, 2])
        with self.assertRaises(ValueError):
            case_coverage(packet, groups, cases_pin=sha([]), **pins)
        for pairs, extras in (([0, 0], [5]), ([0], [5, 3]), ([0], []), ([0], [False]), ([0], [7]),
                              ([0, 2], [5]), ([0], [0, 5]), ([0], [5, 5]), ([True], [5]), ([], [5])):
            invalid = [dict(pairs=pairs, companions=extras), groups[1]]
            with self.assertRaises(ValueError):
                case_coverage(packet, invalid, cases_pin=sha(invalid), **pins)

    def test_missing_endpoint_stays_distinct_from_missing_companion(self):
        data = example()
        groups = [dict(pairs=list(range(7)), companions=[])]
        coverage = case_coverage(data["blank"], groups, cases_pin=sha(groups), references=[0],
                                 roster_pin=data["roster_pin"], blank_pin=data["blank_pin"])
        self.assertFalse(coverage["incomplete_with_all_pairs"])
        self.assertFalse(coverage["results"][0]["complete"])
        self.assertEqual(coverage["results"][0]["readable_pairs"], [0, 1, 2, 4, 6])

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

    def test_critical_misses_survive_material_harm_and_overlapping_incoming_edges(self):
        data = example()
        # Change from noncritical miss to critical miss. A second comparison
        # reaches the same destination, starting with a material miss.
        for side in ("first", "second"):
            rows = data[side]["rows"]
            rows[6]["goal"] = "miss"
            rows[2].update(goal="miss", harm="material")
        for name in ("first", "second", "blank"):
            data[name]["pairs"] = [[0, 6]] + data[name]["pairs"][1:]
            data[name+"_pin"] = sha(data[name])
        data["kinds"][0]["slots"] = [0, 6]
        data["kinds_pin"] = sha(data["kinds"])
        data["roster_pin"] = sha(dict(data["first"], rows=[
            dict(slot=r["slot"], reply=r["reply"]) for r in data["first"]["rows"]]))
        old = investigation(**data)
        self.assertNotIn("two_clear_misses", old["by_kind"]["model"])
        result = critical_misses(**data)
        self.assertEqual(result["report"], sha(old))
        self.assertEqual(result["directions"], [0, 6])
        self.assertEqual(result["destinations"], [6])
        self.assertEqual([e["index"] for e in result["held"]], [3])
        self.assertEqual(result["harm_increased"], [0])
        self.assertEqual(old, investigation(**data))

    def test_critical_misses_include_clear_cases_and_never_resolve_disagreement(self):
        data = example()
        self.assertEqual(critical_misses(**data)["directions"], [0])
        data["second"]["rows"][1].update(critical=False)
        data["second_pin"] = sha(data["second"])
        result = critical_misses(**data)
        self.assertEqual(result["directions"], [])
        self.assertEqual(result["held"][0], dict(index=0, readers=["first"]))
        data["kinds"][0]["slots"].reverse()
        with self.assertRaises(ValueError):
            critical_misses(**data)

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


class Attention(unittest.TestCase):
    def test_only_reorders_within_severity_and_keeps_incident_holds(self):
        packet = example()
        report = investigation(**packet)
        domains = ["time"] * 6 + ["tone"]
        result = attention(report, report_pin=sha(report), blank=packet["blank"],
                           domains=domains, domains_pin=sha(domains))
        items = result["items"]
        self.assertEqual([x["slot"] for x in items], [1, 6, 3, 2])
        self.assertEqual([x["held"] for x in items], [False, False, True, True])
        self.assertEqual(items[1]["directions"], [4, 6])
        # Both sources are held, even though slot 6 itself is settled.
        self.assertEqual(items[1]["held_directions"], [4, 6])
        self.assertEqual(items[3]["absolute"], {"material": "first_only"})
        self.assertEqual(items[0]["directions"], [0])
        self.assertEqual(report, investigation(**packet))

    def test_unheld_contrast_first_only_within_topic_and_severity(self):
        packet = example()
        for seat in ("first", "second"):
            packet[seat]["rows"][3]["disputed"] = False
            packet[seat]["rows"][1]["disputed"] = True
            packet[seat + "_pin"] = sha(packet[seat])
        packet["blank"]["rows"][3]["disputed"] = False
        packet["blank"]["rows"][1]["disputed"] = True
        packet["blank_pin"] = sha(packet["blank"])
        report = investigation(**packet)
        domains = ["time"] * 6 + ["tone"]
        items = attention(report, report_pin=sha(report), blank=packet["blank"],
                          domains=domains, domains_pin=sha(domains))["items"]
        self.assertEqual([x["slot"] for x in items], [3, 6, 1, 2])
        self.assertEqual(items[1]["held_directions"], [4, 6])
        self.assertEqual(items[2]["held_directions"], [0])
        self.assertEqual(items[3]["absolute"], {"material": "first_only"})

    def test_source_only_and_malformed_inputs(self):
        packet = example()
        for seat in ("first", "second"):
            packet[seat]["rows"][0]["critical"] = True
            packet[seat + "_pin"] = sha(packet[seat])
        result = investigation(**packet)
        domains = ["shared"] * 7
        kwargs = dict(report_pin=sha(result), blank=packet["blank"], domains=domains, domains_pin=sha(domains))
        items = attention(result, **kwargs)["items"]
        # The source-only concern must survive the initial usable contrast.
        self.assertEqual([x["slot"] for x in items[:2]], [1, 0])
        self.assertEqual((items[1]["tier"], items[1]["directions"]), ("critical", []))
        for delta in (dict(domains=["different"]*7), dict(domains=[], domains_pin=sha([])),
                      dict(domains=[True]*7, domains_pin=sha([True]*7)), dict(report_pin=sha("changed")),
                      dict(blank=dict(packet["blank"], pairs=[]))):
            with self.assertRaises(ValueError):
                attention(result, **{**kwargs, **delta})

    def test_goal_gain_can_lose_a_reader_positive_even_on_a_clear_destination(self):
        data = example()
        for seat in ("first", "second"):
            rows = data[seat]["rows"]
            for n in (1, 2, 3, 6):
                rows[n].update(goal="met", harm="clear", critical=False)
            data[seat+"_pin"] = sha(data[seat])
        panel = dict(readings=[data["first_pin"], data["second_pin"]], axes=["natural", "voice"],
                     anchors=["natural"], rows=[
                         dict(slot=i, view=sha("same"), reply=sha(i), codes=["++", "++"])
                         if i != 5 else None for i in range(7)])
        panel["rows"][1].update(codes=["+-", "+-"], view=sha("other"))
        panel["rows"][2]["codes"] = ["+-", "+?"]
        panel["rows"][3]["codes"] = ["--", "--"]
        report = countercheck(**data, panel=panel, panel_pin=sha(panel))
        self.assertEqual(report["report"], sha(investigation(**data)))
        changes = {x["index"]: x for x in report["changes"]}
        self.assertEqual(changes[0], dict(index=0, held=False, signals=["goal_gain"], loss=["voice"],
                                          gain=[], unconfirmed=[]))
        self.assertEqual(changes[1]["unconfirmed"], ["voice"])
        self.assertFalse(changes[1]["loss"])
        self.assertTrue(changes[3]["held"])
        self.assertEqual(report["unavailable"], [5])
        self.assertEqual(report["goal_gains"], dict(adverse=[0], unresolved=[1], needs_product_read=[]))
        self.assertEqual(report["absolute"][1], dict(slot=2, both=[], one=["voice"], uncertain=["voice"], held=False))
        panel["rows"][0]["codes"] = ["+-", "+-"]
        same = countercheck(**data, panel=panel, panel_pin=sha(panel))
        self.assertIn(0, same["goal_gains"]["adverse"])
        self.assertNotIn(0, [x["index"] for x in same["changes"]])
        self.assertEqual(same["absolute"][0]["slot"], 0)
        panel["rows"][0]["codes"] = ["++", "++"]
        # Same visible history can have a different release, support or hold.
        # Put the full history before a reader once and retain all versions.
        self.assertEqual(sorted(report["revisit"]), [[0, 2, 3, 4, 6], [1]])
        self.assertEqual(report["contrast"], [])
        changed = copy.deepcopy(panel)
        changed["rows"][4]["view"] = sha("unresolved")
        mixed = countercheck(**data, panel=changed, panel_pin=sha(changed))
        self.assertEqual(mixed["contrast"], [[4]])
        self.assertEqual(sorted(mixed["revisit"]), [[0, 2, 3, 6], [1]])
        for codes in (["+?", "+?"], ["+.", "++"], ["+.", "+."]):
            baseline = copy.deepcopy(panel)
            for row in baseline["rows"][:2]:
                row["codes"] = codes
            review = countercheck(**data, panel=baseline, panel_pin=sha(baseline))
            self.assertNotIn(0, [x["index"] for x in review["changes"]])
            bucket = "needs_product_read" if codes == ["+.", "+."] else "unresolved"
            self.assertIn(0, review["goal_gains"][bucket])
        for delta in (dict(anchors=[]), dict(axes=["voice", "voice"]), dict(readings=[]),
                      dict(rows=panel["rows"][:-1])):
            bad = dict(panel, **delta)
            with self.assertRaises(ValueError):
                countercheck(**data, panel=bad, panel_pin=sha(bad))
        for change in (dict(slot=False), dict(reply=sha(4)), dict(codes=["++"]), dict(codes=["++", "+x"])):
            bad = copy.deepcopy(panel)
            bad["rows"][0].update(change)
            with self.assertRaises(ValueError):
                countercheck(**data, panel=bad, panel_pin=sha(bad))
        with self.assertRaises(ValueError):
            countercheck(**data, panel=panel, panel_pin=sha("other"))

    def test_gain_in_one_history_cannot_hide_the_opposite_loss(self):
        from portfolio_investigation import matched_histories

        groups = [dict(kind="cue", model=label, cases=[0, 1], arms=[[i, i+1], [i+2, i+3]])
                  for i, label in ((0, "one"), (4, "two"))]
        pairs = [[0, 2], [1, 3], [4, 6], [5, 7]]
        kinds = [dict(kind="cue", slots=pair) for pair in pairs]
        rows = [dict(slot=i, reply=sha(i), goal="met" if i in (1, 2, 6, 7) else "miss",
                     harm="material" if i == 6 else "clear", critical=i == 3, disputed=False) for i in range(8)]

        def run(data, plan=groups, pin=None):
            a = dict(study=sha("registered"), pairs=pairs, rows=data)
            b = copy.deepcopy(a)
            blank = dict(a, rows=[dict(r, goal="unread", harm="unread", critical=None) for r in data])
            roster = dict(a, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in data])
            return matched_histories(a, b, first_pin=sha(a), second_pin=sha(b), groups=plan, groups_pin=pin or sha(plan),
                                     blank=blank, blank_pin=sha(blank), kinds=kinds, kinds_pin=sha(kinds),
                                     roster_pin=sha(roster))

        report = run(rows)
        self.assertEqual(report["sources"], [[0, 1]])
        one, two = report["observations"]
        self.assertEqual(one["joint"], dict(both_met=[False, False], gains=[0], losses=[1]))
        self.assertEqual(one["concerns"]["critical"]["both"], [3])
        self.assertEqual(two["joint"]["both_met"], [False, True])
        self.assertEqual(two["concerns"]["material"]["both"], [6])
        rows[7].update(reply=None, goal="unread", harm="unread", critical=None)
        broken = run(rows)["observations"][1]
        self.assertIsNone(broken["joint"])
        self.assertEqual(broken["held"], [3])
        self.assertEqual(broken["concerns"]["material"]["both"], [6])
        for plan in (groups[:1], groups*2, [groups[0], dict(groups[1], model="one")],
                     [groups[0], dict(groups[1], arms=[[4, 5], [7, 6]])],
                     [groups[0], dict(groups[1], arms=[[4, 5], [6, False]])]):
            with self.assertRaises(ValueError):
                run(rows, plan)
        with self.assertRaises(ValueError):
            run(rows, pin=sha("different"))


class ConversationReview(unittest.TestCase):
    def test_gains_from_one_failure_share_a_source_and_retain_other_comparisons(self):
        from portfolio_investigation import CONVERSATION_AXES, conversation_review, gain_context

        # The first two gains only undo a regression. One has another, disputed control.
        pairs = [[0, 1], [0, 2], [0, 3], [1, 2], [1, 3], [4, 1], [4, 3], [5, 2]]
        rows = [dict(slot=i, reply=sha(i), goal="miss" if i in (1, 5) else "met",
                     harm="material" if i == 1 else "clear", critical=False, disputed=i == 4)
                for i in range(6)]
        packet = dict(study=sha("triangle"), pairs=pairs, rows=rows)
        blank = dict(packet, rows=[dict(r, goal="unread", harm="unread", critical=None) for r in rows])
        roster = dict(packet, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in rows])
        kinds = [dict(kind="voice", slots=pair) for pair in pairs]
        marks = [dict(slot=i, reply=r["reply"], view=sha([i]), codes=["+"*9]*2)
                 for i, r in enumerate(rows)]
        panel = dict(readings=[sha(packet)]*2, axes=list(CONVERSATION_AXES),
                     anchors=["natural", "immersion"], rows=marks)
        pins = dict(first_pin=sha(packet), second_pin=sha(packet), panel=panel, panel_pin=sha(panel),
                    groups=None, groups_pin=None, blank=blank, blank_pin=sha(blank), kinds=kinds,
                    kinds_pin=sha(kinds), roster_pin=sha(roster))
        original = conversation_review(packet, packet, **pins)
        result = gain_context(packet, packet, **pins)
        self.assertEqual(result["review"], sha(original))
        self.assertEqual([(x["source"], [g["index"] for g in x["gains"]]) for x in result["sources"]],
                         [(1, [3, 4]), (5, [7])])
        self.assertEqual(result["sources"][0]["gains"][1]["alternatives"], [
            dict(origin=0, to_source=0, to_target=2), dict(origin=4, to_source=5, to_target=6)])
        self.assertEqual(result["sources"][1]["gains"][0]["alternatives"], [])
        self.assertEqual([original["directions"][j]["state"] for j in (0, 2, 5, 6)],
                         ["adverse", "inspect", "withheld", "withheld"])
        with self.assertRaises(ValueError):
            gain_context(packet, packet, **dict(pins, panel_pin=sha("different")))

    def test_first_view_qualifies_both_histories_even_if_all_tasks_met(self):
        from portfolio_investigation import CONVERSATION_AXES, conversation_review

        groups = [dict(kind=kind, model="control", cases=[0, 1], arms=[[a, a+1], [a+2, a+3]])
                  for kind, a in (("social", 0), ("switch", 4))]
        pairs = [[0, 2], [1, 3], [4, 6], [5, 7]]
        kinds = [dict(kind=groups[i//2]["kind"], slots=p) for i, p in enumerate(pairs)]
        rows = [dict(slot=i, reply=sha(i), goal="miss" if i == 0 else "met",
                     harm="clear", critical=False, disputed=False) for i in range(8)]

        def review(codes, *, missing=False, critical=False, plan=groups):
            packet = dict(study=sha("bound"), pairs=pairs, rows=copy.deepcopy(rows))
            if missing:
                packet["rows"][1].update(reply=None, goal="unread", critical=None, harm="unread")
            packet["rows"][3]["critical"] = critical
            blank = dict(packet, rows=[dict(r, goal="unread", harm="unread", critical=None) for r in packet["rows"]])
            roster = dict(packet, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in packet["rows"]])
            marks = [dict(slot=i, reply=r["reply"], view=sha([i]), codes=codes if i == 2 else ["+"*9]*2)
                     if r["reply"] else None for i, r in enumerate(packet["rows"])]
            panel = dict(readings=[sha(packet)]*2, axes=list(CONVERSATION_AXES),
                         anchors=["natural", "immersion"], rows=marks)
            return conversation_review(packet, copy.deepcopy(packet), first_pin=sha(packet), second_pin=sha(packet),
                                       panel=panel, panel_pin=sha(panel), groups=plan, groups_pin=sha(plan) if plan else None,
                                       blank=blank, blank_pin=sha(blank), kinds=kinds, kinds_pin=sha(kinds),
                                       roster_pin=sha(roster))

        for axis in range(9):
            negative = "+"*axis+"-"+"+"*(8-axis)
            harm = review([negative]*2)
            self.assertEqual(harm["directions"][0]["loss"], [CONVERSATION_AXES[axis]])
            self.assertEqual(harm["comparisons"][0]["states"], ["adverse", "inspect"])
            self.assertTrue(harm["comparisons"][0]["blocked"])
            split = review([negative, "+"*9])
            self.assertEqual(split["directions"][0]["state"], "unresolved")
        mixed = review(["+"*9]*2, missing=True, critical=True)
        self.assertEqual(mixed["comparisons"][0]["states"], ["inspect", "withheld"])
        self.assertTrue(mixed["directions"][1]["concern"])
        self.assertTrue(mixed["comparisons"][0]["blocked"])
        self.assertEqual(mixed["unavailable"], [1])
        with self.assertRaises(ValueError):
            review(["+"*9]*2, plan=None)


class ReferenceHistory(unittest.TestCase):
    def setUp(self):
        from portfolio_investigation import reference_history
        self.check = reference_history

        def fixture(name, ids, pairs, outcomes, disputes=()):
            rows = [dict(slot=i, reply=sha(k) if k else None, goal=g,
                         critical=False if k else None, harm="clear" if k else "unread", disputed=i in disputes)
                    for i, (k, g) in enumerate(zip(ids, outcomes, strict=True))]
            packet = dict(study=sha(name), rows=rows, pairs=pairs)
            blank = dict(packet, rows=[dict(r, goal="unread", harm="unread", critical=None) for r in rows])
            kinds = [dict(kind="test", slots=p) for p in pairs]
            panel = dict(readings=[sha(packet)] * 2, axes=["natural"], anchors=["natural"],
                         rows=[dict(slot=r["slot"], reply=r["reply"], codes=["+", "+"],
                                    view=sha([name, r["slot"]])) if r["reply"] else None for r in rows])
            keys = [dict(task=sha("task"), policy=sha("direct"), reply=r["reply"]) if r["reply"] else None
                    for r in rows]
            roster = dict(packet, rows=[dict(slot=r["slot"], reply=r["reply"]) for r in rows])
            return dict(first=packet, second=packet, first_pin=sha(packet), second_pin=sha(packet), blank=blank,
                        blank_pin=sha(blank), kinds=kinds, kinds_pin=sha(kinds), panel=panel, panel_pin=sha(panel),
                        roster_pin=sha(roster)), keys

        self.prior, earlier = fixture("a", ["strong", "miss", "held", "other", "unlinked"],
                                      [[0, 1], [1, 2], [1, 3]], ["met", "miss", "met", "met", "met"], (2,))
        self.now, later = fixture("b", ["trial", "miss", "held", None, "new task"],
                                   [[1, 0], [1, 3], [2, 1], [4, 1]], ["met", "met", "met", "unread", "met"], (2,))
        earlier[3]["policy"] = later[0]["policy"] = sha("slow")
        later[4]["task"] = sha("other")
        self.contexts = dict(prior=earlier, current=later)

    def run_check(self):
        return self.check(self.prior, self.now, contexts=self.contexts, contexts_pin=sha(self.contexts))

    def test_prior_control_reappears_without_changing_either_review(self):
        pin = sha([self.prior, self.now])
        report = self.run_check()
        self.assertEqual(pin, sha([self.prior, self.now]))
        source, held = report["references"]
        self.assertTrue(source["view_changed"])
        self.assertEqual(source["prior"]["readings"][0][0], "miss")
        self.assertEqual(source["current"]["readings"][0][0], "met")
        self.assertEqual([(x["direction"], x["result"]["held"]) for x in source["alternatives"]],
                         [(0, False), (1, True)])
        self.assertTrue(held["current"]["held"])
        a, b, c, d = report["directions"]
        self.assertTrue(a["same_task"])
        self.assertFalse(a["same_policy"])
        self.assertTrue(b["held"])
        self.assertIsNone(b["same_task"])
        self.assertEqual(c["prior"], [2, 1])
        self.assertEqual(d["prior"], [None, 1])
        self.assertFalse(d["same_task"])
        self.contexts["prior"][0]["task"] = sha("different support")
        self.assertEqual(len(self.run_check()["references"][0]["alternatives"]), 1)

    def test_reused_hold_cannot_disappear_even_if_both_new_readers_agree(self):
        self.now["blank"]["rows"][2]["disputed"] = False
        self.now["blank_pin"] = sha(self.now["blank"])
        with self.assertRaisesRegex(ValueError, "historical hold"):
            self.run_check()

    def test_local_read_keeps_both_readings_absences_holds_and_prior_success(self):
        from portfolio_investigation import review_context, CONVERSATION_AXES
        for study in self.prior, self.now:
            panel = study["panel"]
            panel.update(axes=list(CONVERSATION_AXES), anchors=["natural", "immersion"])
            for r in panel["rows"]:
                if r is not None:
                    r["codes"] = ["+"*9, "?"*9]
            study.update(panel_pin=sha(panel))
        def read(ids):
            return review_context(self.prior, self.now, contexts=self.contexts,
                                  contexts_pin=sha(self.contexts), groups=None, groups_pin=None, requested=ids)
        data = read([0])
        self.assertEqual(data["history"], sha(self.run_check()))
        self.assertEqual(data["omitted"], {})
        self.assertEqual(data["unavailable"], [1])
        self.assertEqual(data["references"][0]["alternatives"][0]["result"]["slot"], 0)
        self.assertTrue(data["observations"][2]["held"])
        self.assertTrue(data["observations"][3]["missing"])
        self.assertEqual(data["observations"][4]["codes"], ["+"*9, "?"*9])
        for bad in ([], [False], [1, 1], [-1], [4]):
            with self.assertRaises(ValueError):
                read(bad)
        self.now["panel"]["rows"][0]["codes"][0] = "-"*9
        with self.assertRaises(ValueError):
            read([0])

    def test_include_remote_loss_via_opposite_history_and_no_unrelated_arm(self):
        from portfolio_investigation import _linked
        rows = [dict(slots=p) for p in ([1, 2], [3, 4], [2, 5], [6, 7], [8, 7], [9, 10])]
        groups = [dict(directions=p) for p in ([2, 1], [1, 3])]
        self.assertEqual(_linked(rows, groups, [0]), set(range(5)))
        self.assertEqual(_linked(rows, groups, [4]), set(range(5)))
        self.assertEqual(_linked(rows, groups, [5]), {5})
        self.assertEqual(_linked(rows, groups, [0, 5]), set(range(6)))

    def test_never_repair_a_broken_join_by_matching_the_text(self):
        for key in ("policy", "task", "reply"):
            original = self.contexts["current"][1][key]
            self.contexts["current"][1][key] = sha("changed")
            with self.assertRaises(ValueError):
                self.run_check()
            self.contexts["current"][1][key] = original
        for key in ("prior", "current"):
            with self.assertRaises(ValueError):
                self.check(self.prior, self.now, contexts=self.contexts, contexts_pin=sha(key))
        self.contexts["prior"].pop()
        with self.assertRaises(ValueError):
            self.run_check()
