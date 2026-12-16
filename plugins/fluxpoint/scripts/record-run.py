#!/usr/bin/env python3
"""Record a graph run: provenance artifact + WORK.md Evidence row.

Evidence stops being something an agent remembers to write by hand and
becomes a build artifact of the run. Reads the workflow's returned summary
JSON on stdin (or --result FILE).

Usage:
  record-run.py --run-id wf_abc --graph WORK.md [--harness 0]
                [--red-team SHIP] [--proof-audit SOUND] [--executor workflow]
                [--veto REASON --veto-evidence FILE] < result.json

--red-team is a fallback for a summary that carries no red-team node. It is
ignored whenever the summary carries a red-team verdict, and the recorder
says so. A check that runs after the run cannot change the record through
that flag. Make the check a prove: node in the graph, or file its refusal
with --veto REASON --veto-evidence FILE. A veto lowers the recorded verdict
to BLOCK and never raises one, and it stays on the run id when the run is
recorded again.

A node that declares "resume": "never" runs once per run. A later attempt
under a run id whose earlier attempt started such a node, or a resume whose
named source run did, is refused as RESUME-PAST-NO-RESUME-NODE and nothing
is written: the earlier record stands.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import tempfile

# One Evidence discipline for both modes: loop slices write their own rows,
# graph runs get theirs appended here.
ROW_HDR = "| When (UTC) | Source | Outcome | Claim | Proof |"
LEGACY_HDR = "| When (UTC) | runId | Outcome | Nodes OK/dead | Findings | Harness | Red-team |"
# A frozen choice is a build artifact for the same reason Evidence is: the
# most expensive output of a campaign was the one thing with no slot, and a
# decision that lived only in a transcript was re-decided by the next
# context that had to ask the same question.
DEC_HDR = "| When (UTC) | Decision | Chosen | Overturned prior | Frozen by | Rationale |"
# The proof-auditor's vocabulary, worst last. A campaign with several
# proof-audit nodes files the worst verdict, the way several harness nodes
# file the worst exit: one WEAKENED is the campaign's answer.
PROOF_RANK = {"NOT-APPLICABLE": 0, "SOUND": 1, "UNPROVEN": 2, "WEAKENED": 3}
# RedTeamV1's severity ordinal. The contract binds worstSeverity to the
# findings and refuses a SHIP over HIGH or CRITICAL; this re-derives both
# from the findings themselves, so a validator that skipped the binding
# cannot file a SHIP over a CRITICAL as shippable.
SEVERITY_RANK = {"NONE": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
# What a final gate's blockAbove may name; the compiler validates the same set.
FOLLOWUP_SEVERITIES = ("LOW", "MEDIUM")


def wait_filename(campaign, node):
    """Keep both readable components and hash their complete identity."""
    import hashlib
    slug = lambda value: "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in value)
    digest = hashlib.sha256(json.dumps([campaign, node], ensure_ascii=True).encode("utf-8")).hexdigest()[:16]
    return f"{slug(campaign)[:80]}.{slug(node)[:40]}.{digest}.json"


def red_team_coverage_issue(coverage):
    """Validate the durable scope of a SHIP independently of schema execution."""
    if not isinstance(coverage, dict):
        return "SHIP has no coverage object"
    subject = coverage.get("subject")
    if not isinstance(subject, list) or not subject:
        return "SHIP coverage has no repository ranges"
    for item in subject:
        if not isinstance(item, dict) or any(
                not isinstance(item.get(key), str) or not item[key].strip()
                for key in ("repository", "base", "head")):
            return "SHIP coverage has an invalid repository/base/head"
        if any(not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", item[key], re.IGNORECASE)
               for key in ("base", "head")):
            return "SHIP coverage must pin base/head to full Git object ids"
        if any(type(item.get(key)) is not int or item[key] < 0
               for key in ("files", "additions", "deletions")):
            return "SHIP coverage needs nonnegative integer file and line counts"
    if len({item["repository"] for item in subject}) != len(subject):
        return "SHIP coverage repeats a repository"
    if type(coverage.get("attackers")) is not int or coverage["attackers"] < 1:
        return "SHIP coverage needs a positive attacker count"
    lenses = coverage.get("lenses")
    if (not isinstance(lenses, list) or not lenses
            or any(not isinstance(lens, str) or not lens.strip() for lens in lenses)):
        return "SHIP coverage needs named lenses"
    if len(set(lenses)) != len(lenses):
        return "SHIP coverage repeats a lens"
    if type(coverage.get("sampled")) is not bool:
        return "SHIP coverage must declare whether the review sampled"
    import review_gates
    return review_gates.shape(coverage)


def red_team_coverage_records(summary):
    """Keep each gate's coverage beside redTeam, including foreach outputs."""
    records = []
    contracts = summary.get("contracts") or {}
    for node, value in (summary.get("results") or {}).items():
        for index, result in enumerate(value if isinstance(value, list) else [value]):
            if not isinstance(result, dict):
                continue
            if contracts.get(node) == "RedTeamV1" or (
                    contracts.get(node) is None and result.get("verdict") in ("SHIP", "BLOCK")):
                record = {"node": node, "verdict": result.get("verdict"),
                          "coverage": result.get("coverage")}
                if isinstance(value, list):
                    record["index"] = index
                records.append(record)
    return records



def red_team_unresolved(r):
    if "review" not in r:
        return False
    review = r["review"]
    return (not isinstance(review, dict) or any(k in review and
            (not isinstance(review[k], list) or bool(review[k]))
            for k in ("blockers", "unverified", "deadLenses")))


def red_team_incoherent(r):
    """Why a RedTeamV1 result cannot be taken at its verdict, or None."""
    if r.get("verdict") not in ("SHIP", "BLOCK") or not isinstance(r.get("findings"), list):
        return "invalid red-team verdict or findings array"
    if any(not isinstance(f, dict) or f.get("severity") not in ("LOW", "MEDIUM", "HIGH", "CRITICAL")
           or any(not isinstance(f.get(k), str) for k in ("finding", "exploit_path", "minimal_fix"))
           for f in r["findings"]):
        return "malformed finding or unknown severity cannot be omitted"
    worst = max((SEVERITY_RANK.get((f or {}).get("severity"), 0)
                 for f in (r.get("findings") or []) if isinstance(f, dict)), default=0)
    name = next(k for k, v in SEVERITY_RANK.items() if v == worst)
    if r.get("verdict") == "SHIP" and worst >= SEVERITY_RANK["HIGH"]:
        return f"SHIP over a {name} finding"
    if "worstSeverityRank" in r and type(r["worstSeverityRank"]) is not int:
        return "worstSeverityRank must be an integer"
    if ("worstSeverityRank" in r or "worstSeverity" in r) and (
            r.get("worstSeverityRank") != worst
            or SEVERITY_RANK.get(r.get("worstSeverity")) != worst):
        return (f"worstSeverity {r.get('worstSeverity')}/{r.get('worstSeverityRank')} "
                f"disagrees with its findings, whose worst is {name}")
    if r.get("verdict") == "SHIP":
        issue = red_team_coverage_issue(r.get("coverage"))
        if issue:
            return issue
        if red_team_unresolved(r):
            return "SHIP has unresolved coverage or exploit blockers"
    return None



