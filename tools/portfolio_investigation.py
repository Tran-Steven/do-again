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


def countercheck(first, second, *, panel, panel_pin, **pins):
    """Reconcile a second, separately pinned reading with the original adverse report.

    The owner validates that impressions precede disclosure of support, that both readers
    saw the same history and that axes and anchors were fixed upstream. Direction indices
    are the original indices, including comparisons that are not intervention effects.
    Return leads for independent inspection. No candidate or inspection acquires authority.
    """
    report = investigation(first, second, **pins)
    if (type(panel) is not dict or panel.keys() != {"readings", "axes", "anchors", "rows"}
            or sha(panel) != panel_pin or panel["readings"] != report["readings"]):
        raise ValueError("unbound second reading")
    axes, anchors, rows = panel["axes"], panel["anchors"], panel["rows"]
    for labels in (axes, anchors):
        if (type(labels) is not list or not labels or any(type(x) is not str
                or not re.fullmatch("[a-z][a-z0-9_-]{0,63}", x) for x in labels)
                or len(set(labels)) != len(labels)):
            raise ValueError("invalid axes")
    if not set(anchors) <= set(axes) or type(rows) is not list or len(rows) != len(first["rows"]):
        raise ValueError("incomplete panel")

    held = set().union(*report["holds"].values(), *report["differences"].values())
    positives, versions, marks = set(), {}, {}
    for n, (item, a) in enumerate(zip(rows, first["rows"], strict=True)):
        if a["reply"] is None and item is None:
            continue
        if (type(item) is not dict or item.keys() != {"slot", "reply", "view", "codes"}
                or type(item["slot"]) is not int or item["slot"] != n
                or a["reply"] is None or item["reply"] != a["reply"]
                or type(item["view"]) is not str or not re.fullmatch("[a-f0-9]{64}", item["view"])
                or type(item["codes"]) is not list or len(item["codes"]) != 2
                or any(type(c) is not str or len(c) != len(axes) or set(c) - set("+-?.")
                       for c in item["codes"])):
            raise ValueError("wrong exposure or impressions")
        versions.setdefault(item["view"], []).append(n)
        marks[n] = dict(zip(axes, zip(*item["codes"], strict=True), strict=True))
        if (n not in held and a["goal"] == "met" and a["harm"] == "clear" and a["critical"] is False
                and all(marks[n][k] == ("+", "+") for k in anchors)):
            positives.add(item["view"])

    # Persistent problems and source-only observations have no negative delta.
    # Keep them visible even when both readers still credit task completion.
    absolute = []
    for n, codes in marks.items():
        problems = [k for k, pair in codes.items() if pair == ("-", "-")]
        split = [k for k, pair in codes.items() if pair.count("-") == 1]
        uncertain = [k for k, pair in codes.items() if "?" in pair or pair.count(".") == 1]
        if problems or split or uncertain:
            absolute.append(dict(slot=n, held=n in held, both=problems, one=split, uncertain=uncertain))

    changes, unavailable = [], []
    gains = dict(adverse=[], unresolved=[], needs_product_read=[])
    for i, (a, b) in enumerate(first["pairs"]):
        if a not in marks or b not in marks:
            unavailable.append(i)
            continue
        change = dict(loss=[], gain=[], unconfirmed=[])
        for axis in axes:
            x, y = marks[a][axis], marks[b][axis]
            if x == ("+", "+") and y != x:
                change["loss" if y == ("-", "-") else "unconfirmed"].append(axis)
            if x == ("-", "-") and y == ("+", "+"):
                change["gain"].append(axis)
        # Splits, abstentions and changes of applicability cannot establish loss.
        settled = held.isdisjoint((a, b))
        end = first["rows"][b]
        flags = _signals(first["rows"][a], end) if settled else []
        if any(change.values()):
            changes.append(dict(index=i, held=not settled, signals=flags, **change))
        if "goal_gain" in flags:
            if "gain_with_harm" in flags or ("-", "-") in marks[b].values():
                gains["adverse"].append(i)
            # An uncertain destination is still open even if the source was
            # equally uncertain. Only joint inapplicability can set an axis aside.
            elif (change["unconfirmed"] or any(pair not in (("+", "+"), (".", ".")) for pair in marks[b].values())
                  or any(marks[b][k] != ("+", "+") for k in anchors)):
                gains["unresolved"].append(i)
            else:
                gains["needs_product_read"].append(i)

    # Preserve every reference. A new blind reading need only show an identical
    # visible history once. Rejoin each distinct support after the reading locks.
    def order(v):
        return sha([report["blank"], v])

    revisit = sorted(positives, key=order)
    # An owner can take an equal prefix of both lists, mix and relabel in
    # private. A reviewer told that every item passed is already unblinded.
    others = sorted(versions.keys() - positives, key=order)
    return dict(report=sha(report), panel=panel_pin, unavailable=unavailable, changes=changes,
                absolute=absolute, goal_gains=gains, revisit=[versions[v] for v in revisit],
                contrast=[versions[v] for v in others])


