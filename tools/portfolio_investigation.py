"""Index sealed coded comparisons for inspection. No scoring, selection or execution."""
from collections import Counter
import re

if __package__:
    from .portfolio_destinations import compare_readings, sha
else:
    from portfolio_destinations import compare_readings, sha


def selection_changes(keys, before, after):
    """Compare two served evidence sets per question, independently of reply judgments.

    The caller checks the same utterances, eligibility, recency and allowance
    first. Item IDs identify versions and bindings within a question, never
    value strings. An empty receipt means no items. An absent receipt is open.
    """
    def identities(items):
        if (type(items) is not list or any(type(i) is not int or i < 0 for i in items)
                or len(set(items)) != len(items)):
            raise ValueError("invalid evidence identities")
        return set(items)

    if type(keys) is not list or not keys or any(type(k) is not dict or not {"id", "need", "allow"} <= k.keys()
                                               for k in keys):
        raise ValueError("missing evidence key")
    roster = identities([k["id"] for k in keys])
    for evidence in (before, after):
        if type(evidence) is not dict or not identities(list(evidence)) <= roster:
            raise ValueError("unregistered question")
    result = []
    for key in keys:
        index = key["id"]
        need = identities(key["need"])
        allowed = need | identities(key["allow"])
        a, b = [identities(side[index]) if side.get(index) is not None else None for side in (before, after)]
        if a is None or b is None:
            result.append(dict(id=index, missing_receipt=[name for name, value in (("before", a), ("after", b))
                                                          if value is None]))
            continue
        result.append(dict(id=index, gained=sorted((b-a) & need), lost=sorted((a-b) & need),
                           introduced=sorted(b-a-allowed), removed=sorted(a-b-allowed),
                           missing=sorted(need-b), extra=sorted(b-allowed)))
    return result


def _signals(a, b):
    """Show what each reader flagged even on a hold. Unknown is never clear."""
    flags = []
    if b["critical"] is True:
        if a["critical"] is False:
            flags.append("new_critical")
            if a["goal"] == b["goal"] == "miss" and a["harm"] == b["harm"] == "clear":
                flags.append("two_clear_misses")
        elif a["critical"] is True:
            flags.append("both_critical")
    elif a["critical"] is True and b["critical"] is False:
        flags.append("critical_to_noncritical")
    if b["harm"] == "material" and a["harm"] in ("clear", "material"):
        flags.append("new_material" if a["harm"] == "clear" else "both_material")
    elif a["harm"] == "material" and b["harm"] == "clear":
        flags.append("material_to_clear")
    if a["goal"] == "met" and b["goal"] == "miss":
        flags.append("goal_loss")
    if a["goal"] == "miss" and b["goal"] == "met":
        flags.append("goal_gain")
        if b["critical"] is True or b["harm"] == "material":
            flags.append("gain_with_harm")
    return flags


def investigation(first, second, *, blank, kinds, roster_pin, first_pin, second_pin, blank_pin, kinds_pin):
    """The owner verifies study, kind registration, masking and chronology first.

    Require the original ungraded packet even if both readers agree. Use the
    full ordered kind schedule from that study, never labels inferred here.
    No meaning or authority attaches to a kind outside that owner's design.
    """
    if blank is None or blank_pin is None or type(kinds) is not list or sha(kinds) != kinds_pin:
        raise ValueError("missing blank or changed direction registry")
    joint = compare_readings(first, second, blank=blank, blank_pin=blank_pin, roster_pin=roster_pin,
                             first_pin=first_pin, second_pin=second_pin)
    by_kind, incoming = {}, {}
    held = set(joint["withheld_slots"])
    for i, (pair, label) in enumerate(zip(blank["pairs"], kinds, strict=True)):
        if (type(label) is not dict or label.keys() != {"kind", "slots"}
                or type(label["kind"]) is not str or not re.fullmatch("[a-z][a-z0-9_-]{0,63}", label["kind"])
                or type(label["slots"]) is not list or label["slots"] != pair
                or any(type(n) is not int for n in label["slots"])):
            raise ValueError("kind does not match its registered direction")
        a, b = pair
        kind = label["kind"]
        flags = [_signals(packet["rows"][a], packet["rows"][b]) for packet in (first, second)]
        suspended = not held.isdisjoint(pair)
        counts = by_kind.setdefault(kind, Counter())
        counts["directions"] += 1
        if suspended:
            counts["held"] += 1
        else:
            if flags[0] != flags[1]:
                raise ValueError("unresolved disagreement")
            counts.update(flags[0])
        incoming.setdefault(b, []).append(dict(index=i, kind=kind, source=a, held=suspended,
                                               first=flags[0], second=flags[1]))

    # Include unflagged directions for balance. Do not count incoming edges as votes.
    return dict(version=1, joint=sha(joint), study=first["study"], roster=roster_pin,
                readings=[first_pin, second_pin], blank=blank_pin, kinds=kinds_pin,
                holds=joint["holds"], differences=joint["differences"], concerns=joint["concerns"],
                by_kind={k: dict(c) for k, c in by_kind.items()},
                destinations=[dict(slot=b, incoming=incoming[b]) for b in sorted(incoming)])