def red_team_review_receipts(summary):
    """Recognize intermediate claims only after complete, source-bound refutation.

    The compiler writes these receipts from actual panel returns, not from the
    final gate agent. Legacy summaries without receipts retain every BLOCK.
    Returns (exempt stages, errors, follow-ups a SHIP under blockAbove carries).
    """
    meta = summary.get("redTeamReviews")
    if meta is None:
        return set(), [], []
    if not isinstance(meta, dict) or any(not isinstance(meta.get(k), dict)
                                         for k in ("terminals", "checks", "expected")):
        return set(), ["invalid red-team stage/refutation receipts"], []
    results = summary.get("results") or {}
    exempt, errors, followups = set(), [], []
    prose = ("severity", "finding", "exploit_path", "minimal_fix")

    def held(value):
        # A repository's own contract may type a field as an object or a
        # list. Those are compared by content, as the compiled panel
        # compares them, and a dict cannot be a set member as it is.
        if isinstance(value, (dict, list)):
            # Tagged, so a string that merely spells the structure is not it.
            return ("structure", json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
        return value

    text = lambda f: tuple(held(f.get(k)) for k in prose)

    def key(f, by):
        # The compiled panel's rule, re-derived: the graph's declared
        # dedupe key when the claim carries every field of it, and the
        # claim's exact text otherwise, so an absent field merges nothing.
        keyed = by is not None and all(f.get(k) is not None and str(f.get(k)).strip() != "" for k in by)
        return ("key" if keyed else "text",) + tuple(held(f.get(k)) for k in (by if keyed else prose))
    identity = lambda c: sorted(tuple(s[k] for k in ("repository", "base", "head", "files", "additions", "deletions")) for s in c["subject"])
    for terminal, info in meta["terminals"].items():
        final = results.get(terminal)
        if not isinstance(final, dict) or final.get("verdict") != "SHIP":
            continue
        try:
            if red_team_incoherent(final):
                raise ValueError("terminal result is incoherent")
            if not isinstance(info, dict):
                raise ValueError("invalid terminal stage identity")
            sources, stages = info.get("sources"), info.get("stages")
            if (not isinstance(sources, list) or not sources or not all(isinstance(x, str) for x in sources)
                    or len(set(sources)) != len(sources) or not isinstance(stages, list)
                    or not all(isinstance(x, str) for x in stages) or not set(sources) <= set(stages)
                    or terminal in stages):
                raise ValueError("missing source/stage bindings")
            block_above = info.get("blockAbove")
            if "blockAbove" in info and block_above not in FOLLOWUP_SEVERITIES:
                raise ValueError("invalid blockAbove")
            limit = SEVERITY_RANK[block_above] if block_above else 0
            if not isinstance(final.get("followups", []), list):
                raise ValueError("invalid followups")
            carried = []

            def standing(row, votes, restated, by):
                """The follow-up that carries a claim every refuter confirmed, or why there is none."""
                if row["kills"]:
                    raise ValueError("a divided panel leaves a claim unresolved")
                if any(v.get("severity") not in ("LOW", "MEDIUM", "HIGH", "CRITICAL") for v in votes):
                    raise ValueError("a standing claim lacks a severity from every refuter")
                agreed = max(SEVERITY_RANK.get(x.get("severity"), 0) for x in [row] + restated + votes)
                name = next(k for k, v in SEVERITY_RANK.items() if v == agreed)
                if agreed > limit:
                    raise ValueError(f"a {name} claim survives above blockAbove {block_above}")
                same = lambda f: isinstance(f, dict) and key(dict(f, severity=row.get("severity")), by) == key(row, by)
                matched = [f for f in final.get("followups", []) if same(f)]
                if not matched:
                    raise ValueError(f"a standing {name} claim has no follow-up")
                understated = next((f for f in matched if f.get("severity") != name), None)
                if understated is not None:
                    raise ValueError(f"follow-up rates a {name} claim {understated.get('severity')}")
                if any(not isinstance(f.get(k), str) or not f[k].strip() for f in matched for k in ("target", "reproduction")):
                    raise ValueError("follow-up needs a target and a reproduction")
                if not any(same(f) and f.get("severity") == name for f in final["findings"]):
                    raise ValueError("follow-up is missing from the final findings")
                return dict(matched[0], node=terminal)
            claims, attacker_count = [], 0
            for source in sources:
                values, expected = results.get(source), meta["expected"].get(source)
                if (not isinstance(values, list) or not isinstance(expected, dict)
                        or type(expected.get("attackers")) is not int or expected["attackers"] < 1
                        or len(values) != expected["attackers"]):
                    raise ValueError("missing source attacker")
                named = []
                for r in values:
                    if not isinstance(r, dict) or red_team_incoherent(r):
                        raise ValueError("malformed source review")
                    coverage = r.get("coverage")
                    if red_team_coverage_issue(coverage) or identity(coverage) != identity(final["coverage"]):
                        raise ValueError("source review lacks matching pinned coverage")
                    if coverage["sampled"] and not final["coverage"]["sampled"]:
                        raise ValueError("final review hides sampled source")
                    if not set(coverage["lenses"]) <= set(final["coverage"]["lenses"]):
                        raise ValueError("final review omits a source lens")
                    if red_team_unresolved(r):
                        raise ValueError("source has unresolved coverage")
                    if r["verdict"] == "BLOCK" and not r["findings"]:
                        raise ValueError("source blocked without a refutable claim")
                    attacker_count += coverage["attackers"]
                    named.extend(coverage["lenses"])
                    claims.extend(r["findings"])
                required = expected.get("lenses")
                if not isinstance(required, list) or not set(required) <= set(named):
                    raise ValueError("missing configured source lens")
            if final["coverage"]["attackers"] != attacker_count:
                raise ValueError("terminal attacker count differs from completed sources")
            # Include intermediate collections as well as raw attackers: a new
            # claim cannot disappear merely because the collector invented it.
            for stage in stages:
                if stage not in results:
                    raise ValueError("missing intermediate review stage")
                for row in _each(results[stage]):
                    if "verdict" in row:
                        if red_team_incoherent(row):
                            raise ValueError("malformed intermediate review")
                        if red_team_unresolved(row):
                            raise ValueError("intermediate review has unresolved blockers")
                        claims.extend(row["findings"])
                    elif "severity" in row:
                        claims.append(row)
            # checked[(key fields, class)] holds every wording the refuters
            # of that class were shown.
            checked = {}
            for check in meta["checks"].values():
                if not isinstance(check, dict) or not isinstance(check.get("ids"), list):
                    raise ValueError("invalid independent-refuter binding")
                if not set(check["ids"]) & set(sources):
                    continue
                if set(check["ids"]) != set(sources):
                    raise ValueError("refuter receipt names different sources")
                if check.get("unresolved") is not False:
                    raise ValueError("intermediate review has unresolved blockers")
                requested, rows = check.get("requested"), check.get("rows")
                if type(requested) is not int or requested < 1 or not isinstance(rows, list):
                    raise ValueError("invalid requested refuter count")
                by = check.get("keyBy")
                if by is not None and (not isinstance(by, list) or not by
                                       or not all(isinstance(k, str) and k for k in by)):
                    raise ValueError("invalid claim key in refuter receipt")
                by = tuple(by) if by is not None else None
                dropped = check.get("dropped")
                if dropped is not None and (not isinstance(dropped, list)
                                            or not all(isinstance(x, dict) for x in dropped)):
                    raise ValueError("invalid unjudged-collector-claim receipt")
                for row in rows:
                    votes = row.get("votes") if isinstance(row, dict) else None
                    if (not isinstance(votes, list) or len(votes) != requested
                            or row.get("unverified") is not False
                            or type(row.get("cast")) is not int or row["cast"] != requested
                            or any(not isinstance(v, dict) or not isinstance(v.get("refuted"), bool)
                                   or not isinstance(v.get("reason"), str) or not v["reason"].strip() for v in votes)
                            or type(row.get("kills")) is not int
                            or row["kills"] != sum(v["refuted"] for v in votes)
                            or (row["kills"] != requested and not limit)):
                        raise ValueError("missing, divided or unresolved independent refuters")
                    restated = row.get("restatements", [])
                    if not isinstance(restated, list) or not all(isinstance(x, dict) for x in restated):
                        raise ValueError("invalid restatements in refuter receipt")
                    if row["kills"] != requested:
                        carried.append(standing(row, votes, restated, by))
                    # A merged class is as severe as its worst wording.
                    if any(x.get("severity") in ("MEDIUM", "HIGH", "CRITICAL")
                           for x in [row] + restated) and requested < 3:
                        raise ValueError("MEDIUM+ claim needs three independent refuters")
                    if any(key(x, by) != key(row, by) for x in restated):
                        raise ValueError("refuter receipt merges claims with different keys")
                    checked.setdefault((by, key(row, by)), set()).update(text(x) for x in [row] + restated)
            # A claim is refuted when some panel's class holds its exact
            # wording: sharing a key with a refuted claim is not enough,
            # because the refuters never read a wording that is not there.
            keys = {by for by, _ in checked}
            if any(not any(text(claim) in checked.get((by, key(claim, by)), ()) for by in keys) for claim in claims):
                raise ValueError("source/intermediate claim has no unanimous refutation receipt")
            exempt.update(stages)
            followups.extend(carried)
        except (ValueError, TypeError, KeyError) as e:
            errors.append(f"{terminal}: red-team refutation receipts refused: {e}")
    return exempt, errors, followups


def cell(s, n=160):
    """One table cell: no pipes, no newlines, bounded."""
    s = str(s).replace("|", "\\|").replace("\n", " ").strip()
    return (s[: n - 1] + "…") if len(s) > n else s


def decision_rows(summary, ts):
    """A row per DecisionV1 the run produced, newest-run-first order.

    Imported decisions are excluded: they were decided — and filed — by the
    run named in decisionsImported, and re-filing them under every honoring
    campaign would stamp an old choice with a new date once per run.
    """
    results = summary.get("results") or {}
    contracts = summary.get("contracts") or {}
    decided = summary.get("decisions") or {}
    imported = summary.get("decisionsImported") or {}
    # Prefer the campaign's own decisions map; fall back to the contract map
    # so a graph that produced a DecisionV1 without `decides` is still filed.
    seen, rows = set(), []
    for did, rec in decided.items():
        if did in imported or not isinstance(rec, dict):
            continue
        seen.add(id(rec))
        rows.append((did, rec))
    for node, value in results.items():
        if contracts.get(node) == "DecisionV1" and isinstance(value, dict):
            if id(value) not in seen:
                rows.append((node, value))
    out = []
    for did, r in rows:
        out.append(
            f"| {ts} | {cell(did, 80)} | {cell(r.get('chosen'), 60)} "
            f"| {'YES' if r.get('overturned_prior') else 'no'} "
            f"| {cell(r.get('frozen_by') or 'none', 40)} "
            f"| {cell(r.get('rationale'))} |"
        )
    return out


def count_items(results, reducers=()):
    """Total array items across all node results.

    Deliberately generic: a review campaign's arrays are findings, a build
    campaign's are tests and evidence lines. The Evidence row therefore says
    "item(s)", not "finding(s)" — calling a slice's test list "verified
    findings" would overstate what the run actually established.

    Reduce nodes are excluded: their output is the source node's items,
    fewer, and counting both sides of a reduce would inflate "produced" by
    exactly the work the reducer exists to remove.
    """
    n = 0
    for node, v in (results or {}).items():
        if node in reducers:
            continue
        if isinstance(v, list):
            n += len(v)
        elif isinstance(v, dict):
            for vv in v.values():
                if isinstance(vv, list):
                    n += len(vv)
    return n


def _each(value):
    """Yield the result objects a node produced: one, or one per item."""
    if isinstance(value, list):
        for v in value:
            if isinstance(v, dict):
                yield v
    elif isinstance(value, dict):
        yield value


def derive(summary):
    """Read the harness exit and red-team verdict out of the run itself.

    These arrive as CLI flags defaulting to 'n/a', which makes the two
    columns that decide whether a campaign shipped depend on a live
    orchestrator remembering to pass them. The run already knows: nodes
    carry declared contracts, and the compiler emits the nodeId -> contract
    map precisely so this does not have to guess from a result's shape.

    Returns (harness_exit, red_team_verdict, blocked, proof_verdict,
    proof_surface, incoherent, followups) with None where the campaign genuinely
    produced no such node; `incoherent` lists red-team results whose verdict
    their own findings contradict, each of which blocks like a BLOCK, and
    `followups` the confirmed claims a SHIP under blockAbove carries. The proof verdict is the ProofV1 node's, worst of several, and
    proof_surface is how many files, obligations or suites it reviewed —
    a SOUND over zero is vacuous and the row says so.
    """
    results = summary.get("results") or {}
    contracts = summary.get("contracts") or {}
    exempt, receipt_errors, followups = red_team_review_receipts(summary)
    harness, verdict, blocked = None, ("BLOCK" if receipt_errors else None), bool(receipt_errors)
    proof, proof_surface = None, None
    incoherent = list(receipt_errors)
    for node, value in results.items():
        c = contracts.get(node)
        for r in _each(value):
            if c == "HarnessCheckV1" or (c is None and "exit" in r):
                e = r.get("exit")
                if e is not None:
                    # Worst exit across every harness node: one red run is
                    # the campaign's answer, whatever a later one says.
                    harness = e if harness in (None, 0) else harness
            if c == "FixCheckV1" and isinstance(r.get("packetCheck"), dict):
                e = r["packetCheck"].get("exit")
                if type(e) is int:
                    harness = e if harness in (None, 0) else harness
            if node not in exempt and (c == "RedTeamV1" or (c is None and r.get("verdict") in ("SHIP", "BLOCK"))):
                v = r.get("verdict")
                why = red_team_incoherent(r)
                if why:
                    incoherent.append(f"{node}: {why}")
                    v = "BLOCK"
                if v == "BLOCK":
                    verdict, blocked = "BLOCK", True
                elif v and verdict is None:
                    verdict = v
            pv = r.get("verdict")
            if c == "ProofV1" or (c is None and pv in PROOF_RANK and "surface" in r):
                if pv in PROOF_RANK and (proof is None or PROOF_RANK[pv] > PROOF_RANK[proof]):
                    proof = pv
                    sf = r.get("surface")
                    proof_surface = len(sf) if isinstance(sf, list) else 0
    return harness, verdict, blocked, proof, proof_surface, incoherent, followups


def repair_receipts(summary, graph, root=None):
    """Freeze the actual graph's independent checker descriptors at recording."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "repair_checks.py")
    spec = importlib.util.spec_from_file_location("repair_checks_recorder", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    frozen = helper.from_graph(graph, root=root)
    commits, problems = helper.checked(summary, frozen)
    return frozen, commits, problems


def checked_commits(summary, graph):
    return repair_receipts(summary, graph)[1]


# A post-run veto is the logged way to lower a recorded verdict after the
# run. It can only lower, so nothing below ever yields SHIP.
def veto_shape(entry):
    """A veto entry this recorder wrote: a reason, and evidence it can name."""
    evidence = entry.get("evidence") if isinstance(entry, dict) else None
    return (isinstance(evidence, dict)
            and isinstance(entry.get("reason"), str) and bool(entry["reason"].strip())
            and isinstance(evidence.get("sha256"), str)
            and re.fullmatch(r"[0-9a-f]{64}", evidence["sha256"]) is not None
            and type(evidence.get("bytes")) is int and evidence["bytes"] > 0)


def veto_key(entry):
    return entry["reason"], entry["evidence"]["sha256"]


def _artifacts():
    """run_artifacts, which says where a run's records are and reads its campaign."""
    import run_artifacts
    return run_artifacts


def root_store(root):
    return _artifacts().store(root)


def clone_store(start):
    """The clone-wide runs directory the recorder copies every run into, or None."""
    try:
        import memory as _memory
        return _memory.runs_path(start)
    except Exception:  # noqa: BLE001 - a missing git or module only narrows what is read
        return None


def run_stores(root, *files):
    """Every runs directory that can hold an earlier record of a run.

    The store under --root, and the store of every directory above the
    graph and the Evidence file: a record is accepted only when both really
    sit under its root, so whichever root an earlier record of the same
    file was given, its store is one of these. The clone-wide store is read
    as well, where there is one, so a run recorded in one linked worktree
    is usually seen from another. That store moves with FPL_MEMORY_HOME,
    and nothing is decided on its being there. A run's vetoes and earlier
    attempts are read from all of them. Only the store under --root and
    the clone-wide store are written to.
    """
    starts = dict.fromkeys([root] + [os.path.dirname(os.path.realpath(named)) for named in files if named])
    return _artifacts().stores(root, *files, shared=[clone_store(start) for start in starts])


def run_records(stores, run_id):
    return _artifacts().records(stores, run_id)


def veto_journal(runs, run_id):
    return os.path.join(runs, "vetoes", run_id + ".json")


def journal_veto(root, run_id, entry, stores=None):
    """Put an accepted veto on file under its run id before anything else can refuse.

    A record can still be refused after its veto was read: two waits on one
    node, a stale packet, an input whose pin no longer holds. The veto is
    about the run, so it is kept whether or not this record is. It is
    written under --root and, where there is one, in the clone-wide store,
    so another checkout of the clone reads it too. Each file is replaced
    whole and holds every veto the run id has been given.
    """
    from workfile_lock import workfile_lock
    targets = [root_store(root)]
    shared = clone_store(root)
    if shared and os.path.realpath(shared) != os.path.realpath(targets[0]):
        targets.append(shared)
    for position, runs in enumerate(targets):
        path = veto_journal(runs, run_id)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            # Read, merge and replace as one step: two recorders given a veto
            # at the same moment each read the file before the other wrote it.
            with workfile_lock(os.path.join(os.path.dirname(runs), "veto-" + run_id)):
                kept = {veto_key(old): old for old in filed_vetoes(root, run_id, list(stores or []) + [runs])}
                kept.setdefault(veto_key(entry), entry)
                fd, temporary = tempfile.mkstemp(prefix=".veto-", dir=os.path.dirname(path))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as out:
                        json.dump({"runId": run_id,
                                   "vetoes": sorted(kept.values(), key=lambda e: str(e.get("filedAt")))},
                                  out, indent=2, sort_keys=True)
                        out.write("\n")
                    os.replace(temporary, path)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
        except OSError:
            if position == 0:
                raise  # The veto is on file under --root or it is refused.


def filed_vetoes(root, run_id, stores=None):
    """Every veto already filed on this run id, oldest first.

    Read from the latest record, from each retained attempt and from the
    run id's veto journal, in every store that can hold them, so a veto
    outlives a second record that was not given the flag, a latest pointer
    that was replaced, a record that was refused after the veto was read
    and a record made under another root. A record's entry is preferred to
    a journal's: it says what the veto was filed over. A file that cannot
    be read adds nothing.
    """
    stores = stores or [root_store(root)]
    paths = run_records(stores, run_id) + [veto_journal(runs, run_id) for runs in stores]
    found = {}
    for path in paths:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            if b'"vetoes"' not in raw:
                continue
            row = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError):
            continue
        if (not isinstance(row, dict) or row.get("runId") != run_id
                or not isinstance(row.get("vetoes"), list)):
            continue
        for entry in row["vetoes"]:
            if veto_shape(entry):
                found.setdefault(veto_key(entry), entry)
    return sorted(found.values(), key=lambda entry: str(entry.get("filedAt")))


