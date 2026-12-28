"""Index study coverage and post-read outcomes separately. Preserve the original unit of review."""
if __package__:
    from .portfolio_outcome import adverse_rows, sha
else:
    from portfolio_outcome import adverse_rows, sha


def review_coverage(blank, *, roster_pin, blank_pin, references):
    """Partition registered directions before reading, without scoring either arm.

    The owner supplies the historical slots from the verified schedule. Each
    list contains positions in the ordered comparison registry, not answers.
    Both present and free of inherited holds means readable only.
    """
    audit = adverse_rows(blank, roster_pin=roster_pin, reading_pin=blank_pin)
    if any((r["goal"], r["harm"], r["critical"]) != ("unread", "unread", None)
           for r in blank["rows"]):
        raise ValueError("expected the sealed pre-reading packet")
    missing, held = (set(audit["slots"][key]) for key in ("missing", "disputed"))
    if (type(references) is not list
            or any(type(i) is not int or not 0 <= i < len(blank["rows"]) for i in references)
            or len(set(references)) != len(references) or missing.intersection(references)):
        raise ValueError("invalid or absent historical reference")
    history = set(references)
    groups = {k: dict(readable=[], missing=[], held=[], missing_and_held=[])
              for k in ("both_new", "one_new", "history_only")}
    for index, (a, b) in enumerate(blank["pairs"]):
        group = ("both_new", "one_new", "history_only")[(a in history) + (b in history)]
        absent = a in missing or b in missing
        disputed = a in held or b in held
        reason = ("missing_and_held" if disputed else "missing") if absent else (
            "held" if disputed else "readable")
        groups[group][reason].append(index)
    return dict(roster=roster_pin, blank=blank_pin, references=sorted(history), groups=groups)


def case_coverage(blank, cases, *, cases_pin, **pins):
    """Check complete cases as well as individual pairs before any reading.

    Include compulsory guards, accepted prefixes and later replies even when
    they aren't endpoints. A complete case is readable, never an automatic
    win. A repeated endpoint isn't independent evidence.
    """
    coverage = review_coverage(blank, **pins)
    if type(cases) is not list or not cases or sha(cases) != cases_pin:
        raise ValueError("missing or changed cases")
    used, directions, results = set(), set(), []
    pairs, slots = blank["pairs"], blank["rows"]
    for case in cases:
        if type(case) is not dict or case.keys() != {"pairs", "companions"}:
            raise ValueError("wrong case fields")
        indices, others = case["pairs"], case["companions"]
        for values, bound in ((indices, len(pairs)), (others, len(slots))):
            if (type(values) is not list or any(type(i) is not int or not 0 <= i < bound for i in values)
                    or len(values) != len(set(values))):
                raise ValueError("invalid case positions")
        endpoints = {i for j in indices for i in pairs[j]}
        if not indices or directions.intersection(indices) or endpoints.intersection(others):
            raise ValueError("duplicate or absent comparison")
        members = endpoints.union(others)
        if used.intersection(members):
            raise ValueError("shared history must stay in one case")
        used.update(members)
        directions.update(indices)
        missing = sorted(i for i in members if slots[i]["reply"] is None)
        held = sorted(i for i in members if slots[i]["disputed"])
        blocked = set(missing+held)
        readable = [j for j in indices if blocked.isdisjoint(pairs[j])]
        results.append(dict(readable_pairs=readable, missing=missing, inherited=held,
                            outside_pairs=sorted(blocked.intersection(others)), complete=not blocked))
    if len(used) != len(slots) or len(directions) != len(pairs):
        raise ValueError("unaccounted comparison or slot")
    return dict(coverage=sha(coverage), cases=cases_pin, results=results,
                incomplete_with_all_pairs=[i for i, (case, row) in enumerate(zip(cases, results))
                                           if not row["complete"] and row["readable_pairs"] == case["pairs"]])