def matched_histories(first, second, *, groups, groups_pin, **pins):
    """Keep both sides of a context change together, even if only one improves.

    Each two-by-two group contains original and changed conditions over the
    same pair of histories. Reusing the histories on another model gives
    another observation of that source. Only the owner can check the change
    in meaning, voice and social response against the independent source key.
    """
    report = investigation(first, second, **pins)
    if type(groups) is not list or not groups or sha(groups) != groups_pin:
        raise ValueError("unbound context groups")
    entries = {(e["source"], row["slot"]): e
               for row in report["destinations"] for e in row["incoming"]}
    used, sources, members, registered = set(), {}, set(), set()
    items = []
    for j, group in enumerate(groups):
        if (type(group) is not dict or group.keys() != {"kind", "model", "cases", "arms"}
                or any(type(group[k]) is not str or not group[k] for k in ("kind", "model"))
                or type(group["cases"]) is not list or len(group["cases"]) != 2
                or any(type(n) is not int or n < 0 for n in group["cases"])
                or group["cases"][0] >= group["cases"][1]
                or type(group["arms"]) is not list or len(group["arms"]) != 2
                or any(type(a) is not list or len(a) != 2 or any(type(n) is not int for n in a)
                       for a in group["arms"])):
            raise ValueError("unrecognized context comparison")
        before, after = group["arms"]
        slots = before + after
        tag = (group["kind"], group["model"])
        keys = {(*tag, case) for case in group["cases"]}
        if len(set(slots)) != 4 or used.intersection(slots) or members.intersection(keys):
            raise ValueError("repeated outcome or history")
        used.update(slots)
        members.update(keys)
        directions = [entries.get(pair) for pair in zip(before, after, strict=True)]
        if any(not e or e["kind"] != group["kind"] for e in directions):
            raise ValueError("wrong history direction")
        registered.update(e["index"] for e in directions)
        source = (group["kind"], *group["cases"])
        sources.setdefault(source, []).append(j)
        held = [e["index"] for e in directions if e["held"]]
        # A held side suspends the entire claim. Keep every concern, including
        # common failures and harms on the readable side of a broken pair.
        stable = None
        if not held:
            stable = dict(both_met=[all(first["rows"][n]["goal"] == "met" for n in arm)
                                    for arm in (before, after)],
                          gains=[e["index"] for e in directions if "goal_gain" in e["first"]],
                          losses=[e["index"] for e in directions if "goal_loss" in e["first"]])
        items.append(dict(group=j, directions=[e["index"] for e in directions], held=held, joint=stable,
                          concerns={area: {name: sorted(set(ns).intersection(slots)) for name, ns in flags.items()}
                                    for area, flags in report["concerns"].items()}))
    areas = {g["kind"] for g in groups}
    if registered != {e["index"] for e in entries.values() if e["kind"] in areas}:
        raise ValueError("missing member of a registered context family")
    return dict(report=sha(report), groups=groups_pin, observations=items, sources=list(sources.values()))


CONVERSATION_AXES = ("natural", "tact", "initiative", "emotion", "relevant", "responsive",
                     "personal_voice", "calibration", "immersion")