def read_veto(reason, evidence_path, when):
    """One --veto, checked, with its evidence read once.

    Raises ValueError naming the refusal. A veto nobody can account for is
    not a record: it needs a reason and a file that holds something.
    """
    if reason is None or not reason.strip():
        raise ValueError("VETO-REASON-REQUIRED: --veto-evidence needs --veto <reason>, "
                         "and the reason cannot be blank")
    if evidence_path is None:
        raise ValueError("VETO-EVIDENCE-REQUIRED: --veto needs --veto-evidence <file> "
                         "holding what the post-run check reported")
    if not os.path.isfile(evidence_path):
        raise ValueError(f"VETO-EVIDENCE-MISSING: {evidence_path} is not a file")
    try:
        with open(evidence_path, "rb") as fh:
            data = fh.read()
    except OSError as e:
        raise ValueError(f"VETO-EVIDENCE-MISSING: {evidence_path} cannot be read ({e.strerror or e})")
    if not data.strip():
        raise ValueError(f"VETO-EVIDENCE-EMPTY: {evidence_path} holds no evidence")
    return {"reason": reason.strip(), "filedAt": when,
            "evidence": {"path": evidence_path, "sha256": hashlib.sha256(data).hexdigest(),
                         "bytes": len(data)}}, data


def file_veto_evidence(root, digest, data):
    """Keep the bytes beside the run's attempts, named by their sha256.

    The store and the discipline are repair_checks.retain_evidence's: one
    immutable file per digest, never a link, never rewritten.
    """
    from pathlib import Path
    base = Path(root).resolve() / ".claude/fluxpoint/runs/evidence"
    base.mkdir(parents=True, exist_ok=True)
    if base.resolve() != base:
        raise ValueError("retained evidence directory must be canonical")
    target = base / digest
    if target.is_symlink():
        raise ValueError("retained evidence cannot be a symlink")
    if not target.exists():
        fd, temporary = tempfile.mkstemp(prefix=".veto-", dir=str(base))
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            try:
                os.link(temporary, str(target))
            except FileExistsError:
                pass
        finally:
            os.unlink(temporary)
    if target.read_bytes() != data:
        raise ValueError("immutable retained evidence changed: " + digest)
    return str(target)