def case_review(first, second, *, blank, cases, cases_pin, references, roster_pin, blank_pin,
                first_pin, second_pin):
    """Locate absolute concerns in the complete registered story after both readings.

    Endpoints can occur in multiple directions, belong only to suspended
    comparisons, or be the source of every comparison. A later turn or
    compulsory guard may have no comparison at all. Preserve the slot once,
    with both grades, even on a hold. Do not infer a causal path or a winner.
    """
    coverage = case_coverage(blank, cases, cases_pin=cases_pin, references=references,
                             roster_pin=roster_pin, blank_pin=blank_pin)
    joined = compare_readings(first, second, roster_pin=roster_pin, blank=blank,
                              blank_pin=blank_pin, first_pin=first_pin, second_pin=second_pin)
    held = set(joined["withheld_slots"])
    concerns = {}
    for kind, readers in joined["concerns"].items():
        for which, slots in readers.items():
            for slot in slots:
                concerns.setdefault(slot, {})[kind] = which
    results = []
    for case in cases:
        incident = {slot: [] for slot in case["companions"]}
        usable = []
        for j in case["pairs"]:
            pair = blank["pairs"][j]
            for slot in pair:
                incident.setdefault(slot, []).append(j)
            if held.isdisjoint(pair):
                usable.append(j)
        available = set(usable)
        flags = []
        for i in sorted(incident.keys() & concerns.keys()):
            links = incident[i]
            goals = [panel["rows"][i]["goal"] for panel in (first, second)]
            flags.append(dict(slot=i, goals=goals, held=i in held, absolute=concerns[i],
                              incident=links, unheld=[j for j in links if j in available]))
        results.append(dict(held=sorted(held.intersection(incident)), unheld_pairs=usable, flags=flags))
    return dict(cases=cases_pin, coverage=sha(coverage), joint=sha(joined), results=results)


def accepted_branches(ancestry, *, ancestry_pin, **study):
    """Join the already verified case review to accepted histories.

    Each slot has an owner-verified ordered list of all earlier generated
    slots on its path. Keep independent endpoints in the absolute review.
    This inventory cannot establish equivalent prompts, causes or repairs.
    """
    if __package__:
        from .portfolio_paths import inspect_paths
    else:
        from portfolio_paths import inspect_paths

    review = case_review(**study)
    blank, cases = study["blank"], study["cases"]
    rows, pairs = blank["rows"], blank["pairs"]
    if (type(ancestry) is not list or len(ancestry) != len(rows)
            or sha([study["roster_pin"], review["cases"], ancestry]) != ancestry_pin):
        raise ValueError("changed ancestry inventory")
    owner, held, flags = {}, set(), {}
    for index, (case, result) in enumerate(zip(cases, review["results"], strict=True)):
        held.update(result["held"])
        flags.update((flag["slot"], flag) for flag in result["flags"])
        for slot in [*case["companions"], *(n for j in case["pairs"] for n in pairs[j])]:
            owner[slot] = index
    parents, linked = set(), set()
    for i, path in enumerate(ancestry):
        if (type(path) is not list or any(type(n) is not int or owner.get(n) != owner[i] for n in path)
                or i in path or len(set(path)) != len(path)
                or path and ancestry[path[-1]] != path[:-1]):
            raise ValueError("inconsistent or foreign accepted history")
        if path:
            parents.add(path[-1])
            linked.update((i, path[-1]))

    # A leaf determines a complete branch. Never count a prefix again as
    # a short, successful conversation or distribute a warning to siblings.
    plan = [dict(history="accepted", slots=[*ancestry[i], i], returns=[]) for i in sorted(linked-parents)]
    coded = []
    for i in sorted(linked):
        path = ancestry[i]
        reply = rows[i]["reply"]
        if reply is None:
            status = "blocked" if path and rows[path[-1]]["reply"] is None else "missing"
        else:
            status = "disputed" if i in held else "read"
        issues = sorted(flags[i]["absolute"]) if i in flags else []
        coded.append(dict(slot=i, output=reply, previous=path[-1] if path else None,
                          status=status, issues=issues, concerns=[]))
    # Both derived inputs come from the two sealed readings and the bound
    # inventory. The full case result retains each warning's reader and goal.
    linked_review = (inspect_paths(plan, coded, plan_pin=sha(plan), reading_pin=sha(coded))
                     if plan else None)
    branches = []
    if linked_review:
        for path, result in zip(plan, linked_review["paths"], strict=True):
            slots = path["slots"]
            branches.append(dict(case=owner[slots[0]], slots=slots, held=result["holds"],
                                 flagged=result["adverse"], earlier_unknown=result["earlier_unknown"]))
    return dict(review=review, ancestry=ancestry_pin, linked=sha(linked_review), branches=branches,
                outside_paths=sorted(flags.keys()-linked),
                different_ancestors=[j for j, (a, b) in enumerate(pairs) if ancestry[a] != ancestry[b]])


