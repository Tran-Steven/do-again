"""Check paired repairs across two independent changes. No prompt text, semantic judge or promotion."""
if __package__:
    from .portfolio_investigation import investigation, sha
else:
    from portfolio_investigation import investigation, sha


def reversal_review(first, second, *, kinds, **pins):
    """Check the registered two-by-two contrasts after independent reading.

    Each group has eight repair probes and eight retention controls. Changing
    either assignment or beneficiary switches the responsible party. The
    owner verifies this against both source keys before using the grouping.
    A goal is the reader's joint judgment. Repeated losses of social fit,
    actual role interpretation and independent confirmation need separate review.
    """
    report = investigation(first, second, kinds=kinds, **pins)
    edges = {e["index"]: e for row in report["destinations"] for e in row["incoming"]}
    selected = [i for i, k in enumerate(kinds) if k["kind"] in ("repair", "retention")]
    if not selected or len(selected) % 16:
        raise ValueError("incomplete matched group")
    slots = [n for i in selected for n in kinds[i]["slots"]]
    if len(set(slots)) != len(slots):
        raise ValueError("reused endpoint")
    changes = {k: set() for k in ("assignment", "beneficiary")}
    for item in kinds:
        if item["kind"] in changes:
            changes[item["kind"]].add(tuple(item["slots"]))
    results = []
    for start in range(0, len(selected), 16):
        group = selected[start:start+16]
        repair = [i for i in group if kinds[i]["kind"] == "repair"]
        if len(repair) != 8:
            raise ValueError("wrong number of repairs and controls")
        held = [i for i in group if edges[i]["held"]]
        bad = {flag: [i for i in group if i not in held and flag in edges[i]["first"]]
               for flag in ("goal_loss", "new_material", "new_critical", "gain_with_harm",
                            "both_critical", "both_material")}
        squares = []
        # Within a group the first four endpoints are the originals, in two reversals.
        # The next four change the beneficiary. Check all sides against the separately pinned registry.
        for j in (0, 2):
            a, b, x, y = square = [repair[n] for n in (j, j+1, j+4, j+5)]
            for axis, links in (("assignment", ((a, b), (x, y))), ("beneficiary", ((a, x), (b, y)))):
                for u, v in links:
                    for link in zip(kinds[u]["slots"], kinds[v]["slots"], strict=True):
                        if link not in changes[axis]:
                            raise ValueError("unregistered reversal")
                        changes[axis].remove(link)

            def sides(indices):
                return [[i for i in direction if i in indices] for direction in ((a, y), (b, x))]

            headroom = [i for i in square if i not in held and first["rows"][kinds[i]["slots"][0]]["goal"] == "miss"]
            gains = [i for i in headroom if "goal_gain" in edges[i]["first"]
                     and "gain_with_harm" not in edges[i]["first"]]
            squares.append(dict(directions=square, held=[i for i in square if i in held],
                                possible_by_party=sides(headroom), gains_by_party=sides(gains)))
        # A clean numeric pattern is only a reason to inspect signed judgments. It cannot clear a candidate.
        limited = [s for s in squares if not all(s["possible_by_party"])]
        unresolved = [dict(index=i, first=edges[i]["first"], second=edges[i]["second"]) for i in held]
        results.append(dict(directions=group, held=held, held_signals=unresolved, adverse=bad, dyads=squares,
                            insufficient_headroom=(True if any(not s["held"] for s in limited)
                                                   else None if limited else False),
                            gains_cover_both=all(all(s["gains_by_party"]) for s in squares)))
    if any(changes.values()):
        raise ValueError("unaccounted reversal")
    return dict(investigation=sha(report), groups=results)