def resumed_past(root, run_id, summary, stores=None):
    """Why this record is a second roll of a node that runs once per run, or None.

    A node that declares "resume": "never" is held at launch by resume.py,
    by the compiler's plan and by the compiled script. A native resume
    launched by hand, with the first launch's own arguments, names no
    source run and passes all three. It keeps its run id, though, so it
    arrives here as a later attempt under an id whose earlier attempt had
    started the node. A resume that names its source is held to that
    source's record in the same way, and to every other run joined to the
    source by a resume: they are one campaign. An attempt that did not
    start the node itself is no roll of it and is filed, whenever it
    arrives.
    """
    stores = stores or [root_store(root)]
    source = summary.get("resumeSource")
    source_id = source.get("runId") if isinstance(source, dict) else None
    # Always read: the result may carry neither a declaration nor a source,
    # when the field was deleted from the graph and the run resumed by hand.
    members = _artifacts().lineage(stores, run_id, source_id)
    paths = [path for member in members for path in run_records(stores, member)]

    def same(a, b):
        strip = lambda s: {k: v for k, v in s.items() if k != "evidenceUnpinned"}
        return strip(a) == strip(b)

    earlier, unread = [], []
    for path in paths:
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as error:
            if not _artifacts().absent(error):
                unread.append(path)
            continue
        try:
            row = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            unread.append(path)
            continue
        prior = row.get("summary") if isinstance(row, dict) else None
        if not isinstance(prior, dict):
            unread.append(path)
            continue
        if same(prior, summary) and row.get("runId") == run_id:
            # This result itself, on file under this run id. It is no earlier
            # attempt, so it is left out, and it excuses nothing either: a
            # copy can sit in any store that is read, and every other attempt
            # still has to be weighed.
            continue
        earlier.append((row.get("runId"), prior))
    # Nothing to hold when no attempt that can be read declares such a node.
    if not summary.get("noResume") and not any(prior.get("noResume") for _, prior in earlier):
        return None
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "compile_graph_recorder", os.path.join(os.path.dirname(os.path.abspath(__file__)), "compile-graph.py"))
    compiler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(compiler)
    for prior_id, prior in earlier:
        # Held to what either attempt was compiled with: the field may have
        # been added to the graph, or deleted from it, between the two.
        held = dict(compiler.held_no_resume({}, summary), **compiler.held_no_resume({}, prior))
        started = compiler.run_started(prior, (), held)
        rolled = compiler.run_started(summary, (), held)
        for node, after in held.items():
            hit = [nid for nid in after if nid in started]
            # Only a result that started the node itself is a roll of it.
            if hit and any(nid in rolled for nid in after):
                which = ("an earlier attempt of this run" if prior_id == run_id
                         else f"the run this one resumes ({prior_id})" if prior_id == source_id
                         else f"{prior_id}, a run joined to this one by a resume,")
                return (f"RESUME-PAST-NO-RESUME-NODE: {node} — {which} started "
                        f"{', '.join(repr(nid) for nid in hit)}, and '{node}' declares "
                        f"\"resume\": \"never\": this result is a second roll of it. The earlier "
                        f"record stands. Launch fresh for a run that can be recorded.")
    held = dict(compiler.held_no_resume({}, summary))
    for _, prior in earlier:
        held.update(compiler.held_no_resume({}, prior))
    rolled = compiler.run_started(summary, (), held)
    if unread and any(nid in rolled for after in held.values() for nid in after):
        # A record that cannot be read may be the one that started the node.
        node = sorted(node for node, after in held.items() if any(nid in rolled for nid in after))[0]
        return (f"RESUME-REACH-UNKNOWN: {node} — an earlier record of this run cannot be read "
                f"({unread[0]}), so whether it started '{node}' is not known, and '{node}' "
                f"declares \"resume\": \"never\". Launch fresh for a run that can be recorded.")
    return None


def under_root(path, root):
    """Whether a file really sits in the project root, once every link is followed.

    The file a row is written to is the one a link resolves to, and a run's
    earlier records are found by walking up from that file. So a root
    reached through a linked directory holds its files, and a directory
    that only holds a link to a WORK.md kept elsewhere does not hold it.
    """
    return _inside(os.path.realpath(path), os.path.realpath(root))