def review_destinations(packet, *, roster_pin, reading_pin):
    """Index the evidence to inspect, retaining every incoming contrast.

    Several comparisons can end at the same reply. Keep the original accounting
    intact and never turn the number of incoming edges into a vote. The caller
    owns the evidence, the reading and the meaning of each pair's direction.
    """
    report = adverse_rows(packet, roster_pin=roster_pin, reading_pin=reading_pin)
    rows, contrasts = packet["rows"], report["contrasts"]

    def grouped(pairs):
        result = {}
        for before, after in pairs:
            result.setdefault(after, []).append(before)
        return [dict(slot=i, from_slots=result[i]) for i in sorted(result)]

    hidden = [(a, b) for a, b in contrasts["new_critical"]
              if rows[a]["goal"] == rows[b]["goal"] == "miss"
              and rows[a]["harm"] == rows[b]["harm"] == "clear"]
    return dict(adverse=sha(report), new_critical_on_two_clear_misses=grouped(hidden),
                gain_with_harm=grouped(contrasts["gain_with_harm"]))


def compare_readings(first, second, *, roster_pin, first_pin, second_pin, blank=None, blank_pin=None):
    """Preserve both flags and withhold incident directions, even if totals match.

    Both packets must use the original pair order after masked review. Chronology,
    the independence of the two readers and axis-specific judgments stay upstream.
    For reused evidence supply the separately sealed blank. Its prior disputes
    survive both readers, even if neither carries those flags into their marks.
    """
    reports = [adverse_rows(data, roster_pin=roster_pin, reading_pin=pin)
               for data, pin in ((first, first_pin), (second, second_pin))]
    differences = {key: [i for i, (a, b) in enumerate(zip(first["rows"], second["rows"], strict=True))
                         if a[key] != b[key]] for key in ("goal", "critical", "harm")}
    concerns = {}
    for key in ("critical", "material"):
        a, b = (set(report["slots"][key]) for report in reports)
        concerns[key] = dict(first_only=sorted(a-b), both=sorted(a & b), second_only=sorted(b-a))
    holds = {key: sorted(set().union(*(report["slots"][key] for report in reports)))
             for key in ("missing", "unread", "uncertain", "disputed")}
    if blank is not None or blank_pin is not None:
        inherited = adverse_rows(blank, roster_pin=roster_pin, reading_pin=blank_pin)
        if any((r["goal"], r["harm"], r["critical"]) != ("unread", "unread", None)
               for r in blank["rows"]):
            raise ValueError("expected the sealed pre-reading packet")
        holds["inherited"] = inherited["slots"]["disputed"]
    held = set().union(*differences.values(), *holds.values())
    contrasts = {k: [pair for pair in pairs if held.isdisjoint(pair)]
                 for k, pairs in reports[0]["contrasts"].items() if k != "unsettled"}
    contrasts["unsettled"] = [pair.copy() for pair in first["pairs"] if held.intersection(pair)]
    return dict(roster=roster_pin, readings=[first_pin, second_pin], reports=[sha(r) for r in reports],
                differences=differences, concerns=concerns, holds=holds, withheld_slots=sorted(held),
                contrasts=contrasts, **({"blank": blank_pin} if blank is not None else {}))