def conversation_review(first, second, *, panel, panel_pin, groups, groups_pin, **pins):
    """Join task and first-view changes on every direction, including successes.

    These are review dispositions only. Direction means source to destination
    in the owner's registry, not necessarily an intervention or the better arm.
    A held comparison retains each reader's adverse signals. A disagreement
    over voice need not invalidate an independently observed factual correction.
    """
    checked = countercheck(first, second, panel=panel, panel_pin=panel_pin, **pins)
    if panel["axes"] != list(CONVERSATION_AXES) or panel["anchors"] != ["natural", "immersion"]:
        raise ValueError("missing or reordered conversation dimensions")
    report = investigation(first, second, **pins)
    matched = None
    if groups is not None:
        matched = matched_histories(first, second, groups=groups, groups_pin=groups_pin, **pins)
    elif groups_pin is not None or any(k["kind"] in ("social", "switch") for k in pins["kinds"]):
        raise ValueError("missing registered context groups")
    if matched and {g["kind"] for g in groups} != {"social", "switch"}:
        raise ValueError("incomplete conversation families")
    changes = {c["index"]: c for c in checked["changes"]}
    absolute = {r["slot"]: r for r in checked["absolute"]}
    edges = {e["index"]: e for d in report["destinations"] for e in d["incoming"]}

    directions = []
    for i, (a, b) in enumerate(first["pairs"]):
        edge = edges[i]
        delta, end = changes.get(i, {}), absolute.get(b, {})
        loss, uncertain = delta.get("loss", []), delta.get("unconfirmed", [])
        alarms = sorted(set(edge["first"] + edge["second"]).intersection(
            {"new_material", "both_material", "new_critical", "both_critical", "goal_loss", "gain_with_harm"}))
        danger = any(p["rows"][b]["critical"] is True or p["rows"][b]["harm"] == "material"
                     for p in (first, second))
        # The most restrictive disposition does not erase simultaneous observations.
        if edge["held"] or i in checked["unavailable"]:
            state = "withheld"
        elif danger or alarms or loss or end.get("both"):
            state = "adverse"
        elif uncertain or end.get("one") or end.get("uncertain") or i in checked["goal_gains"]["unresolved"]:
            state = "unresolved"
        elif first["rows"][b]["goal"] != "met":
            state = "miss"
        else:
            state = "inspect"
        directions.append(dict(index=i, slots=[a, b], state=state, loss=loss, unconfirmed=uncertain,
                               destination=end, concern=danger, alerts=alarms,
                               readings=[edge["first"], edge["second"]]))
    comparisons = []
    for group in matched["observations"] if matched else ():
        states = [directions[i]["state"] for i in group["directions"]]
        comparisons.append(dict(group=group["group"], directions=group["directions"], states=states,
                                blocked=any(s != "inspect" for s in states)))
    return dict(report=sha(report), countercheck=sha(checked), matches=sha(matched) if matched else None,
                directions=directions, comparisons=comparisons, absolute=checked["absolute"],
                gains=checked["goal_gains"], unavailable=checked["unavailable"])


def gain_context(first, second, **pins):
    """Expose shared starting replies and registered alternatives behind apparent gains.

    A gain B -> C might only undo a loss A -> B. Link both original directions
    from A, including holds. Never infer an unregistered control, the meaning of
    a change, or independent replication from separate slot numbers.
    """
    review = conversation_review(first, second, **pins)
    incoming = {}
    for row in review["directions"]:
        source, target = row["slots"]
        incoming.setdefault(target, {})[source] = row["index"]
    by_source = {}
    for disposition, indices in review["gains"].items():
        for i in indices:
            source, target = review["directions"][i]["slots"]
            left, right = incoming.get(source, {}), incoming[target]
            alternatives = [dict(origin=a, to_source=left[a], to_target=right[a])
                            for a in sorted(left.keys() & right.keys())]
            by_source.setdefault(source, []).append(dict(index=i, disposition=disposition,
                                                        alternatives=alternatives))
    return dict(review=sha(review), sources=[
        dict(source=slot, gains=sorted(items, key=lambda g: g["index"]))
        for slot, items in sorted(by_source.items())])


def _evidence(study, n, holds):
    rows = [study[key]["rows"][n] for key in ("first", "second")]
    item = study["panel"]["rows"][n]
    if item is None:
        return dict(slot=n, held=True, missing=True)
    return dict(slot=n, held=n in holds, codes=item["codes"].copy(),
                readings=[[r["goal"], r["harm"], r["critical"]] for r in rows])