def _inside(child, parent):
    try:
        child, parent = os.path.normcase(child), os.path.normcase(parent)
        return os.path.commonpath([child, parent]) == parent
    except ValueError:  # two drives on Windows
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--graph", default="WORK.md",
                    help="the graph file the run was compiled from: its SPEC: header "
                         "names the packet the run is held to")
    ap.add_argument("--evidence", default=None,
                    help="the file carrying the Evidence and Decisions tables the rows "
                         "go into (default: --graph). A campaign in GRAPH.<name>.md "
                         "with a packet of its own files into WORK.md this way")
    ap.add_argument("--result", help="file holding the workflow's return value (default stdin)")
    ap.add_argument("--harness", default="n/a", help="independent harness exit code")
    ap.add_argument("--red-team", default="n/a",
                    help="SHIP | BLOCK | n/a. A fallback for a summary with no red-team node; "
                         "ignored, and reported as ignored, whenever the summary carries a "
                         "red-team verdict. To lower a derived verdict after the run use --veto")
    ap.add_argument("--veto", default=None, metavar="REASON",
                    help="lower the recorded red-team verdict to BLOCK because a check that ran "
                         "after the run refused it. Needs --veto-evidence. A veto only lowers: "
                         "over a BLOCK it changes no verdict, and it never yields SHIP. It stays "
                         "on the run id, so recording the run again keeps it")
    ap.add_argument("--veto-evidence", default=None, metavar="FILE",
                    help="the file holding what that check reported. It must exist and hold "
                         "something. Its sha256 and size go into the run artifact and its bytes "
                         "are kept under .claude/fluxpoint/runs/evidence")
    ap.add_argument("--proof-audit", default="n/a",
                    help="SOUND | WEAKENED | UNPROVEN | NOT-APPLICABLE | n/a")
    ap.add_argument("--executor", default="workflow", choices=("workflow", "degraded-subagents"))
    ap.add_argument("--state-dir", default=None,
                    help="must resolve to <root>/.claude/fluxpoint/runs")
    ap.add_argument("--root", default=".", help="repo root holding .claude/fluxpoint")
    ap.add_argument('--unpinned-ok', action='append', default=[], metavar='ABSOLUTE_PATH',
                    help='explicitly record an input path without a byte pin (repeatable; retained in artifact)')
    args = ap.parse_args()
    args.root = os.path.realpath(args.root)
    canonical_runs = os.path.realpath(os.path.join(args.root, ".claude", "fluxpoint", "runs"))
    if args.state_dir is not None and os.path.realpath(args.state_dir) != canonical_runs:
        ap.error("--state-dir must resolve to " + canonical_runs)
    args.state_dir = canonical_runs
    if (not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", args.run_id or "")
            or args.run_id.endswith('.') or args.run_id in (".", "..")
            or args.run_id.split('.')[0].upper() in ({"CON", "PRN", "AUX", "NUL"}
                | {"COM" + str(n) for n in range(1, 10)} | {"LPT" + str(n) for n in range(1, 10)})):
        ap.error("--run-id must be a safe filename component without drive prefixes or streams")
    evidence_file = args.evidence or args.graph
    # A run's earlier attempts and its vetoes are read from the stores above
    # the files it is recorded into. Started in another directory without
    # --root, the recorder used to read an empty store, and filed the run
    # into the same Evidence table as if nothing had been recorded before.
    # So the files a record is about have to sit under its root, by their
    # real paths, and every store above them is read as well as the root's.
    # A root beside or below the graph is refused wherever it is, a clone
    # included: the clone-wide store moves with FPL_MEMORY_HOME, and the
    # ledger and the waits would be written where no resume looks for them.
    for flag, named in (("--graph", args.graph), ("--evidence", args.evidence)):
        if named is not None and not under_root(named, args.root):
            real = os.path.realpath(named)
            # Which way out is named is decided on the real paths as well.
            # The directory the file is entered in is in the project and
            # the file is somewhere else: the entry is a link.
            holder = os.path.realpath(os.path.dirname(named) or os.curdir)
            if _inside(os.path.join(holder, os.path.basename(named)), args.root):
                ap.error(f"{flag} {named} is {real} once its links are followed, which is outside "
                         f"the project root {args.root}. A row is written to the file a link "
                         f"resolves to, and a run's earlier records are found from that file, so "
                         f"keep the file itself inside the project")
            ap.error(f"{flag} {named} is outside the project root {args.root}, whose "
                     f".claude/fluxpoint/runs this record goes into: pass --root <project-root>, "
                     f"the project directory that {os.path.basename(real)} sits under")
    stores = run_stores(args.root, args.graph, evidence_file)

    raw = open(args.result, encoding="utf-8").read() if args.result else sys.stdin.read()
    try:
        summary = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"record-run: result is not JSON: {e}", file=sys.stderr)
        return 1

    # 0. Irreversible effects go into the once-only ledger before anything
    # can refuse this record. The ledger does not vouch for the run — it
    # records that an effect nobody can undo already happened, so the next
    # resume replays it instead of performing it twice. Refusing the record
    # first (a stale packet, say) used to leave the effect on chain with no
    # row, and the next resume asked to confirm it again.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    ledger_written = []
    try:
        import ledger as _ledger
        ledger_written = _ledger.append_from_summary(args.root, summary, args.run_id)
        for r in ledger_written:
            print(f"record-run: ledger recorded {r['node']} — {r['evidence']}")
    except Exception as e:  # noqa: BLE001 - never lose the Evidence row over this
        print(f"record-run: ledger append failed: {e}", file=sys.stderr)

    # A veto nobody can account for is refused here, before the record takes
    # the work file, so the refusal leaves nothing behind it. The ledger above
    # is the one thing already written, for the reason it gives.
    new_veto = evidence_bytes = None
    if args.veto is not None or args.veto_evidence is not None:
        try:
            new_veto, evidence_bytes = read_veto(
                args.veto, args.veto_evidence,
                datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
        except ValueError as e:
            return veto_refused(e, ledger_written)

    # One record at a time into a work file. The checks below read what is
    # on file and the writes after them add to it, and nothing held the two
    # together: of two records started at the same moment each passed the
    # check the other was about to fail. A second roll of a once-only node
    # was filed beside the first, and a plain record landed above a veto
    # given in the same moment.
    import contextlib
    from workfile_lock import workfile_lock
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(workfile_lock(record_lock(evidence_file)))
        except OSError as e:
            print(f"record-run: {evidence_file} could not be taken for this record, so no run artifact "
                  f"or Evidence row was written: {e}", file=sys.stderr)
            if ledger_written:
                print(f"record-run: the once-only ledger still recorded "
                      f"{len(ledger_written)} irreversible effect(s) from this run",
                      file=sys.stderr)
            return 1
        return record(args, summary, evidence_file, stores, ledger_written, new_veto, evidence_bytes)


def veto_refused(why, ledger_written):
    print(f"record-run: veto refused, no run artifact or Evidence row written: {why}",
          file=sys.stderr)
    if ledger_written:
        print(f"record-run: the once-only ledger still recorded "
              f"{len(ledger_written)} irreversible effect(s) from this run",
              file=sys.stderr)
    return 2


def record_lock(evidence_file):
    """What one record at a time is held on: the work file's real name, so
    every root and every spelling of it meet on the same lock. It is kept
    beside the file, where the lock for the row itself already is."""
    return os.path.realpath(evidence_file) + ".record"


def record(args, summary, evidence_file, stores, ledger_written, new_veto, evidence_bytes):
    """Check the run against what is on file and file it, the work file held throughout."""
    # 0a. A node that runs once per run is not filed twice. Checked before
    # anything else is read or written, a veto's evidence included, so the
    # earlier attempt's record is left exactly as it is.
    if isinstance(summary, dict):
        rerolled = resumed_past(args.root, args.run_id, summary, stores)
        if rerolled:
            print(f"record-run: {rerolled} No run artifact, Evidence row or veto written.", file=sys.stderr)
            if ledger_written:
                print(f"record-run: the once-only ledger still recorded "
                      f"{len(ledger_written)} irreversible effect(s) from this run",
                      file=sys.stderr)
            return 2

    # 0b. A post-run veto's evidence is filed here, before anything below
    # writes. A veto that cannot be accounted for records nothing about the
    # run: no artifact, no Evidence row, no inbox item. Refusing it must not
    # drop the veto and file the run at its derived verdict either, so the
    # whole record is refused.
    # Read before this record's own veto is journaled, so it is told apart
    # from one that was already on file.
    earlier_vetoes = filed_vetoes(args.root, args.run_id, stores)
    if new_veto is not None:
        try:
            file_veto_evidence(args.root, new_veto["evidence"]["sha256"], evidence_bytes)
            journal_veto(args.root, args.run_id, new_veto, stores)
        except (OSError, ValueError) as e:
            return veto_refused(f"VETO-EVIDENCE-UNFILED: {e}", ledger_written)

    waits = summary.get("waits") or []
    wait_names = [wait_filename(summary.get("campaign", ""), w.get("node", "")) for w in waits]
    if len(set(wait_names)) != len(wait_names):
        print("record-run: duplicate wait identity; no wait or run artifact written", file=sys.stderr)
        return 2

    if summary.get('argsSha256') is not None:
        try:
            from embedded_args import recover
            recover(args.root, summary)
        except (OSError, ValueError, TypeError) as exc:
            print('record-run: immutable input verification failed: ' + str(exc), file=sys.stderr)
            return 2
    if summary.get('rerunPlan'):
        try:
            plan_ref = summary['rerunPlan']
            plans = os.path.realpath(os.path.join(args.root, '.claude/fluxpoint/plans'))
            path = os.path.realpath(plan_ref['path'])
            if os.path.dirname(path) != plans:
                raise ValueError('plan path is outside the canonical plan store')
            with open(path, 'rb') as handle:
                raw_plan = handle.read()
            if hashlib.sha256(raw_plan).hexdigest() != plan_ref['sha256']:
                raise ValueError('plan digest differs from the approved plan')
            if json.loads(raw_plan)['argsSha256'] != summary.get('argsSha256'):
                raise ValueError('plan arguments differ from the executed arguments')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print('record-run: rerun plan verification failed: ' + str(exc), file=sys.stderr)
            return 2

    # Pin bytes are harness inputs, not a claim an agent can vouch for. Do
    # this after the once-only ledger append, but before any run/Evidence row.
    try:
        import evidence_pins as _pins
        if args.unpinned_ok:
            summary['evidenceUnpinned'] = sorted(set(summary.get('evidenceUnpinned') or []) | set(args.unpinned_ok))
        _pins.validate_pinned_inputs(args.root, summary.get("inputs") or {},
                                     summary.get("evidenceUnpinned") or [])
    except (OSError, ValueError, TypeError) as e:
        print(f"record-run: evidence pin verification failed: {e}", file=sys.stderr)
        return 1

    import specification as _spec
    harness_identity = None
    specification_coverage = None
    try:
        # The graph file's SPEC: header names the packet this campaign is
        # held to; a repository can carry one per campaign.
        spec_path = _spec.canonical(_spec.graph_headers(args.graph).get("SPEC"))
    except (OSError, ValueError) as e:
        print(f"record-run: {args.graph}: {e}", file=sys.stderr)
        return 1
    if "specification" in summary or spec_path or _spec.required(args.root):
        try:
            ran = _spec.canonical(summary.get("specificationPath"))
            if ran and spec_path and ran != spec_path:
                raise ValueError(f"the run was compiled against {ran}, but {args.graph} "
                                 f"declares SPEC: {spec_path}")
            identity, specification_coverage = _spec.recording_identity(args.root, summary.get('specification'), spec=spec_path or ran)
            harness_identity = _spec.harness_record(args.root, spec=spec_path or ran)
        except (OSError, ValueError, TypeError) as e:
            print(f"record-run: spec verification failed: {e}", file=sys.stderr)
            if ledger_written:
                print(f"record-run: the once-only ledger still recorded "
                      f"{len(ledger_written)} irreversible effect(s) from this run — "
                      f"they happened whatever the packet says, and a resume "
                      f"must replay them rather than fire them again",
                      file=sys.stderr)
            return 1

    prov = summary.get("provenance") or []
    ok = sum(1 for p in prov if p.get("status") == "OK")
    dead = sum(1 for p in prov if p.get("status") == "DEAD")
    # Work declined for budget is neither success nor failure, and must never
    # be filed as either — a skipped node means the campaign covered less
    # ground than it set out to.
    skipped = sum(1 for p in prov if p.get("status") == "SKIPPED")
    partial = [p for p in prov if p.get("status") == "INCOMPLETE"]
    outcome = summary.get("outcome", "UNKNOWN")
    findings = count_items(summary.get("results"),
                           set(summary.get("reducers") or []))
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")

    # Derived beats declared: the flags are a fallback for a run whose
    # summary carries no such node, never an override of one that does.
    d_harness, d_verdict, blocked, d_proof, proof_surface, incoherent, red_team_followups = derive(summary)
    red_team_coverage = red_team_coverage_records(summary)
    for why in incoherent:
        print(f"record-run: red-team result refused at its verdict — {why}",
              file=sys.stderr)
    harness = str(d_harness) if d_harness is not None else args.harness
    red_team = d_verdict if d_verdict is not None else args.red_team
    if d_verdict is None and red_team == "SHIP":
        incoherent.append("SHIP flag has no recorded red-team verdict and coverage")
        blocked, red_team = True, "BLOCK"
        print("record-run: a SHIP flag without a coverage-bearing result cannot "
              "establish a shippable review", file=sys.stderr)
    # A veto filed on this run id, by this record or an earlier one, lowers
    # the recorded verdict to BLOCK and takes the path a derived BLOCK takes
    # from here on. It is never lifted by recording the run again.
    derived_block, unvetoed = blocked, red_team
    vetoes = earlier_vetoes
    carried = list(vetoes)
    for position, earlier in enumerate(vetoes):
        # Journaled by a record that was refused afterwards: this is the
        # first record to carry it, so this is where it says what it lowered.
        earlier.setdefault("over", "BLOCK" if position else unvetoed)
    if new_veto and veto_key(new_veto) not in [veto_key(v) for v in vetoes]:
        # What the record would have said without this veto.
        new_veto["over"] = "BLOCK" if vetoes else unvetoed
        vetoes.append(new_veto)
    else:
        new_veto = None
    if vetoes:
        blocked, red_team = True, "BLOCK"
    # The flag used to be dropped here without a word, and a run its own
    # post-run check refused was filed SHIP. The precedence is unchanged. The
    # recorder now names the verdict it kept and the flag it ignored.
    if d_verdict is not None and args.red_team != "n/a":
        print(f"record-run: --red-team {args.red_team} ignored: the summary carries a "
              f"red-team verdict, {d_verdict}, and the flag never overrides a derived one",
              file=sys.stderr)
        if (d_verdict, args.red_team) == ("SHIP", "BLOCK") and not vetoes:
            print("record-run: a check that ran after the run reaches the record with "
                  "--veto <reason> --veto-evidence <file>, or as a prove: node in the graph",
                  file=sys.stderr)
    for v in carried:
        print(f"record-run: the veto filed on {args.run_id} at {cell(v.get('filedAt'), 20)} "
              f"still applies ({cell(v['reason'], 200)}); the run stays BLOCK, and "
              f"recording it again never lifts a veto", file=sys.stderr)
    if new_veto:
        print(f"record-run: veto filed over red-team {new_veto['over']}: the run is recorded "
              f"as BLOCK; evidence sha256 {new_veto['evidence']['sha256']} "
              f"({new_veto['evidence']['bytes']} bytes) kept under .claude/fluxpoint/runs/evidence")
    proof_audit = d_proof if d_proof is not None else args.proof_audit
    if blocked and outcome in ("COMPLETE", "INCOMPLETE", "UNKNOWN"):
        # A campaign does not get to report COMPLETE over a blocking
        # verdict it collected. Halting is the graph's job; refusing to
        # file the run as clean is this script's.
        outcome = "BLOCKED-REDTEAM"
    weakened = d_proof == "WEAKENED"
    if weakened and outcome in ("COMPLETE", "INCOMPLETE", "UNKNOWN"):
        # "Treat WEAKENED as harness-red" was policy; this is the mechanism.
        outcome = "BLOCKED-PROOF"
    elif d_proof == "UNPROVEN" and outcome in ("COMPLETE", "UNKNOWN"):
        # No checker ran. That is the same sentence as a prove: node that
        # cited no attestation: the declared verification did not happen.
        outcome = "INCOMPLETE"

    if d_harness not in (None, 0) and any(
            contracts == "FixCheckV1" and any(isinstance(r.get("packetCheck"), dict)
                and r["packetCheck"].get("exit") != 0 for r in _each((summary.get("results") or {}).get(node)))
            for node, contracts in (summary.get("contracts") or {}).items()):
        if outcome in ("COMPLETE", "UNKNOWN"):
            outcome = "INCOMPLETE"

    # 1a. Irreversible effects were filed into the once-only ledger at step
    # 0, before anything in this script could refuse the record.

    # 1b. Park the waits and raise anything that needs a person. A campaign
    # that parks instead of halting is only an improvement if somebody finds
    # out; otherwise it is a quieter failure than the halt it replaced.
    campaign = summary.get("campaign", "")
    blocked_nodes = [p.get("node") for p in prov if p.get("status") == "BLOCKED"]
    try:
        import inbox as _inbox
        recs = summary.get("recommendations") or {}
        for p in prov:
            if p.get("status") == "BLOCKED":
                # The recommendation is the point of the row. An inbox item
                # that only says "blocked on you" moves the work to a person
                # without moving it forward.
                r = recs.get(p.get("node")) or {}
                detail = p.get("detail") or "waiting on a person"
                if r.get("chosen"):
                    detail = (f"RECOMMENDED: {r['chosen']}\n      WHY: "
                              f"{r.get('rationale', '')}\n      ASK: {detail}")
                    rejected = [o.get("option") for o in (r.get("options") or [])
                                if o.get("option") and o.get("option") != r["chosen"]]
                    if rejected:
                        detail += f"\n      ALSO CONSIDERED: {', '.join(rejected[:3])}"
                _inbox.add(args.root, "blocked", p.get("node"), campaign, detail)
        for f in red_team_followups:
            identity = hashlib.sha256(json.dumps([f.get(k) for k in ("target", "class", "finding")],
                                                 ensure_ascii=True).encode("utf-8")).hexdigest()[:12]
            _inbox.add(args.root, "red-team-followup", f"{f['node']}#{identity}", campaign,
                       f"{f.get('severity')} at {f.get('target')}: {f.get('finding')}\n      REPRODUCE: "
                       f"{f.get('reproduction')}\n      FIX test-first: {f.get('minimal_fix')} (run {args.run_id})")
        if outcome == "CONFIRM-REQUIRED":
            refused = [p.get("node") for p in prov if p.get("status") == "REFUSED"]
            _inbox.add(args.root, "confirm-required", refused[0] if refused else "",
                       campaign,
                       "an irreversible node refused to fire without being named "
                       "in confirm")
        waits = summary.get("waits") or []
        if waits:
            wdir = os.path.join(args.root, ".claude", "fluxpoint", "waits")
            os.makedirs(wdir, exist_ok=True)
            for w in waits:
                rec = dict(w)
                rec["campaign"] = campaign
                # The resume point rides with the wait: a poller that knows
                # the condition cleared but not which run to continue has
                # moved the problem rather than solved it.
                rec["runId"] = args.run_id
                rec.setdefault("lastChecked", 0)
                safe = wait_filename(campaign, w.get('node', ''))
                with open(os.path.join(wdir, safe), "w", encoding="utf-8", newline="\n") as fh:
                    json.dump(rec, fh, indent=2)
    except Exception as e:  # noqa: BLE001
        print(f"record-run: inbox/waits update failed: {e}", file=sys.stderr)

    # 1c. Cross-check every claimed gate exit against the hook-minted log.
    # Warn mode: a mismatch is said loudly and filed, but does not rewrite the
    # outcome yet. The corpus this produces is what earns the enforcing
    # version — a check that starts by failing runs is a check people turn
    # off before it has established what normal looks like.
    attestation = None
    import review_gates as _review_gates
    review_declared = _review_gates.declared(summary)
    try:
        import attest as _attest
        checks, afindings = _attest.verify_claims(args.root, summary)
        for f in afindings:
            print(f"record-run: {f}", file=sys.stderr)
        # A manifest the witness refuses mints no rows, so every citation in
        # this run is unverifiable. For a run that declared prove: nodes that
        # is the declared verification not happening, not a warning to print
        # beside a COMPLETE: a fabricated attestId would otherwise be filed
        # clean.
        if afindings and outcome in ("COMPLETE", "UNKNOWN") and (summary.get("prove") or summary.get("cites") or review_declared):
            outcome = "INCOMPLETE"
            print("record-run: the gate manifest is refused, so no prove: citation in "
                  "this run can be checked — filing it INCOMPLETE", file=sys.stderr)
        if checks:
            tally = {"checked": len(checks)}
            for st in ("ATTESTED", "UNATTESTED", "MISMATCH", "STALE", "SUPERSEDED-RED"):
                n = sum(1 for c in checks if c["status"] == st)
                if n:
                    tally[st.lower()] = n
            fault_ids = {ident for check in checks for ident in check.get('faultEventIds', [])}
            if fault_ids:
                tally['fault_events'] = len(fault_ids)
            # Recorded separately because the two absences mean different
            # things: a claimed red with no row is expected (failures are not
            # attested), a claimed green with no row is not.
            sg = sum(1 for c in checks
                     if c["status"] == "UNATTESTED" and c.get("claimedExit") == 0)
            if sg:
                tally["unattested_claiming_pass"] = sg
            attestation = {"tally": tally, "checks": checks}
            for c in checks:
                stream = sys.stderr if c["status"] in ("MISMATCH", "SUPERSEDED-RED") else sys.stdout
                print(f"record-run: attest [{c['status']}] {c['node']} — {c['detail']}",
                      file=stream)
                if c["status"] in ("MISMATCH", "SUPERSEDED-RED"):
                    import inbox as _ibx
                    _ibx.add(args.root, "attest-mismatch", c["node"], campaign,
                             c["detail"])
            # A node that declared `verify: prove:<gate>` asked to be held to
            # the hook's record. A contradiction there is not a warning: the
            # run's own verification says its exit codes are not what
            # happened, and a campaign does not get to file that as clean.
            # Nodes that merely happen to match a declared gate stay observed
            # rather than enforced — a check that starts by failing runs gets
            # switched off, and that lesson still holds for everyone who did
            # not opt in.
            if any(c.get('declared') and type(c.get('claimedExit')) is int and
                   c['claimedExit'] != 0 for c in checks) and outcome in ('COMPLETE', 'UNKNOWN'):
                outcome = 'INCOMPLETE'
                print('record-run: a declared gate step is red — filing INCOMPLETE', file=sys.stderr)
            tampered = [c for c in checks
                        if c["status"] in ("MISMATCH", "SUPERSEDED-RED") and c.get("declared")]
            unproven = [c for c in checks
                        if c["status"] == "UNATTESTED" and c.get("declared")]
            # A citation that matches its row but not this run — minted
            # before the launch, on another commit, or already backing a
            # node — means the declared verification did not happen here.
            # Filed INCOMPLETE rather than TAMPERED: a lazy citation and a
            # resume launched with a fresh stamp look the same from here,
            # and neither is a clean run.
            stale = [c for c in checks
                     if c["status"] == "STALE" and c.get("declared")]
            if stale and not tampered and outcome in ("COMPLETE", "UNKNOWN"):
                outcome = "INCOMPLETE"
                print(f"record-run: {len(stale)} declared prove: node(s) cite an "
                      f"execution this run did not produce — "
                      + "; ".join(f"{c['node']}: {c['detail']}" for c in stale),
                      file=sys.stderr)
            if tampered:
                outcome = "TAMPERED-EXECUTION"
                print(f"record-run: {len(tampered)} declared prove: node(s) "
                      f"contradict the attest log — filing this run as "
                      f"TAMPERED-EXECUTION", file=sys.stderr)
            # Said whatever else this run is filed as: a STALE citation beside
            # it used to set INCOMPLETE first and silence this — the one
            # absence worth suspecting, hidden behind a lesser one.
            if unproven and not tampered:
                # The verification the graph declared did not happen. That is
                # not tampering — an executor that never routes through the
                # Bash tool leaves no rows — but it is not a clean run either.
                #
                # Absence is not equally suspicious in both directions, and
                # saying so is the only thing the cross-check can do about the
                # measured asymmetry: PostToolUse does not fire when a Bash
                # call fails, so a red gate is never attested. A node claiming
                # a NON-ZERO exit with no row is therefore consistent with a
                # gate that really failed — the log could not have recorded it.
                # A node claiming exit 0 with no row is the shape MISMATCH
                # exists to catch and structurally cannot: the runtime does
                # mint rows for passes, so a claimed pass should have left one.
                silent_green = [c for c in unproven if c.get("claimedExit") == 0]
                if outcome in ("COMPLETE", "UNKNOWN"):
                    outcome = "INCOMPLETE"
                print(f"record-run: {len(unproven)} declared prove: node(s) cited "
                      f"no attestation — the declared verification did not run",
                      file=sys.stderr)
                if silent_green:
                    print(f"record-run: {len(silent_green)} of them claim exit 0 "
                          f"with no row. A pass leaves a row; a failure may not. "
                          f"Treat these as the unverified ones: "
                          + ", ".join(sorted(c["node"] for c in silent_green)),
                          file=sys.stderr)
    except Exception as e:  # noqa: BLE001 - a witness must never eat the record
        print(f"record-run: attestation cross-check failed: {e}", file=sys.stderr)
        if summary.get('prove') or summary.get('cites') or review_declared:
            outcome = 'INCOMPLETE'

    # 1. Durable provenance artifact.
    import replay_memo as _replay
    replay_checked, rejudges, replay_problems = [], [], []
    try:
        validated = None
        if summary.get('memoRecords') or summary.get('callRecords') or summary.get('rejudges'):
            validated = _replay.validate_current(args.root, summary, args.run_id, graph=args.graph)
        replay_checked = _replay.verify_replays(args.root, summary, graph=args.graph,
                                               run_id=args.run_id, validated=validated)
        rejudges = _replay.verify_rejudges(args.root, summary, graph=args.graph,
                                          run_id=args.run_id, validated=validated)
    except (ValueError, OSError, TypeError) as exc:
        replay_problems.append(str(exc))
        outcome = "REFUSED-REPLAY"
        print("record-run: REPLAY-PROVENANCE — " + str(exc), file=sys.stderr)
    native_bindings, native_binding_problems = [], []
    try:
        import native_binding as _native_binding
        native_bindings = _native_binding.verify_fixed(summary, args.run_id)
    except (ValueError, OSError, TypeError, KeyError) as exc:
        native_binding_problems.append(str(exc))
        if outcome in ('COMPLETE', 'UNKNOWN'):
            outcome = 'INCOMPLETE'
        print('record-run: NATIVE-COMMAND-UNBOUND — ' + str(exc), file=sys.stderr)
    repair_checkers, checked, repair_problems = repair_receipts(summary, args.graph, root=args.root)
    repair_journal = None
    if checked:
        try:
            if type(summary.get('repairAssuranceVersion')) is not int or summary.get('repairAssuranceVersion') != 2:
                raise ValueError('repair summary lacks current native assurance version 2')
            import repair_journal as _repair_journal
            repair_journal = _repair_journal.corroborate(summary, args.run_id)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            repair_problems.append('REPAIR-JOURNAL-UNPROVEN: ' + str(exc))
            checked = []
    repair_evidence = None
    if checked:
        try:
            import repair_checks as _repair_checks
            repair_evidence = _repair_checks.retain_evidence(args.root, summary)
        except (ValueError, OSError, TypeError, KeyError) as exc:
            repair_problems.append('REPAIR-EVIDENCE-UNRETAINED: ' + str(exc))
            checked = []
    for issue in repair_problems:
        print("record-run: checked commit refused — " + issue, file=sys.stderr)
    if repair_problems and outcome in ("COMPLETE", "UNKNOWN"):
        outcome = "INCOMPLETE"
    os.makedirs(args.state_dir, exist_ok=True)
    art = os.path.join(args.state_dir, f"{args.run_id}.json")
    repair_followups = [dict(finding, item=review.get('item'), round=review.get('round'), patchSha256=review.get('patchSha256'))
                        for review in summary.get('repairDiffReviews') or [] if isinstance(review, dict)
                        for finding in review.get('followups') or [] if isinstance(finding, dict)]
    artifact_data = {
                "runId": args.run_id,
                "when": ts,
                # To the second: `when` keeps the Evidence row's minute for
                # every reader that parses it, and this is what orders a run
                # against a decision recorded in the same minute.
                "recordedAt": datetime.datetime.now(datetime.timezone.utc).strftime(
                    "%Y-%m-%d %H:%M:%S"),
                "executor": args.executor,
                "graph": os.path.relpath(os.path.realpath(args.graph), args.root).replace(os.sep, "/"),
                "checked": checked,
                "repairCheckers": repair_checkers,
                "repairAssuranceVersion": 2,
                "repairCheckProblems": repair_problems,
                "nativeCommandBindings": native_bindings,
                "nativeCommandBindingProblems": native_binding_problems,
                "repairJournal": repair_journal,
                "repairEvidence": repair_evidence,
                "repairFollowups": repair_followups,
                "replayChecked": replay_checked,
                "rejudges": rejudges,
                "replayProblems": replay_problems,
                "outcome": outcome,
                "nodesOk": ok,
                "nodesDead": dead,
                "nodesSkipped": skipped,
                "findings": findings,
                "harnessExit": harness,
                "harness": harness_identity,
                "specificationCoverage": specification_coverage,
                "recordingUnpinnedAllowances": args.unpinned_ok,
                "redTeam": red_team,
                "redTeamCoverage": red_team_coverage,
                "redTeamFollowups": red_team_followups,
                "proofAudit": proof_audit,
                "attestation": attestation,
                "summary": summary,
            }
    if vetoes:
        # Beside redTeam, so a reader sees what the run derived and that a
        # veto, with its reason and evidence, is why the record says BLOCK.
        artifact_data["redTeamDerived"] = d_verdict
        artifact_data["vetoes"] = vetoes
    try:
        import run_artifacts as _attempts
        art, _artifact_sha256 = _attempts.write(args.root, args.run_id, artifact_data)
    except (OSError, ValueError) as exc:
        print(f'record-run: immutable artifact publication failed: {exc}', file=sys.stderr)
        return 1

    if replay_problems:
        print(f"record-run: {art}; artifact retained, Evidence row refused", file=sys.stderr)
        return 2

    # 1d. Lessons, filed from the run's own summary. Written after the run
    # artifact exists on purpose: memory.py refuses provenance that points at
    # no recorded run, which is the check that stops a fabricated summary
    # from planting durable knowledge.
    lessons = None
    try:
        import memory as _memory
        _memory.retain_run(args.root, args.run_id, art)
        written, mfindings = _memory.append_from_summary(
            args.root, summary, args.run_id, args.state_dir)
        for f in mfindings:
            print(f"record-run: memory {f}", file=sys.stderr)
        if written:
            killed = sum(1 for r in written if r["status"] == "killed")
            lessons = {"filed": len(written), "killed": killed}
            print(f"record-run: filed {len(written)} lesson(s), {killed} killed")
    except (Exception, SystemExit) as e:  # noqa: BLE001 - never lose the Evidence row over this
        print(f"record-run: lesson filing failed: {e}", file=sys.stderr)

    # 1e. The recall index, refreshed after the lessons landed so the next
    # session's SessionStart section and the next campaign's seedmap rank
    # over what this run just filed. The index is a rebuildable projection
    # — a failure here costs recall freshness, never the Evidence row, and
    # the store stays the only truth. Dense backfill runs only when a key
    # is present; FPL_MEMORY_INDEX=0 / FPL_MEMORY_EMBED=0 opt out.
    recall_stats = None
    if os.environ.get("FPL_MEMORY_INDEX", "1") != "0":
        try:
            import recall as _recall
            recall_stats = _recall.refresh(
                args.root,
                embed=os.environ.get("FPL_MEMORY_EMBED", "1") != "0")
            print(f"record-run: recall index refreshed — "
                  f"{recall_stats['docs']} doc(s), dense "
                  f"{recall_stats['provider']}"
                  + (f", {recall_stats['pending']} pending"
                     if recall_stats.get("pending") else ""))
        except Exception as e:  # noqa: BLE001 - never lose the Evidence row over this
            print(f"record-run: recall index refresh failed: {e}",
                  file=sys.stderr)

    # 2. Evidence row, appended under whichever table header the file carries.
    claim = f"graph run: {ok} node(s) OK, {dead} dead, {findings} produced item(s)"
    if incoherent:
        claim += ("; red-team findings or coverage contradict its verdict (" + "; ".join(incoherent[:2])
                  + ") — filed as BLOCK")
    elif derived_block:
        claim += "; red-team returned BLOCK — not shippable"
    if vetoes:
        if unvetoed == "BLOCK":
            claim += "; post-run veto filed, red-team already BLOCK"
        elif d_verdict is None:
            claim += "; post-run veto filed BLOCK, the run carries no red-team verdict"
        else:
            claim += f"; post-run veto lowered red-team {unvetoed} to BLOCK"
        for v in vetoes:
            claim += f"; veto {cell(v.get('filedAt'), 20)}: {cell(v['reason'], 200)}"
    if weakened:
        claim += ("; proof-audit returned WEAKENED — verification got weaker while "
                  "the checker stayed green")
    elif d_proof == "UNPROVEN":
        claim += "; proof-audit UNPROVEN — no checker ran, static review only"
    elif d_proof == "SOUND" and not proof_surface:
        claim += ("; proof-audit SOUND over an EMPTY surface — vacuous, treat the "
                  "proofs as unreviewed")
    if blocked_nodes:
        claim += (f"; {len(blocked_nodes)} node(s) BLOCKED on a person "
                  f"({', '.join(blocked_nodes[:3])})")
    if skipped:
        claim += f"; {skipped} SKIPPED on budget — coverage incomplete"
    for rec in red_team_coverage:
        cov = rec.get("coverage")
        if not isinstance(cov, dict):
            claim += f"; red-team {cell(rec['node'], 60)} coverage missing"
            continue
        ranges = cov.get("subject") or []
        if isinstance(ranges, list) and all(isinstance(item, dict) for item in ranges):
            files = sum(item.get("files", 0) for item in ranges if type(item.get("files")) is int)
            claim += (f"; red-team {cell(rec['node'], 60)}: {len(ranges)} repo range(s), "
                      f"{files} files, {cell(cov.get('attackers'), 20)} attacker(s), "
                      f"{len(cov['lenses']) if isinstance(cov.get('lenses'), list) else 0} lens(es), "
                      + ("SAMPLED" if cov.get("sampled") is True else
                         "sampling unknown" if type(cov.get("sampled")) is not bool else "full declared scope"))
    seeded = summary.get("memorySeeded") or {}
    if seeded or lessons:
        total_seeded = sum(v for v in seeded.values() if isinstance(v, int))
        # A sweep standing on prior ground and one starting cold produce the
        # same finding count, so the row has to say which this was.
        parts = [f"seeded {total_seeded} prior key(s)"] if seeded else []
        if lessons:
            parts.append(f"filed {lessons['filed']} lesson(s), "
                         f"{lessons['killed']} killed")
        # The ranking universe is named so keyed and keyless teammates
        # producing different seed orders stay attributable from the row.
        if recall_stats:
            parts.append(f"recall: {recall_stats['provider']}")
        claim += "; memory: " + ", ".join(parts)
    imported = summary.get("decisionsImported") or {}
    if native_bindings:
        claim += '; NATIVE-COMMAND-BOUND ' + ', '.join(row['node'] for row in native_bindings)
    if native_binding_problems:
        claim += '; NATIVE-COMMAND-UNBOUND'
    if replay_checked:
        memo_nodes = [r['node'] for r in replay_checked if r.get('kind') != 'ledger']
        ledger_nodes = [r['node'] for r in replay_checked if r.get('kind') == 'ledger']
        if memo_nodes:
            claim += '; REPLAYED-MEMO ' + ', '.join(memo_nodes)
        if ledger_nodes:
            claim += '; LEDGER-RESTORED ' + ', '.join(ledger_nodes)
    for rejudge in rejudges:
        detail = json.dumps({k: rejudge.get(k, "") for k in ("gate", "nonce", "reason", "note")}, ensure_ascii=False)
        claim += "; REJUDGED " + detail.replace("|", "&#124;")
    if imported:
        claim += ("; honors " + ", ".join(
            f"{d}@{imported[d]}" for d in sorted(imported)[:2]))
        if len(imported) > 2:
            claim += f" +{len(imported) - 2} more imported decision(s)"
    for p in partial:
        claim += f"; {p.get('node')} INCOMPLETE — {p.get('detail') or 'did not run to exhaustion'}"
    if attestation:
        t = attestation["tally"]
        # Each category said on its own: one does not excuse another.
        if t.get("mismatch"):
            claim += (f"; {t['mismatch']} gate claim(s) CONTRADICT the attested "
                      f"execution log — the exit codes are not trustworthy")
        if t.get('superseded-red'):
            claim += f"; {t['superseded-red']} green gate claim(s) leave earlier red attempts unsettled"
        if t.get('fault_events'):
            claim += f"; {t['fault_events']} verified host crash event(s) retained"
        if t.get("stale"):
            claim += (f"; {t['stale']} gate claim(s) STALE — they cite executions "
                      f"from before this run, another commit, or another node")
        if t.get("unattested"):
            claim += (f"; {t['unattested']} gate claim(s) UNATTESTED — self-reported "
                      f"exit code(s), no hook-minted record"
                      + (f", {t['unattested_claiming_pass']} of them claiming a pass"
                         if t.get("unattested_claiming_pass") else ""))
    if d_proof == "NOT-APPLICABLE":
        proof_cell = "n/a (no proof surface)"
    elif d_proof in ("SOUND", "WEAKENED"):
        proof_cell = f"{d_proof} ({proof_surface} surface item(s))"
    else:
        proof_cell = proof_audit
    proof = (f"harness exit {harness}; red-team {red_team}; proof-audit {proof_cell}; "
             f"executor {args.executor}")
    for v in vetoes:
        proof += (f"; veto evidence sha256 {v['evidence']['sha256']} "
                  f"({v['evidence']['bytes']} bytes)")
    if specification_coverage and specification_coverage['references'] == 'uncovered-legacy':
        proof += '; LEGACY reference files not covered: ' + ', '.join(cell(p, 500) for p in specification_coverage['paths'])
    if repair_followups:
        proof += f'; repair followups {len(repair_followups)} (retained in artifact)'
    if red_team_followups:
        proof += f"; {len(red_team_followups)} red-team follow-up(s) filed to the inbox"
    if harness_identity:
        proof += f"; harness sha256 {harness_identity['sha256']}"
        if harness_identity['changedPaths']:
            proof += "; harness differs from lock: " + ", ".join(cell(p, 500) for p in harness_identity['changedPaths'])
    if attestation:
        att = attestation["tally"]
        proof += ("; attestation " + ", ".join(
            f"{k} {v}" for k, v in sorted(att.items()) if k != "checked"))
    row = f"| {ts} | {args.run_id} | {outcome} | {claim} | {proof} |"
    legacy_row = (
        f"| {ts} | {args.run_id} | {outcome} | {ok}/{dead} | {findings} "
        f"| {harness}"
        + (f"; sha256 {harness_identity['sha256']}; changed: "
           + (", ".join(cell(p, 500) for p in harness_identity['changedPaths']) or "none")
           if harness_identity else "")
        + f" | {red_team} |"
    )

    from workfile_lock import workfile_lock
    row_appended = False
    with workfile_lock(evidence_file):
        # 2a. Decisions, spliced under their own header when the file has one.
        drows = decision_rows(summary, ts)
        if drows and os.path.exists(evidence_file):
            text = open(evidence_file, encoding="utf-8").read()
            if DEC_HDR in text:
                text, n = re.subn(
                    re.escape(DEC_HDR) + r"\n\|[-| ]+\|\n",
                    lambda m: m.group(0) + "\n".join(drows) + "\n", text, count=1)
                if n:
                    open(evidence_file, "w", encoding="utf-8", newline="\n").write(text)
                    for d in drows:
                        print(d)
            else:
                print(f"record-run: {len(drows)} decision(s) recorded in the run "
                      f"artifact, but {evidence_file} has no Decisions table to append "
                      f"to — add one so a frozen choice outlives this run",
                      file=sys.stderr)

        if os.path.exists(evidence_file):
            from evidence_table import append as append_evidence
            text = open(evidence_file, encoding="utf-8").read()
            text, status, used_header = append_evidence(text, {ROW_HDR: row, LEGACY_HDR: legacy_row})
            if status == "ok":
                open(evidence_file, "w", encoding="utf-8", newline="\n").write(text)
                row = row if used_header == ROW_HDR else legacy_row
                row_appended = True
            else:
                why = "no recognized Evidence header" if status == "no-header" else "no separator beneath its Evidence header"
                print(f"record-run: {evidence_file} has {why}; artifact written but row NOT appended. "
                      f"Add {ROW_HDR} and a separator outside code fences, or pass --evidence WORK.md", file=sys.stderr)
        else:
            print(f"record-run: Evidence file {evidence_file} does not exist; artifact "
                  f"written but row NOT appended. Add {ROW_HDR} and its separator, "
                  f"or pass --evidence WORK.md", file=sys.stderr)
    print(f"record-run: {art}")
    if row_appended:
        print(row)
    return 0 if row_appended else 3


if __name__ == "__main__":
    sys.exit(main())