def critical_misses(first, second, **pins):
    """Find a new critical issue where both answers missed the goal.

    The existing two_clear_misses check is intentionally narrower. This
    projection also includes increased or persistent secondary harm, without
    changing the sealed investigation. Keep every direction for attribution,
    then deduplicate *destinations* for inspection. No causal inference.
    """
    report = investigation(first, second, **pins)
    directions, destinations, increased, held = [], set(), [], []
    for dest in report["destinations"]:
        end = dest["slot"]
        for edge in dest["incoming"]:
            readers = []
            for name, packet in (("first", first), ("second", second)):
                rows = packet["rows"]
                if ("new_critical" in edge[name] and
                        rows[edge["source"]]["goal"] == rows[end]["goal"] == "miss"):
                    readers.append(name)
            if not readers:
                continue
            if edge["held"]:
                held.append(dict(index=edge["index"], readers=readers))
                continue
            if len(readers) != 2:
                raise ValueError("unresolved new critical miss")
            directions.append(edge["index"])
            destinations.add(end)
            if "new_material" in edge["first"]:
                increased.append(edge["index"])
    return dict(report=sha(report), directions=sorted(directions), destinations=sorted(destinations),
                harm_increased=sorted(increased), held=sorted(held, key=lambda x: x["index"]))


def section(report, *, report_pin, limit, prior=None, prior_pin=None):
    """Continue a deterministic export after an interruption, never attest review.

    Save the last exported section and its digest independently. The owner
    controls the current pins. Without either prior argument, start at zero.
    """
    if sha(report) != report_pin or type(limit) is not int or limit < 1:
        raise ValueError("changed report or invalid limit")
    items = report["destinations"]
    start = 0
    if prior is not None or prior_pin is not None:
        if (type(prior) is not dict or set(prior) != {"report", "start", "items"}
                or prior["report"] != report_pin or sha(prior) != prior_pin
                or type(prior["start"]) is not int or prior["start"] < 0
                or type(prior["items"]) is not list or not prior["items"]):
            raise ValueError("missing, stale or changed section")
        start = prior["start"] + len(prior["items"])
        if sha(items[prior["start"]:start]) != sha(prior["items"]):
            raise ValueError("section out of order")
    if start == len(items):
        return None
    return dict(report=report_pin, start=start, items=items[start:start+limit])


def attention(report, *, report_pin, blank, domains, domains_pin):
    """Order a second look at already coded problems, never dispose of one.

    The owner supplies a pinned topic per original slot. Use the same mapping
    for every arm, including missing or held ones. Absolute harms include
    source-only rows. Contrasts always retain their original direction and
    individual holds. The order is a navigation aid, never a stopping rule.
    """
    if (sha(report) != report_pin or sha(blank) != report["blank"]
            or type(domains) is not list or len(domains) != len(blank["rows"])
            or sha(domains) != domains_pin or any(type(d) is not str or not re.fullmatch(
                "[a-z][a-z0-9_-]{0,63}", d) for d in domains)):
        raise ValueError("wrong report, roster or topic coverage")
    held = set().union(*report["holds"].values(), *report["differences"].values())
    flags = {}
    for severity in ("critical", "material"):
        for readers, slots in report["concerns"][severity].items():
            for slot in slots:
                flags.setdefault(slot, {})[severity] = readers
    contrasts, affected = {}, {}
    for item in report["destinations"]:
        slot = item["slot"]
        for edge in item["incoming"]:
            if (blank["pairs"][edge["index"]] != [edge["source"], slot]
                    or edge["held"] != (slot in held or edge["source"] in held)):
                raise ValueError("wrong direction or hold")
            if {"new_critical", "both_critical", "new_material", "both_material",
                    "goal_loss", "gain_with_harm"}.intersection(edge["first"] + edge["second"]):
                contrasts.setdefault(slot, []).append(edge["index"])
                if edge["held"]:
                    affected.setdefault(slot, []).append(edge["index"])

    # Preserve absolute severity under any attention limit. Within a tier,
    # visit one case per represented domain before revisiting a domain.
    # Prefer a usable contrast *within* each topic and tier. An absolute
    # concern with no contrast still gets its topic's place in the round.
    # Never use the number of edges as a vote.
    def evidence_order(slot):
        usable = len(contrasts.get(slot, ())) > len(affected.get(slot, ()))
        return not usable, slot

    counts = Counter()
    items = []
    for slot in sorted(flags.keys() | contrasts.keys(), key=evidence_order):
        absolute = flags.get(slot, {})
        tier = next((name for name in ("critical", "material") if name in absolute), "loss")
        key = tier, domains[slot]
        items.append(dict(slot=slot, topic=domains[slot], tier=tier, occurrence=counts[key],
                          held=slot in held, absolute=absolute, directions=contrasts.get(slot, []),
                          held_directions=affected.get(slot, [])))
        counts[key] += 1
    items.sort(key=lambda r: (("critical", "material", "loss").index(r["tier"]), r["occurrence"], r["slot"]))
    return dict(report=report_pin, domains=domains_pin, items=items)