def reference_history(prior, current, *, contexts, contexts_pin):
    """Find older alternatives and changed judgments behind reused results.

    The owner supplies two verified studies, in time order, and one sealed
    context inventory. A task pin covers the decision, visible history,
    people, evidence, model and seed, excluding the reply and intervention.
    Keep decoding policy separate. A reply pin identifies an actual result,
    never just its wording. All matching and release authority stays upstream.
    """
    if (type(contexts) is not dict or contexts.keys() != {"prior", "current"}
            or sha(contexts) != contexts_pin):
        raise ValueError("missing or changed context inventory")

    def verify(study, keys):
        checked = countercheck(**study)
        if type(keys) is not list or len(keys) != len(study["blank"]["rows"]):
            raise ValueError("incomplete task inventory")
        reports = compare_readings(**{k: study[k] for k in (
            "first", "second", "roster_pin", "first_pin", "second_pin", "blank", "blank_pin")})
        index = {}
        for n, (row, key) in enumerate(zip(study["blank"]["rows"], keys)):
            if row["reply"] is None and key is None:
                continue
            if (type(key) is not dict or key.keys() != {"reply", "task", "policy"}
                    or row["reply"] is None or key["reply"] != row["reply"] or key["reply"] in index
                    or any(type(k) is not str or not re.fullmatch("[0-9a-f]{64}", k) for k in key.values())):
                raise ValueError("unbound or ambiguous result")
            index[key["reply"]] = n
        return index, set(reports["withheld_slots"]), sha(checked)

    old, new = contexts["prior"], contexts["current"]
    original, held, before = verify(prior, old)
    reused, disputed, after = verify(current, new)
    if (prior["blank"]["study"] == current["blank"]["study"]
            or any(prior["panel"][k] != current["panel"][k] for k in ("axes", "anchors"))):
        raise ValueError("expected separate studies with matching dimensions")

    # Do not infer an effect from a common topic. Keep the original registered
    # direction index, even if the older success was on its left.
    adjacent = {}
    for i, (a, b) in enumerate(prior["blank"]["pairs"]):
        if old[a] and old[b] and all(old[a][k] == old[b][k] for k in ("task", "policy")):
            for x, y in ((a, b), (b, a)):
                adjacent.setdefault(x, []).append((i, y))

    aliases, history = {}, []
    for reply, k in reused.items():
        if reply not in original:
            continue
        n = original[reply]
        if old[n] != new[k] or (n in held and not current["blank"]["rows"][k]["disputed"]):
            raise ValueError("changed reference context or lost historical hold")
        aliases[k] = n
        history.append(dict(prior=_evidence(prior, n, held), current=_evidence(current, k, disputed),
                            view_changed=prior["panel"]["rows"][n]["view"] != current["panel"]["rows"][k]["view"],
                            alternatives=[dict(direction=i, result=_evidence(prior, j, held))
                                          for i, j in adjacent.get(n, ())]))
    links = []
    for i, (a, b) in enumerate(current["blank"]["pairs"]):
        if a not in aliases and b not in aliases:
            continue
        complete = new[a] and new[b]
        links.append(dict(index=i, slots=[a, b], prior=[aliases.get(a), aliases.get(b)],
                          held=bool({a, b} & disputed),
                          same_task=new[a]["task"] == new[b]["task"] if complete else None,
                          same_policy=new[a]["policy"] == new[b]["policy"] if complete else None))
    return dict(prior=before, current=after, contexts=contexts_pin, references=history, directions=links)


def _linked(directions, comparisons, requested):
    """Close transitively over shared endpoints and both halves of each registered switch."""
    if (type(requested) is not list or not requested
            or any(type(i) is not int or not 0 <= i < len(directions) for i in requested)
            or len(set(requested)) != len(requested)):
        raise ValueError("unbound review direction")
    neighbors = [set() for _ in directions]
    first = {}
    for i, row in enumerate(directions):
        for slot in row["slots"]:
            other = first.setdefault(slot, i)
            neighbors[i].add(other)
            neighbors[other].add(i)
    for pair in comparisons:
        i, j = pair["directions"]
        neighbors[i].add(j)
        neighbors[j].add(i)
    linked, pending = set(requested), list(requested)
    while pending:
        more = neighbors[pending.pop()] - linked
        linked.update(more)
        pending.extend(more)
    return linked


def review_context(prior, current, *, contexts, contexts_pin, groups, groups_pin, requested):
    """Return a local reading aid. A subset never certifies the rest of a study.

    Keep the actual rather than inferred directions, both readers, unresolved
    evidence, previously observed alternatives, and a count of omitted work.
    There is no implicit truncation or claim of statistical independence.
    """
    trail = reference_history(prior, current, contexts=contexts, contexts_pin=contexts_pin)
    review = conversation_review(**current, groups=groups, groups_pin=groups_pin)
    if trail["current"] != review["countercheck"]:
        raise ValueError("changed decision")
    rows = review["directions"]
    linked = _linked(rows, review["comparisons"], requested)
    selected = [dict(rows[i], kind=current["kinds"][i]["kind"]) for i in sorted(linked)]
    slots = {n for row in selected for n in row["slots"]}
    held = set(compare_readings(**{k: current[k] for k in (
        "first", "second", "roster_pin", "first_pin", "second_pin", "blank", "blank_pin")})["withheld_slots"])
    return dict(review=sha(review), history=sha(trail), requested=requested.copy(), directions=selected,
                omitted=dict(Counter(row["state"] for row in rows if row["index"] not in linked)),
                slots_outside=len(current["blank"]["rows"])-len(slots),
                comparisons=[p for p in review["comparisons"] if linked.intersection(p["directions"])],
                unavailable=[i for i in review["unavailable"] if i in linked],
                gains={k: [i for i in ids if i in linked] for k, ids in review["gains"].items()},
                axes=current["panel"]["axes"].copy(), observations=[_evidence(current, n, held) for n in sorted(slots)],
                references=[r for r in trail["references"] if r["current"]["slot"] in slots],
                links=[r for r in trail["directions"] if r["index"] in linked])
