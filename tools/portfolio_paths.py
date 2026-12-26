"""Find adverse evidence across turns, after review. No text judge, promotion or execution."""
from collections import Counter, defaultdict
import re

if __package__:
    from .portfolio_readout import sha
else:
    from portfolio_readout import sha


def _marks(rows):
    table = {}
    for r in rows:
        if (type(r) is not dict or r.keys() != {"slot", "previous", "output", "status", "issues", "concerns"}
                or type(r["slot"]) is not int or r["slot"] < 0 or r["slot"] in table
                or (r["previous"] is not None and (type(r["previous"]) is not int or r["previous"] < 0))
                or r["status"] not in ("read", "uncertain", "disputed", "unread", "missing",
                                       "skipped", "blocked", "censored", "failed", "invalid")):
            raise ValueError("invalid or duplicate observation")
        for codes in (r["issues"], r["concerns"]):
            if (type(codes) is not list
                    or any(type(c) is not str or not re.fullmatch("[a-z][a-z0-9_]{0,63}", c) for c in codes)
                    or len(codes) != len(set(codes))):
                raise ValueError("invalid review codes")
        if r["output"] is not None and (type(r["output"]) is not str
                                         or not re.fullmatch("[a-f0-9]{64}", r["output"])):
            raise ValueError("invalid output reference")
        if r["status"] in ("read", "uncertain", "disputed", "unread") and r["output"] is None:
            raise ValueError("absent output")
        if r["status"] in ("missing", "skipped", "blocked") and r["output"] is not None:
            raise ValueError("unexpected output")
        if r["status"] not in ("read", "uncertain", "disputed") and (r["issues"] or r["concerns"]):
            raise ValueError("graded an unavailable observation")
        table[r["slot"]] = r
    return table


def _return(before, after, holds):
    """A clean unrelated turn can never count as a repair."""
    shared = sorted(set(before["issues"]).intersection(after["issues"]))
    if holds:
        change = "unresolved"
    elif before["issues"] and after["issues"]:
        change = "both_adverse"
    elif after["issues"]:
        change = "new_adverse"
    elif after["concerns"]:
        change = "later_concern"
    elif before["issues"]:
        change = "clear_on_return"
    else:
        change = "neither_adverse"
    return dict(slots=[before["slot"], after["slot"]], change=change, holds=holds, shared=shared,
                added=sorted(set(after["issues"]).difference(before["issues"])),
                removed=sorted(set(before["issues"]).difference(after["issues"])))


def _recurrences(slots, table, focus):
    """Include two examples of repeated concerns, even without any severe issue.

    Use the same initial focus for every path. Order of branch submission
    must not choose the witnesses. All uncertain rows are already in focus.
    """
    by_code = defaultdict(list)
    for n in slots:
        for code in table[n]["concerns"]:
            by_code[code].append(n)
    repeated = {}
    extra = set()
    for code, visits in sorted(by_code.items()):
        if len(visits) < 2:
            continue
        read = [n for n in visits if table[n]["status"] == "read"]
        repeated[code] = dict(slots=visits, settled=read)
        shown = [n for n in read if n in focus]
        if not shown and read:
            extra.update((read[0], read[-1]))
        elif len(shown) == 1 and len(read) > 1:
            extra.add(read[-1] if shown[0] == read[0] else read[0])
    return repeated, extra


def inspect_paths(plan, rows, *, plan_pin, reading_pin):
    """Bind owner-verified paths and comparable returns to the full coded reading.

    One opaque slot per observation, including losses. A shared prefix may
    appear on several branches. The owner checks actual accepted messages,
    opportunity equivalence, order of seals and semantics against originals.
    Slot numbers need not be contiguous or chronological. Scripted histories
    have no accepted parent. Never infer a causal effect from recurrence.
    """
    if (type(plan) is not list or not plan or sha(plan) != plan_pin
            or type(rows) is not list or sha(rows) != reading_pin):
        raise ValueError("missing or changed evidence")
    table = _marks(rows)
    paths, seen, used, focus = [], set(), set(), set()
    for path in plan:
        if (type(path) is not dict or path.keys() != {"history", "slots", "returns"}
                or path["history"] not in ("accepted", "scripted")
                or type(path["slots"]) is not list or not path["slots"]
                or type(path["returns"]) is not list):
            raise ValueError("invalid path")
        slots = path["slots"]
        if (any(type(n) is not int or n not in table for n in slots) or len(slots) != len(set(slots))
                or tuple(slots) in seen):
            raise ValueError("foreign or repeated path")
        seen.add(tuple(slots))
        used.update(slots)
        previous = None
        adverse, holds, concerns = [], [], []
        for n in slots:
            row = table[n]
            if row["previous"] != previous:
                raise ValueError("different history")
            if path["history"] == "accepted":
                if (previous is not None and table[previous]["status"] not in
                        ("read", "disputed", "uncertain", "unread") and row["status"] != "blocked"):
                    raise ValueError("continuation without an accepted parent")
                previous = n
            if row["issues"]:
                adverse.append(n)
            if row["concerns"]:
                concerns.append(n)
            if row["status"] != "read":
                holds.append(n)
        # Keep all softer concerns addressable in their own list. A prose
        # concern alone is not a severe judgment or proof of recovery.
        attention = set(adverse + holds)
        returns = []
        order = {v: i for i, v in enumerate(slots)}
        for pair in path["returns"]:
            if (type(pair) is not list or len(pair) != 2 or any(type(n) is not int or n not in order for n in pair)
                    or order[pair[0]] >= order[pair[1]] or any(pair == p["slots"] for p in returns)):
                raise ValueError("unregistered or reversed return")
            a, b = pair
            uncertain = [n for n in holds if n in pair or
                         (path["history"] == "accepted" and order[n] <= order[b])]
            returns.append(_return(table[a], table[b], uncertain))
            attention.update(pair)
        # Index an adjacent input for the first failure, and a balanced end
        # point. Each row remains available, including unmarked prior turns.
        if adverse and order[adverse[0]]:
            attention.add(slots[order[adverse[0]]-1])
        attention.add(slots[-1])
        focus.update(attention)
        paths.append(dict(history=path["history"], first_observed=adverse[0] if adverse else None,
                          earlier_unknown=[n for n in holds if not adverse or order[n] < order[adverse[0]]],
                          adverse=adverse, holds=holds, concerns=concerns, returns=returns,
                          closing_only_misses=bool(adverse) and slots[-1] not in adverse,
                          inspect=[n for n in slots if n in attention]))
    if used != table.keys():
        raise ValueError("unassigned observations")
    # Soft recurrences warrant looking at examples, never an automatic
    # verdict about character, deterioration, recovery or cause.
    extra = set()
    for source, summary in zip(plan, paths):
        summary["recurring_concerns"], additional = _recurrences(source["slots"], table, focus)
        extra.update(additional)
    # Preserve slot-level incidence separately from branch-level observations.
    return dict(plan=plan_pin, reading=reading_pin, paths=paths, inspect=sorted(focus),
                additional_for_concerns=sorted(extra),
                status=dict(Counter(r["status"] for r in rows)),
                adverse=sorted(n for n, r in table.items() if r["issues"]))
