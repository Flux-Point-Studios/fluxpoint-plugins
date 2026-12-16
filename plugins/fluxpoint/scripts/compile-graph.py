#!/usr/bin/env python3
"""Compile a WORK.md declarative IR block into a Claude Code Workflow script.

The graph-ir block in WORK.md is the single source of truth. This compiler
is deterministic and has
no model in the loop, which is the point: the spec cannot drift from the
script, because the script is generated from the spec.

Usage:
  compile-graph.py WORK.md -o .claude/workflows/campaign.graph.js
  compile-graph.py WORK.md --check       # validate only, emit nothing

Exit 0 = green. Any invariant violation exits 1 with the findings on stderr.
Standard library only; no third-party dependencies.
"""
import argparse
import json
import math
import os
import re
import sys

IR_FENCE = re.compile(r"```json\s+graph-ir\s*\n(.*?)\n```", re.S)
# 'harness' is deliberately absent: it was accepted, priced into the budget,
# and emitted nothing. Verifying that something is green is what
# mutates + independent already does, properly. See validate().
TIER = re.compile(r"^(schema-only|skeptic:(\d+)|panel:(\d+)|prove:([a-z][a-z0-9-]*)|judges:(\d+))$")
GATES = ".fluxpoint-gates.json"
HALT = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(==|!=|>=|<=|>|<)\s*(-?\d+|'[^']*'|null)\s*$")
# Hyphens are in the class because decision ids are kebab-case by rule, so
# {{decisions.vault-window}} has to be a token the substituter can see. An
# unrecognised root is a compile error either way, so widening this cannot
# turn a literal into a silent expression.
SUBST = re.compile(r"\{\{\s*([A-Za-z0-9_.\-\[\]]+)\s*\}\}")
IDENT = re.compile(r"^[a-z][a-z0-9-]*$")

# Every key the IR may carry, by level. An unknown key is a compile error
# rather than a no-op, because the failure this closes is a field that looks
# honored and is silently inert — a misspelled `verifyOver` used to disable
# verification while the spec still claimed it. tests/emission-test.py holds
# these registries to the second half of the promise: every field listed here
# must demonstrably change what the compiler produces.
IR_FIELDS = {
    "version", "name", "campaign", "budget", "defaults", "roles", "lists",
    "nodes", "requiredArgs", "argDefaults", "imports", "treeGuard", "authorizedBy", "specificationContext",
}
NODE_FIELDS = {
    "id", "phase", "prompt", "contract", "role", "effort", "model", "agentType",
    "foreach", "after", "mutates", "independent", "verifies", "verify",
    "verifyOver", "expectItems", "haltWhen", "haltReason", "onRed", "isolation",
    "repeat", "irreversible", "actor", "release", "wake", "decides", "honors",
    "memory", "reduce", "lane", "pushes", "repository", "branch", "replay", "fresh", "cites", "probe",
    "sameShaAs", "resume", "blockAbove",
}
# The two failure policies. Anything else used to fall back to a default
# silently — a misspelled 'Halt' weakened the declared policy in the
# permissive direction, which is the exact failure closed registries kill.
ON_RED = {"halt", "drop+log"}
# isolation modes. True and 'worktree' are the runtime's worktree (the
# compiler emits the literal and the runtime picks the base — see the
# graph-engineering skill for what that does NOT promise). 'measure' is a
# frozen `git archive HEAD` snapshot the node creates itself in the shared
# cwd, so a fan-out of measuring nodes stops being a function of what every
# sibling is doing — and the base is the campaign's by construction.
ISOLATION = {True, "worktree", "measure"}
ACTORS = {"agent", "human", "third-party"}
RELEASE_FIELDS = {"instructions", "proofContract", "whyNotAgent"}
WAKE_FIELDS = {"check", "everyMinutes", "deadline"}
REPEAT_FIELDS = {"untilDryRounds", "maxRounds", "dedupeBy", "until", "integrate", "classBy", "reframeAfter", "severityFloor", "subsetAttempts"}
# A reduce node is deterministic code between agents: dedupe, rank, cut.
# Use models for ambiguity and code for plumbing — a synthesis node that
# receives every raw fan-out item pays a reasoning model to do a Set's job.
REDUCE_FIELDS = {"from", "over", "dedupeBy", "sortBy", "order", "topK"}
MEMORY_FIELDS = {"seed", "emit", "key", "priors", "classBy"}
BUDGET_FIELDS = {"maxNodes", "verifyFloorTokens", "nodeFloorTokens",
                 "maxEstimatedTokens", "cacheTtl", "repairContextBytes"}
ROLE_FIELDS = {"agentType", "effort", "model"}
DEFAULTS_FIELDS = {"effort", "model"}
# The prompt-cache time-to-live the graph is written for. The runtime sets
# it per session, never per agent call, so the IR can only declare what it
# needs and price accordingly: under the default five minutes a parent that
# blocks on a fan-out or a park outlives its own cache, so every hop is
# priced as a cold prefill; under an hour, consecutive calls at the same
# (model, effort) share a warm prefix.
CACHE_TTLS = {"5m": 300, "1h": 3600}
DEFAULT_CACHE_TTL = "5m"
WORKFLOW_SCRIPT_LIMIT = 524288
SCRIPT_HEADROOM_MARGIN = 16384

# ---------------------------------------------------------------- cost model
# STATED ASSUMPTIONS, not measurements. `budget.maxNodes` counts agent calls,
# and spend is dominated by two things a call count cannot see: whether the
# prefix was a cache read or a cold prefill, and how much the model
# deliberated. These constants turn a plan into an estimate in cold-input-
# token equivalents, so an effort bump or a broken cache shows up at design
# time as a number the ceiling can refuse. Every one of them is a guess
# stated in one place; `metrics.py` folds `estimate` against the runtime's
# own `spent` per run, which is how the guesses get corrected.
PREFIX_TOKENS = 12000          # the shared prefix every spawned agent re-reads
CACHED_PREFIX_FRACTION = 0.1   # a cache read costs about a tenth of a prefill
WORK_TOKENS = 15000            # a medium-effort call's own reading and output
SENTINEL_WORK_TOKENS = 1500    # a tree sentinel runs two git commands and returns
EFFORT_MULT = {"low": 0.5, "medium": 1.0, "high": 1.8, "xhigh": 2.5, "max": 3.5}
# Price weight by model family, matched on a substring of the model id;
# anything unmatched is the session's default model at weight 1.
MODEL_MULT = (("haiku", 0.25), ("sonnet", 0.5))
# The text a node's author writes is priced on the packet's basis: one token
# per UTF-8 byte, deliberately conservative. The constants above never read
# a prompt, so a graph under repair could gain kilobytes of prompt per audit
# round while its estimate — and the ceiling set from it — stayed byte-
# identical. Only author-controlled text is priced here; the fixed harness
# wording each call carries is what PREFIX_TOKENS already stands for.
PROMPT_TOKENS_PER_BYTE = 1
REPAIR_CONTEXT_BYTES = 32768  # enforced UTF-8 ceiling for each dynamic repair value
# Expansions whose size is only known at run time. They are named in the
# estimate's assumptions rather than guessed, so a reader knows which part
# of a prompt the number cannot see.
UNPRICED_EXPANSIONS = ("prev", "lastCheck", "decisions", "seen", "winner")
# Tokens whose value differs between calls of ONE node. The prompt cache is
# prefix-keyed, so a fan-out's workers share the text before the first of
# these and nothing after it.
VARYING_ROOTS = {"item", "i", "seen", "prev", "lastCheck"}
LONG_PREAMBLE = (
    "LONG COMMANDS — a command that may run past 600 seconds must use the fluxpoint plugin's "
    'scripts/py.sh longrun.py start --log <file> -- <command> <args>, or attest.py --run <gate> --detach '
    'for a declared gate. Await it in the foreground with longrun.py await <token> or attest.py --await '
    '<token>. Each await is bounded to 570 seconds; on exit 3 call await again in a fresh foreground tool '
    'call. Exit 0 means completed or a requested log line matched, never proof of a passing command: '
    'inspect its recorded exit/status and keep awaiting after a log match while it is RUNNING. Never end '
    "your turn while the command is running: ending the turn is this node's answer, not a way to wait. "
    'Cancel with longrun.py cancel <token> or attest.py --cancel <token>; never wrap a suite in timeout '
    'or leave a polling/sleep process behind. Preserve the token and log path when resuming.\n\n')

SPEC_PREAMBLE = ("Implement and verify this locked requirement packet. Defaulted decisions are model choices, "
                 "not user authorization. Do not edit the packet, lock or proof baseline to pass a check. "
                 "Do not weaken check commands or harness files; use the documented harness-only re-lock path "
                 "when wiring changes without changing requirements. "
                 "If a requirement is wrong, return the counterexample and propose anchored file edits "
                 "as SliceV1.packetEdits for a reviewed spec revision; never apply or re-lock them.\n"
                 "For a BLOCKING repair, FIRST read the repair note's touches and changesBehaviourOf arrays, "
                 "run specification.py --graph <this graph> --touches <declared paths> (when nonempty) and "
                 "--reach <changed production paths/modules> (when nonempty), then probe all reached locked checks "
                 "on a minimal scratch change before other work. A declared path conflict requires a recorded "
                 "operator ruling and packet revision before dispatch; never treat exit 0 as edit permission. "
                 "If a reached check goes red, stop immediately and return SliceV1.packetConflict with checks, "
                 "failing pytest node ids in nodes and a concrete counterexample, plus proposed packetEdits. "
                 "A conflict only blocks; it never permits skipping or weakening a gate. Static reach narrows "
                 "only this early probe; all packet checks still run at the gate.\n")


class GraphError(Exception):
    pass


def audit_probed(n):
    """Whether graph-audit.js gives this node an isolated command probe."""
    return n.get("isolation") != "measure" and (n.get("isolation") in (True, "worktree") or n.get("mutates") is True)


def _unknown(where, obj, allowed):
    """Findings for keys that are not part of the IR at this level."""
    if not isinstance(obj, dict):
        return []
    return [
        f"{where}: unknown field '{k}' — not part of the IR, so it would be "
        f"silently ignored (known: {', '.join(sorted(allowed))})"
        for k in sorted(set(obj) - allowed)
    ]


# ---------------------------------------------------------------- extraction
def extract_ir(md_text):
    blocks = IR_FENCE.findall(md_text)
    if not blocks:
        raise GraphError(
            "no IR block found — the work file needs one ```json graph-ir fenced block"
        )
    if len(blocks) > 1:
        raise GraphError(f"{len(blocks)} IR blocks found; exactly one is allowed")
    try:
        return json.loads(blocks[0])
    except json.JSONDecodeError as e:
        raise GraphError(f"IR block is not valid JSON: {e}")


def load_contracts(contracts_dir, snapshots=None, root="."):
    """{$id: schema} for a directory. Two files claiming one $id is an error:
    which one binds used to depend on the loader — the compiler kept the
    last in sorted order, release.py the first — so a park could be released
    on a proof the compiled contract refuses."""
    out, where = {}, {}
    if not os.path.isdir(contracts_dir):
        return out
    for fn in sorted(os.listdir(contracts_dir)):
        if fn.endswith(".schema.json"):
            if snapshots is None:
                with open(os.path.join(contracts_dir, fn), encoding="utf-8") as fh:
                    schema = json.load(fh)
            else:
                import specification
                schema = json.loads(specification.file_snapshot(root, os.path.join(contracts_dir, fn), snapshots).decode("utf-8"))
            cid = schema.get("$id", fn.split(".")[0])
            if cid in where:
                raise GraphError(f"{contracts_dir}: {where[cid]} and {fn} both declare "
                                 f"$id {cid} — one contract name, one file")
            where[cid] = fn
            out[cid] = schema
    return out


def resolve_contracts(shipped_dir, header=None, explicit=None, root=".", snapshots=None):
    """(contracts, description) for one compile.

    `--contracts` replaces the set wholesale, as it always has. A graph
    file's `CONTRACTS:` header OVERLAYS the shipped set instead: a repo
    keeps the contracts the plugin does not ship, and any stricter copies,
    in a directory of its own, and everything else — the sentinel's
    TreeCheckV1, the refuters' VerdictV1 — still resolves. A header naming
    a directory that is not there is an error, never a quiet fallback to
    the shipped set: that fallback is exactly the page of false findings
    the header exists to prevent.
    """
    if explicit:
        return load_contracts(explicit), explicit
    shipped = load_contracts(shipped_dir)
    if not header:
        return shipped, "shipped"
    import specification
    rel = str(specification.in_repo(header, "CONTRACTS:"))
    local_dir = os.path.join(root or ".", rel)
    local = load_contracts(local_dir, snapshots=snapshots, root=root)
    if not local:
        raise GraphError(
            f"CONTRACTS: {header} names no directory of *.schema.json contracts "
            f"under {root or '.'} — the header is honored, so a missing set is an "
            f"error rather than a silent fallback to the shipped contracts")
    replaced = sorted(set(local) & set(shipped))
    missing = [cid + '.' + prop for cid in replaced
               for prop in sorted(set(shipped[cid].get('properties', {})) - set(local[cid].get('properties', {})))]
    merged = dict(shipped)
    merged.update(local)
    desc = (f"shipped + {header} ({len(local) - len(replaced)} added"
            + (f", {len(replaced)} overriding: {', '.join(replaced)}" if replaced else "")
            + ")")
    if missing:
        desc += '; repository copies omit shipped properties: ' + ', '.join(missing)
    return merged, desc


RUNS_DIR = os.path.join(".claude", "fluxpoint", "runs")


def _decision_in(artifact, did):
    """The DecisionV1 record for `did` in one run artifact, or None.

    Mirrors record-run.py's filing order: the campaign's own decisions map
    first, then a node whose declared contract is DecisionV1 and whose id is
    the decision id — the same fallback that files a record produced
    without `decides`.
    """
    summary = artifact.get("summary") or {}
    # A decision this run IMPORTED rides in its decisions map as provenance
    # (record-run.py's decision_rows skips it for the same reason). Read as
    # a fresh ruling it was dated by this run and could hide a newer one
    # recorded while the run was parked.
    if did in (summary.get("decisionsImported") or {}):
        return None
    rec = (summary.get("decisions") or {}).get(did)
    if isinstance(rec, dict):
        return rec
    rec = (summary.get("results") or {}).get(did)
    if (summary.get("contracts") or {}).get(did) == "DecisionV1" and isinstance(rec, dict):
        return rec
    return None


def _order_key(when):
    """decision.py's order_key: both sources as 'YYYY-MM-DD HH:MM:SS'.

    A run artifact carries `recordedAt` to the second (a minute-only `when`
    before 1.43) and a stored decision carries seconds; compared as raw
    text, the longer string won every same-minute tie whatever happened
    first, and 'latest' froze the older choice.
    """
    s = str(when or "").replace("T", " ").rstrip("Z").strip()
    return s + ":00" if len(s) == 16 else s


def resolve_imports(ir, contracts, runs_dir, store=None):
    """Resolve the IR's imports from recorded runs and the decision store.

    Returns ({decisionId: {"record": ..., "runId": ...}}, findings).

    This resolution used to be a step the orchestrating agent performed by
    hand while the compiled graph checked only that *some* record arrived —
    which left the most-protected artifact class (frozen decisions) with the
    least-protected loading path: a fabricated or stale map satisfied the
    launch throw. Resolving here and embedding the record means no
    hand-assembled map exists for a launch to trust, and a missing decision
    fails the compile, which is earlier and louder than failing the launch.

    A malformed run artifact is a hard finding, never skipped: what
    'latest' names must not depend on which artifacts happened to parse.

    `store` is decision.py's `decisions.jsonl`. Operator rulings are made in
    chat, not by a graph node, so they never reach a run artifact; without
    the store they could not bind a later campaign at all. 'latest' spans
    both sources, and a store record is addressed by its recordId.
    """
    imports = ir.get("imports") or {}
    if not imports:
        return {}, []
    f = []
    resolved = {}
    required = (contracts.get("DecisionV1") or {}).get("required") or []
    arts = []  # (when, runId, artifact) — runId from the filename, which is
    # how a run is addressed; an artifact cannot rename itself via its body.
    if os.path.isdir(runs_dir):
        for fn in sorted(os.listdir(runs_dir)):
            if not fn.endswith(".json"):
                continue
            p = os.path.join(runs_dir, fn)
            try:
                with open(p, encoding="utf-8") as fh:
                    art = json.load(fh)
            except (OSError, json.JSONDecodeError) as e:
                f.append(
                    f"imports: {p} is not readable JSON ({e}) — restore or "
                    f"remove the artifact; a malformed run cannot be skipped, "
                    f"because what 'latest' names must not depend on which "
                    f"artifacts happened to parse")
                continue
            if not isinstance(art, dict):
                f.append(f"imports: {p} is not a run artifact (not an object)")
                continue
            arts.append((_order_key(art.get("recordedAt") or art.get("when")),
                         fn[: -len(".json")], art))
    kept = []  # (when, recordId, decisionId, record)
    if store and os.path.exists(store):
        with open(store, encoding="utf-8") as fh:
            for i, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError as e:
                    f.append(f"imports: {store}:{i} is not valid JSON ({e}) — a "
                             f"malformed decision record cannot be skipped")
                    continue
                if isinstance(r, dict) and isinstance(r.get("record"), dict):
                    kept.append((_order_key(r.get("when")), str(r.get("recordId") or ""),
                                 r.get("id"), r["record"], i))
    for did in sorted(imports):
        ref = imports[did]
        if ref == "latest":
            # (when, order, source, record): ties in time go to the store
            # record appended last, then to the run id, never to chance.
            hits = []
            for when, rid, art in arts:
                rec = _decision_in(art, did)
                if rec is not None:
                    hits.append((when, (0, 0), rid, rec))
            hits += [(when, (1, i), rid, rec) for when, rid, kid, rec, i in kept if kid == did]
            if not hits:
                f.append(
                    f"imports.{did}: no recorded run in {runs_dir} carries this "
                    f"decision, and decision.py has recorded none — the campaign "
                    f"or the ruling that decides it has to come first; never "
                    f"hand-write a run artifact to get past this")
                continue
            when, _, rid, rec = max(hits, key=lambda h: (h[0], h[1], h[2]))
        elif str(ref).startswith("dec_"):
            hit = next(((when, rid, rec) for when, rid, kid, rec, _ in kept
                        if rid == ref and kid == did), None)
            if hit is None:
                f.append(f"imports.{did}: record '{ref}' not found in {store or 'the decision store'}")
                continue
            when, rid, rec = hit
        else:
            art = next((a for _, rid, a in arts if rid == ref), None)
            if art is None:
                f.append(f"imports.{did}: run '{ref}' not found in {runs_dir}")
                continue
            rid, rec = ref, _decision_in(art, did)
            when = _order_key(art.get("recordedAt") or art.get("when"))
            if rec is None:
                f.append(f"imports.{did}: run '{ref}' does not carry this decision")
                continue
        missing = [k for k in required if k not in rec]
        if missing:
            f.append(
                f"imports.{did}: the record in run '{rid}' is missing required "
                f"DecisionV1 field(s) {missing} — a hand-edited artifact does "
                f"not count as a decision")
            continue
        # The schema's floors, checked the way `decision.py --record` checks
        # them: a record with every field name but `question: 1`, no options
        # or string booleans would otherwise freeze into the next campaign.
        # Preserve legacy schema-only records whose chosen field is prose.
        # Compiler-built council records advertise their strict exact-key
        # rule, and imports must retain that rule instead of weakening it.
        bad = _sibling("decision").validate(rec, contracts.get("DecisionV1") or {},
                                            choice_among_options=isinstance(rec.get("council"), dict) and rec["council"].get("kind") == "judges")
        if bad:
            f.append(f"imports.{did}: the record in '{rid}' is not a valid DecisionV1 "
                     f"({bad[0]}) — a corrupted or hand-edited record does not count "
                     f"as a decision")
            continue
        if ir.get("authorizedBy") == did and not when:
            f.append(f"imports.{did}: authorization record '{rid}' has no recorded timestamp")
            continue
        resolved[did] = {"record": rec, "runId": rid, "recordId": rid, "when": when}
    return resolved, f


# ---------------------------------------------------------------- validation
AGENT_FM = re.compile(r"\A---\s*\n(.*?)\n---", re.S)


def _fm_value(block, key):
    """One scalar out of a frontmatter block. Not YAML -- these files carry a
    handful of flat `key: value` lines, and a parser dependency for that would
    be a heavier promise than the data."""
    m = re.search(rf"^{re.escape(key)}:\s*(.+?)\s*$", block, re.M)
    if not m:
        return None
    v = m.group(1).strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    return v or None


def load_agents(root="."):
    """Agents this compiler can SEE, name -> {"contract": str|None, "from": str}.

    Deliberately partial. Agents also resolve from every installed plugin and
    from the runtime's built-in types, so this set is a lower bound and a name
    missing from it proves nothing -- which is exactly why an unresolvable
    agentType is a warning and never a rejection. What it can prove is the
    opposite: that a name DOES resolve, to an agent whose declared contract
    contradicts the node's.
    """
    out = {}
    here = os.path.dirname(os.path.abspath(__file__))
    plugin_dir = os.path.dirname(here)
    # From the manifest, never from the directory name. A real install lives at
    # ~/.claude/plugins/cache/fluxpoint/fluxpoint/<VERSION>/, so basename() is
    # the VERSION — and every agent got qualified as "1.27.0:graph-auditor",
    # leaving `fluxpoint:graph-auditor` resolving to nothing. The rejection this
    # loader exists to enable then never fired anywhere the plugin is installed,
    # while passing in this repo, where the basename happens to be the name.
    plugin_name = os.path.basename(plugin_dir)
    try:
        with open(os.path.join(plugin_dir, ".claude-plugin", "plugin.json"),
                  encoding="utf-8") as fh:
            plugin_name = json.load(fh).get("name") or plugin_name
    except (OSError, ValueError):
        pass
    roots = [
        (os.path.join(plugin_dir, "agents"), plugin_name),
        (os.path.join(root, ".claude", "agents"), None),
        (os.path.join(os.path.expanduser("~"), ".claude", "agents"), None),
    ]
    for d, ns in roots:
        if not os.path.isdir(d):
            continue
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".md"):
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as fh:
                    head = fh.read(4096)
            except OSError:
                continue
            m = AGENT_FM.match(head)
            if not m:
                continue
            block = m.group(1)
            name = _fm_value(block, "name") or fn[:-3]
            rec = {"contract": _fm_value(block, "contract"),
                   "from": os.path.join(d, fn)}
            out.setdefault(name, rec)
            if ns:
                # Plugin agents are addressable either way.
                out.setdefault(f"{ns}:{name}", rec)
    return out


class GateSet(set):
    """Declared gate names, carrying what the witness says of the manifest."""
    findings = ()


def _sibling(name):
    """A script of this directory as a module (attest.py for its manifest
    rules), loaded by path so the compiler needs no sys.path of its own."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    spec = importlib.util.spec_from_file_location("_fpl_" + name.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_STORE_LAYOUT = []


def _store_layout(load=_sibling):
    """run_artifacts, for where a run's records are and how its campaign is read.

    Loaded once, by the loader this module was defined with. A caller that
    stands in for the reader of one artifact, as the plan's tests do, does
    not stand in for the layout of a store.
    """
    if not _STORE_LAYOUT:
        _STORE_LAYOUT.append(load("run_artifacts"))
    return _STORE_LAYOUT[0]


def load_gates(root):
    """Declared gate names, or None when the repo declares no manifest.

    `ci` is among them when the manifest has a `ci` section: the forge's
    own commit statuses, which attest.py --ci mints a row for. It is the
    one gate no node can run inside a tool call, and the least forgeable
    evidence a merge has.

    The manifest is judged by attest.py's own rules, and its findings ride
    along (`.findings`): a manifest the witness refuses mints no row, so a
    prove: node compiled against it could only ever cite a fabrication —
    and used to compile clean.
    """
    p = os.path.join(root or ".", GATES)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        out = GateSet()
        out.findings = (f"{GATES} is not readable JSON ({e})",)
        return out
    gates = doc.get("gates") if isinstance(doc, dict) else None
    out = GateSet(gates if isinstance(gates, dict) else ())
    out.commands = gates if isinstance(gates, dict) else {}
    if isinstance(doc, dict) and isinstance(doc.get("ci"), dict):
        out.add("ci")
    try:
        out.findings = tuple(_sibling("attest").load_gates(root or ".")[1])
        out.deployed = doc.get("deployed", {}) if isinstance(doc, dict) and not out.findings else {}
    except Exception as e:  # noqa: BLE001 - a rule we cannot run is a finding
        out.findings = (f"attest.py could not judge {GATES}: {e}",)
    return out


def prove_gate(n):
    """The gate this node's tier proves against, or None."""
    m = TIER.match(str(n.get("verify", "schema-only")))
    return m.group(4) if m else None


def judge_size(n):
    m = TIER.match(str(n.get("verify", "schema-only")))
    return int(m.group(5)) if m and m.group(5) else 0


EXACT_SHA = "^[0-9a-f]{40}$"
_PROVE_BASE = []


def _typed(shape, kind):
    """`shape` admits only values of JSON type `kind`: by its type, or by an enum or const of them."""
    python = {"string": str, "integer": int}[kind]
    is_kind = lambda value: isinstance(value, python) and not isinstance(value, bool)
    if shape.get("type") == kind:
        return True
    if isinstance(shape.get("enum"), list) and shape["enum"]:
        return all(is_kind(value) for value in shape["enum"])
    return "const" in shape and is_kind(shape["const"])


def prove_contract_issue(schema):
    """Why this contract cannot back a `prove:` node, or None.

    The attest check reads four fields of the node's result. A contract
    that requires them, typed as the shipped ExecutionV1 types them, can
    carry a prove: node whatever it is called, so each gate's contract
    says only what that gate returns. The name used to be the whole test:
    a second gate had to be folded into one overloaded schema, and a
    repository's own copy named ExecutionV1 passed whatever it dropped.
    """
    if not _PROVE_BASE:
        shipped = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "contracts", "ExecutionV1.schema.json")
        with open(shipped, encoding="utf-8") as fh:
            _PROVE_BASE.append(json.load(fh))
    base = _PROVE_BASE[0]
    if not isinstance(schema, dict) or schema.get("type") != "object":
        return "is not an object schema"
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    required = schema.get("required") if isinstance(schema.get("required"), list) else []
    for field in base["required"]:
        want, mine = base["properties"][field], props.get(field)
        if field not in required or not isinstance(mine, dict):
            return f"does not require '{field}'"
        if not _typed(mine, want["type"]):
            return f"does not type '{field}' as {want['type']}"
        if "pattern" in want and mine.get("pattern") != want["pattern"]:
            return f"does not hold '{field}' to the pattern {want['pattern']}"
    return None


def carries_exact_sha(schema):
    """The contract requires a full 40-hex commit in `sha`."""
    if not isinstance(schema, dict):
        return False
    sha = (schema.get("properties") or {}).get("sha")
    return ("sha" in (schema.get("required") or []) and isinstance(sha, dict)
            and sha.get("type") == "string" and sha.get("pattern") == EXACT_SHA)


def is_reduce(n):
    return isinstance(n, dict) and n.get("reduce") is not None


def result_shape(n):
    """How a node's RESULTS entry is shaped at run time.

    'object'  — the node's contract object (plain agent node, parked node)
    'items'   — a flat array of judged/kept items (any panel tier, repeat,
                or a reduce node)
    'objects' — an array of whole contract objects (foreach with no panel)

    Downstream consumers need this distinction: {{prev.field}} projection
    and reduce.over only make sense against an object, and are rejected
    against an array — silently reading .field off an array would
    interpolate 'null' and the graph would run on nothing.
    """
    if is_reduce(n):
        return "items"
    if isinstance(n.get("repeat"), dict) and "until" in n["repeat"]:
        return "objects"
    if n.get("repeat") or panel_size(n):
        return "items"
    if n.get("foreach"):
        return "objects"
    return "object"


def derived_contract(n, nodes_by_id):
    """The contract whose items flow out of a node, chasing reduce chains."""
    while is_reduce(n):
        n = nodes_by_id.get(n["reduce"].get("from")) or {}
    return n.get("contract")


def derived_item_field(n, nodes_by_id):
    """The contract array field a node's flat items came from, or None."""
    while is_reduce(n):
        over = n["reduce"].get("over")
        if over:
            return over
        n = nodes_by_id.get(n["reduce"].get("from")) or {}
    return n.get("verifyOver")


def _item_props(schema, over):
    return (
        (schema or {}).get("properties", {})
        .get(over, {})
        .get("items", {})
        .get("properties", {})
    )


def _uses_prev(prompt):
    """True when any substitution token consumes the predecessor."""
    return any(t == "prev" or t.startswith("prev.") or t.startswith("prev[")
               for t in SUBST.findall(str(prompt)))


def after_ids(n):
    value = n.get("after")
    return value if isinstance(value, list) else [value] if isinstance(value, str) and value else []


def ancestors(n, by_id):
    found = set()
    def visit(node):
        for dep in after_ids(node) + ([(node.get("reduce") or {}).get("from")] if node.get("reduce") else []):
            if isinstance(dep, str) and dep not in found and dep in by_id:
                found.add(dep)
                visit(by_id[dep])
    visit(n)
    return found


# What a record files for a node that did not run: an inherited or parked
# wait, work the budget declined, an effect nobody confirmed, a council
# with no candidates to judge. Anything else filed against a node means it
# started.
NOT_STARTED = {"BLOCKED", "SKIPPED", "REFUSED", "LEDGER-CONFLICT", "NO-CANDIDATES", "INVALID-CANDIDATES"}


def no_resume_reach(ir):
    """Each "resume": "never" node with the ids that show a run reached it.

    That is the node itself and every node that depends on it, through
    `after`, a reduce's `from` or `verifies`. A node declared later that
    does not depend on it is left out: behind a park it runs while this
    one still waits, and in another lane it runs beside it.
    """
    nodes = [n for n in ir.get("nodes") or [] if isinstance(n, dict) and isinstance(n.get("id"), str)]
    declared = [n["id"] for n in nodes if n.get("resume") == "never"]
    if not declared:
        return {}
    needs = {}
    for n in nodes:
        deps = after_ids(n) + [(n.get("reduce") or {}).get("from") if isinstance(n.get("reduce"), dict) else None,
                               n.get("verifies")]
        needs[n["id"]] = {d for d in deps if isinstance(d, str)}
    def depends(nid, target, seen):
        return any(d == target or (d in needs and d not in seen and not seen.add(d) and depends(d, target, seen))
                   for d in needs[nid])
    return {target: [n["id"] for n in nodes if n["id"] == target or depends(n["id"], target, set())]
            for target in declared}


def run_started(summary, labels=(), declared=()):
    """Ids of the nodes a recorded run started, read from its own record.

    A node started when the record holds a result it produced, or a call
    under its label in the summary's call records or in `labels` read
    from the runtime journal. An advisor call belongs to a parked node
    that is still waiting, so it starts nothing.

    For the ids in `declared`, the "resume": "never" nodes themselves, a
    provenance row that is neither a wait nor a decline counts as well: a
    fan-out whose workers all died produced nothing and still ran. That
    row is not enough for any other node. A reduce is code and files OK
    over a source that never ran, so a bare row from a dependent says
    nothing about whether the review started.
    """
    started = set()
    results = summary.get("results")
    for nid, value in (results.items() if isinstance(results, dict) else ()):
        if value is not None and value != []:
            started.add(nid)
    rows = summary.get("provenance")
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and isinstance(row.get("node"), str) and row.get("status") not in NOT_STARTED:
            owner = row["node"].split(":")[0]
            if owner in declared:
                started.add(owner)
    calls = summary.get("callRecords")
    seen = [((call.get("opts") or {}).get("label") if isinstance(call.get("opts"), dict) else None)
            for call in (calls if isinstance(calls, list) else ()) if isinstance(call, dict)]
    memos = summary.get("memoRecords")
    for memo in memos if isinstance(memos, list) else ():
        # The scheduled runtime files a record for a spawn the budget declined
        # too, with no call and no result. Only a record of a call, or of a
        # result replayed from a memo or the ledger, shows the node ran.
        if isinstance(memo, dict) and (type(memo.get("callIndex")) is int or memo.get("result") is not None):
            seen.append(memo.get("node"))
    for label in [*seen, *labels]:
        if isinstance(label, str) and label and not label.endswith(":advice"):
            started.add(label.split(":")[0])
    return started


def held_no_resume(ir, summary):
    """The "resume": "never" nodes a resume of this run is held to.

    The current graph's, and the ones the run itself was compiled with:
    deleting the field from the graph afterwards does not make an old
    review resumable.
    """
    reach = dict(no_resume_reach(ir))
    recorded = summary.get("noResume") if isinstance(summary, dict) else None
    for node, after in (recorded.items() if isinstance(recorded, dict) else ()):
        if isinstance(after, list):
            reach.setdefault(node, [nid for nid in after if isinstance(nid, str)])
    return reach


def resume_refusal(ir, summary, labels=(), joined=None):
    """Why a recorded run cannot be resumed, or None.

    `joined` names the run the summary belongs to when that is another run
    of the same campaign: one resumed from the run being resumed, or the
    run that one was resumed from.
    """
    reach = held_no_resume(ir, summary)
    if not reach:
        return None
    started = run_started(summary, labels, reach)
    for node, after in reach.items():
        hit = [nid for nid in after if nid in started]
        if hit:
            who = (f"{joined}, a run joined to this one by a resume," if joined else "the recorded run")
            where = "in the same campaign" if joined else "under the same record"
            return (f"RESUME-PAST-NO-RESUME-NODE: {node} — {who} started "
                    f"{', '.join(repr(nid) for nid in hit)}, and '{node}' declares \"resume\": \"never\": "
                    f"a resume would run it a second time {where}. Launch fresh.")
    return None


def run_stores(root, graph=None):
    """Every runs directory an earlier record of this graph's runs can be in.

    The recorder accepts any root that the graph really sits under, so a run
    may be on file in the store of the root given here or of any directory
    above the graph. The clone-wide store is read too, where there is one.
    """
    if root is None:
        return []
    artifacts = _store_layout()
    shared = []
    try:
        shared = [_sibling("memory").runs_path(start) for start in dict.fromkeys(
            [root] + ([os.path.dirname(os.path.realpath(graph))] if graph else []))]
    except Exception:  # noqa: BLE001 - a missing git or module only narrows what is read
        pass
    return artifacts.stores(root, graph, shared=shared)


def run_attempts(root, run_id, unread=None, stores=None):
    """The summary of every attempt on file under a run id: the latest record and each retained one.

    The latest record is whichever attempt was filed last, and an earlier
    attempt can be filed again. What a run id has reached is therefore read
    from all of them, in every store given. A record that is there and
    cannot be read adds no summary: its path is appended to `unread`,
    because what it reached is not known.
    """
    if root is None and not stores:
        return []
    artifacts = _store_layout()
    paths = artifacts.records(stores or [artifacts.store(root)], run_id)
    found = []
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                row = json.load(fh)
        except (OSError, ValueError, RecursionError) as error:
            if unread is not None and not (isinstance(error, OSError) and artifacts.absent(error)):
                unread.append(path)
            continue
        attempt = row.get("summary") if isinstance(row, dict) and row.get("runId") == run_id else None
        if not isinstance(attempt, dict):
            if unread is not None:
                unread.append(path)
        elif attempt not in found:
            found.append(attempt)
    return found


def resume_reach(ir, summary, run_id, projects=None, root=None, graph=None):
    """What a resume of a recorded run is told its source started.

    None when no node declares "resume": "never", so a graph without the
    field launches exactly as before. Raises ValueError, with the named
    code, when the run started such a node. Every attempt on file under
    the run id is read, and so is the runtime journal, which also holds
    an attempt that reached further than any that was recorded. So is
    every run joined to this one by a resume: a run resumed from it that
    started the node belongs to the same campaign. All of that is read from
    the stores the recorder may have filed it in, which are the root's and
    those above the graph. An attempt on file that cannot be read leaves
    the reach unknown, and that is refused too.
    """
    unread = []
    stores = run_stores(root, graph)
    members = _store_layout().lineage(stores, run_id) if stores else [run_id]
    attempts = [(run_id, summary)]
    for member in members:
        attempts += [(member, a) for a in run_attempts(root, member, unread, stores) if a != summary]
    held = {}
    for _, attempt in attempts:
        held.update(held_no_resume(ir, attempt))
    if not held:
        return None
    journals = {member: journal_labels(member, projects) for member in members}
    started = set()
    for member, attempt in attempts:
        refusal = resume_refusal(ir, attempt, journals[member], None if member == run_id else member)
        if refusal:
            raise ValueError(refusal)
        if member == run_id:
            started |= run_started(attempt, journals[member], held_no_resume(ir, attempt))
    if unread:
        node = sorted(held)[0]
        raise ValueError(f"RESUME-REACH-UNKNOWN: {node} — an attempt on file for {run_id} cannot be read "
                         f"({unread[0]}), so what the run reached is not known, and '{node}' declares "
                         f"\"resume\": \"never\". Launch fresh.")
    return sorted(started)


def journal_labels(run_id, projects=None):
    """Labels of every call the runtime journal holds for a run, or [] with no journal.

    The journal is the runtime's own list, so it covers an attempt that
    reached further than the last one anybody recorded.
    """
    helper = _sibling("replay_memo")
    try:
        rows = helper._rows(helper._run_dir(run_id, projects) / "journal.jsonl")
        return [row.get("label", (row.get("opts") or {}).get("label") if isinstance(row.get("opts"), dict) else None)
                for row in rows if isinstance(row, dict) and row.get("type") == "started"]
    except (helper.ReplayError, OSError, ValueError):
        return []


def runs_beside(ir, earlier, later):
    """True when `earlier` may still be running as `later` returns.

    Declared earlier is not enough in a graph with lanes: two nodes in
    different lanes of one fork start together, and nothing orders them
    unless one waits on the other.
    """
    by_id = {n.get("id"): n for n in ir.get("nodes") or [] if isinstance(n, dict)}
    if earlier in ancestors(by_id.get(later) or {}, by_id):
        return False
    try:
        stages = execution_stages(ir)
        # The schedule lists a repair loop under its checker alone. Its fixer
        # and its integration nodes run inside the loop, in the loop's lane.
        loop_of = {owned: loop["id"] for loop in repair_loops(ir)
                   for owned in [loop.get("verifies"), *repair_integrations(loop)] if isinstance(owned, str)}
    except (KeyError, TypeError, AttributeError):
        return False        # a malformed graph is reported by its own findings
    earlier, later = loop_of.get(earlier, earlier), loop_of.get(later, later)
    for kind, stage in stages:
        if kind != "lanes":
            continue
        where = {n.get("id"): index for index, lane in enumerate(stage) for n in lane}
        if earlier in where and later in where:
            return where[earlier] != where[later]
    return False


def replay_features(ir, embedded_args=None):
    return (any(n.get('irreversible') or n.get('contract') == 'NativeReadingsV1' or any(key in n for key in ("lane", "replay", "fresh", "pushes", "repository", "branch")) or isinstance(n.get('after'), list) for n in ir.get("nodes", []))
            or bool((embedded_args or {}).get("rejudge")))


def branch_target(n, by_id=None):
    """Only IR-owned repository/branch names may reach a live sentinel."""
    if not n.get('mutates') and n.get("repository") and n.get("branch"):
        return {"repository": n["repository"], "branch": n["branch"]}
    producer = n if n.get("mutates") else (by_id or {}).get(n.get("verifies"), {})
    pushes = producer.get("pushes")
    if isinstance(pushes, str) and "#" in pushes:
        repository, branch = pushes.rsplit("#", 1)
        return {"repository": repository, "branch": branch}
    return None


def valid_branch_target(target):
    if not isinstance(target, dict):
        return False
    repo, branch = target.get("repository"), target.get("branch")
    return (isinstance(repo, str) and bool(repo.strip()) and not repo.startswith('-')
            and not any(ord(c) < 32 or c in '$`%"' for c in repo) and isinstance(branch, str)
            and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", branch))
            and not any(part in ('', '.', '..') or part.endswith('.lock') for part in branch.split('/'))
            and '..' not in branch and not branch.endswith('.') and not branch.startswith('refs/'))


def _remote_syntax(value):
    return '://' in value or (not re.match(r'^[A-Za-z]:', value)
                             and bool(re.fullmatch(r'(?:[^/@:]+@)?(?:\[[^]]+\]|[^/:]+):.+', value)))


def _forge_host(host):
    host = host.lower()
    return host[4:] if host in ('www.github.com', 'www.gitlab.com', 'www.bitbucket.org') else host


def _ssh_host(host, port=None, user=None):
    """Read OpenSSH's effective local configuration without connecting."""
    import subprocess
    command = ['ssh', '-G']
    if port is not None:
        command += ['-p', str(port)]
    if user:
        command += ['-l', user]
    try:
        run = subprocess.run(command + ['--', host], capture_output=True, text=True, encoding='utf-8', timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('cannot resolve effective SSH destination; use an unambiguous remote URL') from exc
    facts = dict(line.split(None, 1) for line in run.stdout.splitlines() if len(line.split(None, 1)) == 2)
    if run.returncode or not facts.get('hostname') or not facts.get('port', '').isdigit():
        raise ValueError('cannot resolve effective SSH destination; use an unambiguous remote URL')
    return _forge_host(facts['hostname']), int(facts['port'])


def _destination_identity(repo, branch):
    import posixpath
    from urllib.parse import urlsplit, unquote
    if '://' in repo:
        url = urlsplit(repo)
        if url.scheme == 'file':
            repo = unquote(url.path)
            if url.netloc and url.netloc.lower() != 'localhost':
                repo = '//' + url.netloc + repo
            elif re.match(r'^/[A-Za-z]:', repo):
                repo = repo[1:]
        else:
            host = _forge_host(url.hostname or '')
            port = url.port
            if url.scheme == 'ssh':
                host, port = _ssh_host(host, port, url.username)
            path = unquote(url.path).strip('/')
            if host in ('github.com', 'gitlab.com', 'bitbucket.org'):
                path = path.lower()
            path = path.removesuffix('.git')
            if (url.scheme, port) in (('http', 80), ('https', 443), ('ssh', 22)):
                port = None
            return ('remote:' + host + (':' + str(port) if port else '') + '/' + path, branch)
    scp = re.fullmatch(r'(?:[^/@:]+@)?(\[[^]]+\]|[^/:]+):(.+)', repo) if not re.match(r'^[A-Za-z]:', repo) else None
    if scp:
        host, path = scp.groups()
        user = repo.split('@', 1)[0] if '@' in repo.split(':', 1)[0] else None
        host, port = _ssh_host(host.strip('[]'), user=user)
        path = path.strip('/')
        if host.lower() in ('github.com', 'gitlab.com', 'bitbucket.org'):
            path = path.lower()
        path = path.removesuffix('.git')
        return ('remote:' + host.lower() + (':' + str(port) if port != 22 else '') + '/' + path, branch)
    repo = repo.replace('\\', '/')
    if re.match(r'^[A-Za-z]:', repo) and not re.match(r'^[A-Za-z]:/', repo):
        raise ValueError('drive-relative repository paths have no stable push identity')
    repo = posixpath.normpath(repo)
    if re.match(r'^[A-Za-z]:', repo) or repo.startswith('//'):
        repo = repo.lower()
    else:
        repo = os.path.realpath(repo).replace('\\', '/')
    repo = repo.removesuffix('/.git')
    return ('path:' + repo, branch)


def push_identity(target, repository_root=None):
    """Read effective fetch/push URLs locally, including Git URL rewrites.

    A sentinel reads origin's fetch URL. Distinct or multiple push destinations
    cannot share that proof and are refused rather than keyed to the wrong ref.
    """
    import subprocess
    repo = target['repository']
    if repository_root and not os.path.isabs(repo) and not re.match(r'^[A-Za-z]:', repo) and not _remote_syntax(repo):
        repo = os.path.join(repository_root, repo)
    if not os.path.isdir(repo):
        return _destination_identity(repo, target['branch'])
    def git(*argv):
        return subprocess.run(['git', '-C', repo, *argv], capture_output=True, text=True, encoding='utf-8', timeout=5)
    def destination(url):
        if not _remote_syntax(url) and not re.match(r'^[A-Za-z]:', url) and not os.path.isabs(url):
            url = os.path.join(repo, url)
        return _destination_identity(url, target['branch'])
    try:
        fetch = git('remote', 'get-url', 'origin')
        pushed = git('remote', 'get-url', '--push', '--all', 'origin')
        if fetch.returncode == 0 or pushed.returncode == 0:
            urls = [u for u in pushed.stdout.splitlines() if u.strip()]
            if fetch.returncode or pushed.returncode or len(urls) != 1:
                raise ValueError('origin requires one effective push destination for its sentinel reading')
            key = destination(urls[0])
            if key != destination(fetch.stdout.strip()):
                raise ValueError('origin fetch and push destinations differ; the sentinel cannot attest the pushed ref')
            return key
        common = git('rev-parse', '--git-common-dir')
        if common.returncode:
            raise ValueError('cannot establish the declared repository push identity')
        return destination(common.stdout.strip())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError('cannot read effective push configuration') from exc


def _validate_reduce(n, where, seen, contracts):
    """Findings for one reduce node. `seen` holds the earlier nodes."""
    f = []
    red = n["reduce"]
    if not isinstance(red, dict):
        return [f"{where}: reduce must be an object"]
    f += _unknown(f"{where} reduce", red, REDUCE_FIELDS)
    stray = sorted(set(n) - {"id", "phase", "reduce", "lane"})
    if stray:
        f.append(
            f"{where}: reduce cannot be combined with {', '.join(stray)} — a "
            f"reduce node is deterministic code between agents: no prompt, no "
            f"contract of its own, no tier, no fan-out. Its contract is the "
            f"source node's, and its output is the reduced item array")
    src_id = red.get("from")
    if not src_id or src_id not in seen:
        f.append(f"{where}: reduce.from must name a node defined earlier")
        return f
    src = seen[src_id]
    shape = result_shape(src)
    over = red.get("over")
    src_contract = derived_contract(src, seen)
    item_props = {}
    checkable = False
    if shape == "items":
        if over:
            f.append(
                f"{where}: reduce.over is not allowed — '{src_id}' already "
                f"yields a flat item array (its judged or kept items), so "
                f"there is no contract object to project a field out of")
        fld = derived_item_field(src, seen)
        if src_contract in contracts and fld:
            checkable = True
            item_props = _item_props(contracts[src_contract], fld)
    else:
        fld = over
        if not over:
            f.append(
                f"{where}: reduce.over required — '{src_id}' yields its "
                f"contract {'objects' if shape == 'objects' else 'object'}, "
                f"so the array field being reduced must be named")
        elif src_contract in contracts:
            props = contracts[src_contract].get("properties", {})
            if over not in props:
                f.append(f"{where}: reduce.over '{over}' is not a field of "
                         f"{src_contract}")
            else:
                checkable = True
                item_props = _item_props(contracts[src_contract], over)
    if not any(red.get(k) is not None for k in ("dedupeBy", "sortBy", "topK")):
        f.append(
            f"{where}: reduce declares no operation (dedupeBy, sortBy, topK) "
            f"— an empty reduce reads as configured and does nothing")
    # Keys over items with no declared fields are rejected outright, not
    # waved through: at run time every item would key to String(undefined),
    # dedupe would collapse N distinct items to one, and the note would
    # file the destruction as deduplication. A reduce that reads as
    # configured while doing something else is the exact bug class the
    # closed registries exist to kill.
    no_fields = (
        f"the items of {src_contract}.{fld} declare no fields, so the key "
        f"cannot be validated and at run time every item would read "
        f"String(undefined) — give the contract's items a schema")
    dd = red.get("dedupeBy")
    if dd is not None:
        if (not isinstance(dd, list) or not dd
                or not all(isinstance(k, str) and k for k in dd)):
            f.append(f"{where}: reduce.dedupeBy must be a non-empty list of "
                     f"item field names")
        elif checkable and not item_props:
            f.append(f"{where}: reduce.dedupeBy — {no_fields}; deduping by "
                     f"it would collapse distinct items to one")
        else:
            for k in dd:
                if item_props and k not in item_props:
                    f.append(f"{where}: reduce.dedupeBy '{k}' is not a field "
                             f"of the items being reduced")
    sb = red.get("sortBy")
    if sb is not None:
        if not isinstance(sb, str) or not sb:
            f.append(f"{where}: reduce.sortBy must be an item field name")
        elif checkable and not item_props:
            f.append(f"{where}: reduce.sortBy — {no_fields}; every ordering "
                     f"it produced would be arbitrary")
        elif item_props and sb not in item_props:
            f.append(f"{where}: reduce.sortBy '{sb}' is not a field of the "
                     f"items being reduced")
    order = red.get("order")
    if order is not None:
        if order not in ("asc", "desc"):
            f.append(f"{where}: reduce.order must be 'asc' or 'desc'")
        if sb is None:
            f.append(f"{where}: reduce.order without sortBy orders nothing")
    tk = red.get("topK")
    if tk is not None:
        if not isinstance(tk, int) or tk < 1:
            f.append(f"{where}: reduce.topK must be an integer >= 1")
        if sb is None:
            f.append(
                f"{where}: reduce.topK without sortBy keeps an arbitrary K — "
                f"name the ranking that decides what survives the cut")
    return f


def repair_loops(ir):
    return [n for n in ir.get("nodes", []) if isinstance(n.get("repeat"), dict)
            and "until" in n["repeat"]]


def repair_integrations(n):
    value = (n.get("repeat") or {}).get("integrate")
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def repair_rounds(n):
    value = (n.get("repeat") or {}).get("maxRounds", 1)
    return max(1, value) if isinstance(value, int) and not isinstance(value, bool) else 1


def repair_owned(ir):
    """Nodes emitted inside a fix/check loop rather than again at top level."""
    return {nid for n in repair_loops(ir) for nid in
            [n.get("verifies"), *repair_integrations(n)] if isinstance(nid, str)}


def validate_repair(n, seen, ir, contracts):
    where = f"node '{n.get('id')}'"
    f = []
    rep = n["repeat"]
    fixer = seen.get(n.get("verifies")) or {}
    if not n.get("independent") or not fixer.get("mutates"):
        f.append(f"{where}: repeat.until requires an independent checker that verifies a mutates node")
    if n.get("after") != fixer.get("id") or not fixer:
        f.append(f"{where}: repair checker must consume its fixer with after/verifies")
    if n.get("isolation") != "measure":
        f.append(f"{where}: repair checker requires isolation:'measure' for a fresh frozen tree")
    if panel_size(n) or n.get("haltWhen") or n.get("irreversible"):
        f.append(f"{where}: repair checker cannot combine repeat.until with verify panel/skeptic, haltWhen or irreversible")
    if fixer.get("repeat") or fixer.get("irreversible") or panel_size(fixer):
        f.append(f"{where}: repair fixer cannot repeat, verify with a panel, or be irreversible")
    if any(k in rep for k in ("untilDryRounds", "dedupeBy")):
        f.append(f"{where}: repeat.until replaces untilDryRounds/dedupeBy; do not combine repair and discovery rules")
    m = HALT.fullmatch(str(rep.get("until", "")))
    if not m:
        f.append(f"{where}: repeat.until must use the haltWhen '<field> <op> <literal>' grammar")
    elif m.group(1) not in contracts.get(n.get("contract"), {}).get("properties", {}):
        f.append(f"{where}: repeat.until tests '{m.group(1)}', which is not a field of {n.get('contract')}")
    mx = rep.get("maxRounds")
    if isinstance(mx, bool) or not isinstance(mx, int) or mx < 1:
        f.append(f"{where}: repeat.maxRounds must be an integer >= 1")
    if not n.get("foreach") or n.get("foreach") != fixer.get("foreach"):
        f.append(f"{where}: repair fixer and checker need the same foreach list")
    items = (ir.get("lists") or {}).get(n.get("foreach"), [])
    keys = [x.get("key") if isinstance(x, dict) else None for x in items]
    if not keys or any(not isinstance(k, str) or not IDENT.fullmatch(k) for k in keys) or len(set(keys)) != len(keys):
        f.append(f"{where}: repair items require unique lowercase kebab-case keys for safe round directories")
    origin_checks = [n] + [x for x in ir.get("nodes", []) if x.get("id") in repair_integrations(n)]
    if any(x.get("contract") == "FixCheckV1" for x in origin_checks):
        for item in items:
            targets = item.get("targetClasses") if isinstance(item, dict) else None
            if isinstance(item, dict):
                bound_issue = _sibling('repair_metrics').bounds_issue(item.get('operationalBounds'))
                if bound_issue:
                    f.append(f"{where}: {bound_issue}")
            if (not isinstance(targets, list) or not all(isinstance(c, str) and c.strip() for c in targets)
                    or len(set(targets)) != len(targets)):
                f.append(f"{where}: repair slice targetClasses must be an explicit unique array of nonblank classes (use [] for none)")
    classes = rep.get("classBy")
    if classes is not None:
        item_props = contracts.get(n.get("contract"), {}).get("properties", {}).get(n.get("verifyOver") or "findings", {}).get("items", {}).get("properties", {})
        if not isinstance(classes, list) or not classes or not all(isinstance(k, str) and k in item_props for k in classes):
            f.append(f"{where}: repair repeat.classBy must name fields of the checker findings")
        if isinstance(n.get("memory"), dict) and n["memory"].get("classBy") != classes:
            f.append(f"{where}: memory.classBy must agree with repeat.classBy")
    if rep.get('severityFloor', 'MEDIUM') not in ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL'):
        f.append(f"{where}: repeat.severityFloor must be LOW, MEDIUM, HIGH or CRITICAL")
    threshold = rep.get("reframeAfter", 2)
    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 2:
        f.append(f"{where}: repeat.reframeAfter must be an integer >= 2")
    integration = rep.get("integrate")
    if integration is not None:
        by_id = {x.get("id"): x for x in ir.get("nodes", [])}
        if not isinstance(integration, list) or len(integration) != 2 or not all(isinstance(x, str) for x in integration):
            f.append(f"{where}: repeat.integrate must name [merge-node, independent-review-node]")
        else:
            merge, review = (by_id.get(x) or {} for x in integration)
            if not merge.get("mutates") or merge.get("after") != n.get("id"):
                f.append(f"{where}: integration merge must mutate and consume the checker")
            if (not review.get("independent") or review.get("verifies") != merge.get("id")
                    or review.get("after") != merge.get("id") or review.get("isolation") != "measure"):
                f.append(f"{where}: integration review must independently verify/consume merge with isolation:'measure'")
            if not review.get("haltWhen") or not HALT.fullmatch(str(review.get("haltWhen"))):
                f.append(f"{where}: integration review needs haltWhen to identify merged-tree failure")
            for x in (merge, review):
                if any(x.get(k) for k in ("foreach", "repeat", "irreversible", "decides", "memory")) or panel_size(x):
                    f.append(f"{where}: integration nodes must be scalar schema-only agents without repeat or irreversible effects")
    return f


GUARD_FIELDS = {
    'RedTeamV1': ('coverage', 'red-team coverage coherence', '1.44.0'),
    'SliceV1': ('packetConflict', 'locked-packet conflict halt', '1.46.0'),
    'TreeCheckV1': ('root', 'checkout identity sentinel', '1.45.0'),
}


def validate(ir, contracts, gates=None, agents=None, specification=None, embedded_args=None, repository_root=None):
    """Return a list of findings. Empty list means the graph may compile."""
    f = []
    if ir.get("version") != 1:
        f.append("IR version must be 1")
    if ir.get("specificationContext", "inline") not in ("inline", "reference"):
        f.append("specificationContext must be 'inline' or 'reference'")
    if "treeGuard" in ir and not isinstance(ir["treeGuard"], bool):
        f.append("treeGuard must be a boolean — it disables the shared-tree "
                 "sentinel, and a truthy non-bool would read as a policy "
                 "while setting none")
    if not ir.get("campaign"):
        f.append("campaign: required, one line naming the goal")

    nodes = ir.get("nodes") or []
    effective = {n.get('contract') for n in nodes}
    if ir.get('treeGuard', True): effective.add('TreeCheckV1')
    for cid in sorted(effective & set(GUARD_FIELDS)):
        field, guard, version = GUARD_FIELDS[cid]
        if field not in (contracts.get(cid) or {}).get('properties', {}):
            f.append(f'{cid}.{field}: emitted {guard} requires this declared property (added in {version}); update the repository contract copy')
    if not nodes:
        f.append("nodes: at least one node required")
    for node in nodes:
        if node.get('contract') == 'NativeReadingsV1' and node.get('irreversible'):
            f.append('NativeReadingsV1 is a current fixed-command preflight and cannot declare an irreversible once-only effect')
        if node.get('contract') == 'NativeReadingsV1' and (
                node.get('isolation') not in (True, 'worktree') or node.get('foreach')
                or node.get('repeat') or node.get('reduce') or panel_size(node)
                or judge_size(node) or node.get('actor', 'agent') != 'agent'):
            f.append('NativeReadingsV1 requires one scalar agent with worktree isolation for native transcript binding')
    lists = ir.get("lists") or {}
    lane_graph = any('lane' in n for n in nodes)
    if lane_graph and not ir.get('treeGuard', True):
        f.append('lanes require treeGuard: the fresh fork sentinel also prevents call-index cache replay after the fork')
    by_id = {n.get('id'): n for n in nodes}
    for effect in nodes:
        if effect.get('irreversible'):
            protected = ancestors(effect, by_id)
            # Legacy declaration order also orders effects with no after edge.
            if not after_ids(effect):
                protected.update(n.get('id') for n in nodes[:nodes.index(effect)])
            for node_id in sorted(protected):
                if by_id.get(node_id, {}).get('replay'):
                    f.append(f"node '{node_id}': irreversible ancestor cannot use memo replay; guards must execute in the current launch")
    pushes_lanes = {}
    roles = ir.get("roles") or {}
    seen = {}
    repair_nodes = repair_loops(ir)
    repair_scoped = repair_owned(ir) | {n.get("id") for n in repair_nodes}
    if len(repair_nodes) > 1:
        f.append("one repair loop per graph: round directories must have a single owner")
    decided = {}          # decision id -> the node that makes it
    imports = ir.get("imports") or {}

    if "authorizedBy" in ir:
        authorized = ir["authorizedBy"]
        if not isinstance(authorized, str) or not IDENT.fullmatch(authorized):
            f.append("authorizedBy must be a lowercase kebab-case decision id")
        elif not isinstance(imports, dict) or authorized not in imports:
            f.append("authorizedBy must name a decision resolved through imports")

    # A lists key is emitted as a JS identifier, so an unconstrained key is
    # arbitrary code in the generated script. Constrain it like a node id.
    for lname in lists:
        if not IDENT.match(str(lname)):
            f.append(
                f"lists: key '{lname}' must be lowercase kebab-case — it is "
                f"emitted as a JS identifier, so anything else is injected code"
            )

    # Strict keys at every level: a typo must fail loudly, never quietly
    # disable the thing it was meant to configure.
    f += _unknown("IR", ir, IR_FIELDS)
    f += _unknown("budget", ir.get("budget"), BUDGET_FIELDS)
    f += _unknown("defaults", ir.get("defaults"), DEFAULTS_FIELDS)
    # A ten-node ceiling forces big campaigns to split, and a split is
    # lossy unless a frozen decision can cross the boundary.
    if imports and not isinstance(imports, dict):
        f.append("imports: must be an object of decisionId -> runId | 'latest'")
    elif imports:
        for k, v in imports.items():
            if not IDENT.match(str(k)):
                f.append(f"imports: key '{k}' must be lowercase kebab-case")
            if not isinstance(v, str) or not v.strip():
                f.append(f"imports.{k}: must be a runId or 'latest'")
    for rname, rbody in (roles or {}).items():
        f += _unknown(f"role '{rname}'", rbody, ROLE_FIELDS)

    for i, n in enumerate(nodes):
        nid = n.get("id", f"<node {i}>")
        where = f"node '{nid}'"
        f += _unknown(where, n, NODE_FIELDS)
        if "probe" in n and not audit_probed(n):
            f.append(f"{where}: probe declarations need a node the audit probes (isolation: true or 'worktree', "
                     f"or mutates: true); the audit does not probe this one, so the declaration would be inert")
        if 'cites' in n:
            cites = n['cites']
            if (not isinstance(cites, list) or not cites or
                    any(not isinstance(gate, str) or not IDENT.fullmatch(gate) for gate in cites) or
                    len(set(cites)) != len(cites)):
                f.append(f"{where}: cites must be a non-empty unique list of gate names")
            elif not n.get('independent'):
                f.append(f"{where}: cites requires independent:true")
            elif gates is None or getattr(gates, 'findings', ()) or any(gate not in gates for gate in cites):
                f.append(f"{where}: cites needs valid manifest-declared gates")
            if nid in repair_scoped:
                f.append(f"{where}: repair nodes cannot use cites; repair checks use fixed snapshot packet evidence")
            if ir.get('treeGuard') is False:
                f.append(f"{where}: cites requires the tree guard for manifest witness/coverage policy")
            if n.get('reduce') or n.get('actor', 'agent') != 'agent':
                f.append(f"{where}: cites requires an independent agent node")
        f += _unknown(f"{where} repeat", n.get("repeat"), REPEAT_FIELDS)
        rep = n.get('repeat')
        if isinstance(rep, dict) and 'subsetAttempts' in rep:
            integration = repair_integrations(n)
            review = next((node for node in nodes if len(integration) == 2 and node.get('id') == integration[1]), {})
            if ('until' not in rep or review.get('contract') != 'FixCheckV1'
                    or type(rep['subsetAttempts']) is not int or not 1 <= rep['subsetAttempts'] <= 16):
                f.append(f"{where}: repeat.subsetAttempts requires a repair integration with a FixCheckV1 reviewer and an integer from 1 to 16")
        f += _unknown(f"{where} release", n.get("release"), RELEASE_FIELDS)
        f += _unknown(f"{where} wake", n.get("wake"), WAKE_FIELDS)
        if "lane" in n and (not isinstance(n['lane'], str) or not IDENT.fullmatch(n['lane'])):
            f.append(f"{where}: lane must be a lowercase kebab-case name")
        if "fresh" in n and type(n['fresh']) is not bool:
            f.append(f"{where}: fresh must be a boolean")
        if "replay" in n:
            expected = 'inputs' if n.get('mutates') else 'tree' if n.get('independent') or prove_gate(n) else None
            if n['replay'] != expected or expected is None:
                f.append(f"{where}: replay requires 'inputs' on a mutating builder or 'tree' on an independent gate")
            if any(n.get(k) for k in ('irreversible', 'foreach', 'repeat', 'decides', 'reduce')) or n.get('contract') == 'RedTeamV1':
                f.append(f"{where}: replay cannot combine with loops, fan-out, decisions, red-team or irreversible effects")
            if panel_size(n) or judge_size(n) or n.get('actor', 'agent') != 'agent':
                f.append(f"{where}: replay requires one primary agent contract, without a panel or parked actor")
            if not ir.get('treeGuard', True):
                f.append(f"{where}: replay requires treeGuard so moved-tree resumes fail before memo lookup")
            if not valid_branch_target(branch_target(n, by_id)):
                f.append(f"{where}: replay requires an IR-owned repository and branch (builder pushes:'repository#branch')")
            if n['replay'] == 'tree' and (not n.get('repository') or not n.get('branch')):
                f.append(f"{where}: replay:'tree' requires explicit repository and branch")
        if any(key in n for key in ('repository', 'branch')) and not valid_branch_target({'repository': n.get('repository'), 'branch': n.get('branch')}):
            f.append(f"{where}: repository and branch must be supplied together as safe Git target names")
        if n.get('mutates') and any(key in n for key in ('repository', 'branch')):
            f.append(f"{where}: builders declare their sole target with pushes; repository/branch belong to gates")
        if valid_branch_target(branch_target(n, by_id)) and ('replay' in n or n.get('repository')):
            try:
                push_identity(branch_target(n, by_id), repository_root)
            except ValueError as exc:
                f.append(f"{where}: replay target refused: {exc}")
        if 'pushes' in n:
            if not n.get('mutates') or not valid_branch_target(branch_target(n)):
                f.append(f"{where}: pushes requires mutates:true and 'repository#branch' with safe names")
            elif n.get('lane'):
                target = branch_target(n)
                try:
                    key = push_identity(target, repository_root)
                except ValueError as exc:
                    f.append(f"{where}: pushes repository identity refused: {exc}")
                    key = (str(target['repository']), target['branch'])
                previous = pushes_lanes.setdefault(key, n['lane'])
                if previous != n['lane']:
                    f.append(f"{where}: lanes '{previous}' and '{n['lane']}' both push {n['pushes']}; keep shared-ref writes in one lane")
        if n.get('lane') and n.get('mutates') and not n.get('pushes'):
            f.append(f"{where}: mutating lane nodes require pushes:'repository#branch'")
        if n.get('irreversible') and n.get('lane'):
            f.append(f"{where}: irreversible nodes are lane-free barriers")
        if not IDENT.match(str(n.get("id", ""))):
            f.append(f"{where}: id must be lowercase kebab-case")
        if nid in seen:
            f.append(f"{where}: duplicate id")
        if "resume" in n:
            parks = [x for x in ir.get("nodes") or [] if isinstance(x, dict) and x.get("actor", "agent") != "agent"
                     and isinstance(x.get("id"), str)]
            by_id = {x.get("id"): x for x in ir.get("nodes") or [] if isinstance(x, dict)}
            if n["resume"] != "never" or not isinstance(n["resume"], str):
                f.append(f"{where}: resume takes one value, \"never\": a run that started this node "
                         f"cannot be resumed")
            elif n.get("actor", "agent") != "agent":
                f.append(f"{where}: resume \"never\" on a {n.get('actor')} node contradicts the park — "
                         f"the campaign continues by resuming past it")
            elif n in repair_loops(ir) or nid in repair_owned(ir):
                f.append(f"{where}: resume \"never\" on a node of a repair loop — the loop files its rounds "
                         f"under its checker and is continued by a resume, so the record cannot show which of "
                         f"its nodes started. Declare it on the review that follows the loop")
            else:
                waits_on = ancestors(n, by_id)
                beside = [x["id"] for x in parks if x["id"] not in waits_on]
                if beside:
                    f.append(f"{where}: resume \"never\" with a park it does not wait on "
                             f"({', '.join(repr(p) for p in beside)}) — the run parks there after this node may "
                             f"have started, and the resume that continues past the park would be refused. "
                             f"Make this node depend on the park, or drop the field")
        same = n.get("sameShaAs")
        if same is not None:
            target = seen.get(same) if isinstance(same, str) else None
            if not isinstance(same, str) or not same:
                f.append(f"{where}: sameShaAs must be the id of one earlier node")
            elif target is None:
                f.append(f"{where}: sameShaAs '{same}' names no earlier node — the commit to "
                         f"compare with has to exist when this node returns")
            else:
                if runs_beside(ir, same, nid):
                    f.append(f"{where}: sameShaAs '{same}' runs beside this node in another lane, so its "
                             f"commit may not exist when this node returns — make this node wait on "
                             f"'{same}' (after), or put the two in one lane")
                for label, node in ((where, n), (f"node '{same}'", target)):
                    if is_reduce(node) or node.get("foreach") or node.get("repeat") or judge_size(node):
                        f.append(f"{where}: sameShaAs compares one commit with one commit, and "
                                 f"{label} yields several results")
                    elif not carries_exact_sha(contracts.get(node.get("contract"))):
                        f.append(f"{where}: sameShaAs needs an exact commit on both nodes, and "
                                 f"{label}'s contract {node.get('contract')} does not require a 40-hex sha")

        # Reduce nodes are deterministic code, not agents: they carry none of
        # the agent-node machinery, so they validate on their own path.
        if n.get("reduce") is not None:
            f += _validate_reduce(n, where, seen, contracts)
            seen[nid] = n
            continue

        if not n.get("prompt"):
            f.append(f"{where}: prompt required")
        if "onRed" in n and n["onRed"] not in ON_RED:
            f.append(
                f"{where}: onRed must be one of {', '.join(sorted(ON_RED))} — "
                f"'{n['onRed']}' would silently fall back to a default, which "
                f"weakens the declared failure policy in the permissive "
                f"direction")

        # Isolation is a closed registry for the same reason onRed is: a
        # misspelled mode used to be truthy, compile to a worktree, and read
        # as the isolation the author asked for while providing a different
        # one. 'measure' is a frozen `git archive HEAD` snapshot the node
        # makes itself — the shape for anything that builds, compiles, or
        # measures without meaning to keep the result.
        if "isolation" in n and n["isolation"] not in ISOLATION:
            f.append(
                f"{where}: isolation must be one of "
                f"{', '.join(repr(i) for i in sorted(ISOLATION, key=str))} — "
                f"'{n['isolation']}' is not a mode, and guessing one would "
                f"hand the node a different tree than the author declared")
        if n.get("mutates") and n.get("isolation") == "measure":
            f.append(
                f"{where}: mutates:true cannot combine with isolation:'measure' "
                f"— a mutator's writes are meant to land, and a measure "
                f"snapshot is thrown away by construction. Pick one.")

        # Contract layer: a node without a contract does not run.
        c = n.get("contract")
        if not c:
            f.append(f"{where}: contract required — a node without a contract cannot be verified")
        elif c not in contracts:
            f.append(f"{where}: unknown contract '{c}' (have: {', '.join(sorted(contracts)) or 'none'})")

        # Verification tier.
        tier = n.get("verify", "schema-only")
        m = TIER.match(str(tier))
        if str(tier) == "harness":
            f.append(
                f"{where}: verify 'harness' was removed — it compiled to nothing "
                f"while the spec claimed the node was checked. To gate on the "
                f"harness, mark the producing node mutates:true and add a node "
                f"with independent:true, verifies:'{nid}', and a haltWhen on its "
                f"real exit code"
            )
        elif not m:
            f.append(f"{where}: verify must be schema-only | skeptic:N | panel:N "
                     f"| prove:<gate> | judges:N")
        elif m.group(5):
            seats = int(m.group(5))
            if seats < 1 or seats % 2 == 0:
                f.append(f"{where}: judges:{seats} needs a positive odd number of seats for a strict majority")
            if n.get("onRed", "halt") != "halt":
                f.append(f"{where}: judges:N requires onRed:'halt'; a council without an elected candidate cannot continue")
            if not n.get("decides") or c != "DecisionV1":
                f.append(f"{where}: judges:N requires decides and contract DecisionV1")
            for key in ("foreach", "repeat", "verifyOver", "expectItems", "mutates", "irreversible", "haltWhen", "agentType"):
                if n.get(key):
                    f.append(f"{where}: judges:N cannot combine with {key}; the tier itself emits independent JudgmentV1 seats")
            if n.get("actor", "agent") != "agent":
                f.append(f"{where}: judges:N requires an agent node")
            role_agent = ((ir.get("roles") or {}).get(n.get("role")) or {}).get("agentType")
            if role_agent:
                f.append(f"{where}: judges:N cannot bind a role agentType; its seats return JudgmentV1")
            pred = seen.get(n.get("after")) or {} if isinstance(n.get('after'), str) else {}
            if not pred.get("foreach") or pred.get("repeat") or panel_size(pred) or pred.get("decides"):
                f.append(f"{where}: judges:N must consume an earlier unverified foreach of keyed candidate objects")
            else:
                items = lists.get(pred["foreach"], [])
                keys = [item.get("key") if isinstance(item, dict) else None for item in items]
                if (not keys or any(not isinstance(key, str) or not IDENT.fullmatch(key) or key == "none" for key in keys)
                        or len(set(keys)) != len(keys)):
                    f.append(f"{where}: council candidates need unique lowercase kebab-case keys; 'none' is reserved")
            if "JudgmentV1" not in contracts:
                f.append(f"{where}: judges:N requires the JudgmentV1 contract")
        elif m.group(4):
            # prove:<gate> — the claim is checked against an execution a hook
            # recorded, not against refuters who re-read the code. It only
            # means anything if the gate is a real declared command, so the
            # name is resolved here rather than at run time. This is the
            # `verify: harness` lesson: a tier that resolves to nothing must
            # not compile.
            gate = m.group(4)
            if gates is not None and getattr(gates, "findings", ()):
                f.append(
                    f"{where}: verify prove:{gate} rests on {GATES}, which the "
                    f"witness refuses ({gates.findings[0]}) — nothing can mint the "
                    f"row this node must cite until the manifest is fixed")
            elif gates is None:
                f.append(
                    f"{where}: verify prove:{gate} needs a {GATES} manifest "
                    f"declaring which commands decide things — without one the "
                    f"tier resolves to nothing, which is how 'harness' used to "
                    f"pass while checking nobody")
            elif gate not in gates:
                f.append(
                    f"{where}: verify prove:{gate} names no gate in {GATES} "
                    f"(declared: {', '.join(sorted(gates)) or 'none'})"
                    + (" — prove:ci needs a top-level 'ci' section naming the "
                       "forge and the contexts that decide" if gate == "ci" else ""))
            problem = prove_contract_issue(contracts[c]) if c in contracts else None
            if problem:
                f.append(
                    f"{where}: verify prove:{gate} needs a contract that requires gate, exit, "
                    f"attestId and sha as the shipped ExecutionV1 types them, and '{c}' "
                    f"{problem} — the attestId is what makes the exit code checkable, and "
                    f"the sha is what ties it to a commit")
            if n.get("verifyOver"):
                f.append(f"{where}: verify prove:{gate} verifies the node's own "
                         f"execution, not an array — drop verifyOver")
        else:
            count = m.group(2) or m.group(3)
            if count:
                cnt = int(count)
                if cnt < 1:
                    f.append(f"{where}: verify panel size must be >= 1")
                if m.group(3) and cnt % 2 == 0:
                    f.append(f"{where}: panel:{cnt} is even — majority is undefined; use an odd panel")
                if cnt > 0 and not n.get("verifyOver"):
                    f.append(f"{where}: verify {tier} needs verifyOver naming the array field to verify")

        if n.get("verifyOver") and c in contracts:
            props = contracts[c].get("properties", {})
            if n["verifyOver"] not in props:
                f.append(f"{where}: verifyOver '{n['verifyOver']}' is not a field of {c}")

        # Edge layer: dependencies must already exist (keeps the DAG acyclic
        # and the emission order honest).
        after = n.get("after")
        if after is not None and (not isinstance(after, (str, list)) or isinstance(after, list) and (not after or any(not isinstance(d, str) for d in after) or len(set(str(d) for d in after)) != len(after))):
            f.append(f"{where}: after must be one predecessor id or a nonempty unique list of ids")
        deps = [d for d in after_ids(n) if isinstance(d, str)]
        for dep in deps:
            if dep not in seen:
                f.append(f"{where}: after '{dep}' is not a node defined earlier")
        uses_winner = bool(isinstance(after, str) and judge_size(seen.get(after) or {}) and "winner" in SUBST.findall(str(n.get("prompt", ""))))
        if isinstance(after, list):
            tokens = SUBST.findall(str(n.get('prompt', '')))
            for dep in deps:
                if not any(t == 'prev.' + dep or t.startswith('prev.' + dep + '.') for t in tokens):
                    f.append(f"{where}: after join '{dep}' is never consumed; use {{{{prev.{dep}}}}} or {{{{prev.{dep}.<field>}}}}")
            if 'prev' in tokens:
                f.append(f"{where}: a list after requires named {{{{prev.<id>}}}} projections, not an ambiguous whole prev")
        elif after and not (_uses_prev(n.get("prompt", "")) or uses_winner) and not panel_over_sources(n, ir):
            # Nodes already run in declaration order, so an `after` whose
            # output is never consumed is a phantom edge: it reads as a
            # dependency in the spec and constrains nothing in the run.
            # The exception is a red-team panel node over lens producers:
            # the emitted code reads its sources through this edge, the
            # node's own output is fixed, and making it paste every lens
            # result into its prompt bought the largest prompt in the graph.
            f.append(
                f"{where}: after '{after}' but the prompt never uses {{{{prev}}}} — "
                f"declaration order already sequences nodes, so `after` means "
                f"'consumes that node's contract'. Use {{{{prev}}}} or drop the field"
            )
        if n.get("foreach") and n["foreach"] not in lists:
            f.append(f"{where}: foreach '{n['foreach']}' has no entry under lists")
        if n.get("role") and n["role"] not in roles:
            f.append(f"{where}: role '{n['role']}' is not declared under roles")

        if n.get("haltWhen"):
            if not HALT.match(str(n["haltWhen"])):
                f.append(f"{where}: haltWhen must be '<field> <op> <literal>' (e.g. 'exit != 0')")
            elif HALT.match(str(n['haltWhen'])).group(3) == 'null' and HALT.match(str(n['haltWhen'])).group(2) not in ('==', '!='):
                f.append(f"{where}: null halt comparisons support only == or !=")
            elif panel_size(n):
                # After a panel the node's value is verified items, not its own
                # contract, so the named field is not there to test. Accepting
                # this would emit a halt that can never fire.
                f.append(
                    f"{where}: haltWhen cannot be combined with verify {n.get('verify')} — "
                    f"the node's value after verification is the surviving items, not "
                    f"its contract, so '{n['haltWhen']}' would never fire. Halt on a "
                    f"separate unverified node, or drop the tier"
                )
            elif HALT.match(str(n["haltWhen"])) and c in contracts:
                field = HALT.match(str(n["haltWhen"])).group(1)
                if field not in contracts[c].get("properties", {}):
                    f.append(
                        f"{where}: haltWhen tests '{field}', which is not a field of "
                        f"{c} — the condition could never fire"
                    )
        if "blockAbove" in n:
            if n["blockAbove"] not in RED_TEAM_FOLLOWUP_SEVERITIES:
                f.append(f"{where}: blockAbove must be one of {', '.join(RED_TEAM_FOLLOWUP_SEVERITIES)}; "
                         f"RedTeamV1 refuses a SHIP over HIGH or CRITICAL whatever the setting")
            elif c != "RedTeamV1" or not n.get("haltWhen") or not red_team_sources(n, ir):
                f.append(f"{where}: blockAbove sets what a final red-team gate may ship as follow-ups; it needs "
                         f"contract RedTeamV1, a haltWhen and red-team lens sources upstream")

        # An agentType that RESOLVES to an agent whose declared contract is not
        # this node's is the expensive shape: the name is real, the agent runs,
        # and it answers in a schema the node cannot accept -- so the node dies
        # on a mismatch or, worse, answers about the wrong subject while
        # holding the campaign's only haltWhen. Rejected here because it is
        # provable. An UNRESOLVABLE name is only warned about (see warnings()),
        # since agents also come from installed plugins and built-in types that
        # this compiler cannot enumerate, and rejecting on a partial view would
        # refuse valid IR.
        want_agent = n.get("agentType") or (
            (ir.get("roles") or {}).get(n.get("role"), {}) or {}).get("agentType")
        if want_agent and (agents or {}).get(want_agent):
            declared = agents[want_agent].get("contract")
            if declared == "prose" and n.get("contract"):
                f.append(
                    f"{where}: agentType '{want_agent}' answers in a report, not "
                    f"in a contract, but this node is contracted to "
                    f"'{n['contract']}' — it would die on the schema or answer "
                    f"about the wrong subject. Bind an agent that produces "
                    f"{n['contract']}, or park this check outside the graph."
                )
            elif declared and declared != "prose" and n.get("contract") \
                    and declared != n["contract"]:
                f.append(
                    f"{where}: agentType '{want_agent}' declares contract "
                    f"'{declared}', but this node is contracted to "
                    f"'{n['contract']}' — that agent cannot produce this node's "
                    f"schema. Bind an agent that can, or change the node's "
                    f"contract to match."
                )

        hon = n.get("honors") or []

        # {{prev}} is only meaningful with a declared predecessor; otherwise
        # the node is reading state no edge delivers to it.
        if _uses_prev(n.get("prompt", "")) and not n.get("after"):
            f.append(f"{where}: prompt uses {{{{prev}}}} but declares no 'after' — hidden coupling")

        # Substitution tokens must resolve to something actually in scope for
        # this node, or the graph compiles clean and dies at launch on a
        # ReferenceError.
        bound = {"A", "campaign"}
        if n.get("after"):
            bound.add("prev")
            if isinstance(n['after'], str) and judge_size(seen.get(n["after"]) or {}):
                bound.add("winner")
        if n.get("foreach"):
            bound.update({"item", "i"})
        if n.get("repeat") and "until" not in n["repeat"]:
            bound.add("seen")
        if nid in repair_scoped:
            bound.update({"roundDir", "lastCheck"})
        # Both fields the emitter interpolates must be checked, or the
        # validator blesses a token the emitter renders into executable
        # position. release.instructions became a `${...}` site when it
        # moved to js_template; unchecked, {{process.env.X}} in operator
        # prose compiled clean and read a secret into the advisor prompt,
        # the provenance note and the run log. Same rule, same message,
        # named by whichever field carried the token.
        subst_sites = [("prompt", str(n.get("prompt", "")))]
        if "haltReason" in n:
            subst_sites.append(("haltReason", str(n["haltReason"])))
        rel_block = n.get("release") or {}
        if rel_block.get("instructions") is not None:
            subst_sites.append(("release.instructions",
                                str(rel_block["instructions"])))
        for site, site_text in subst_sites:
            site_bound = bound if site != "haltReason" else {"A", "campaign", "prev"}
            if site == "haltReason" and "{{" in SUBST.sub("", site_text):
                f.append(f"{where}: haltReason contains an unsupported substitution token")
            for tok in SUBST.findall(site_text):
                root = tok.split(".")[0].split("[")[0]
                if root == "winner" and tok != "winner":
                    f.append(f"{where}: {site} supports the whole {{{{winner}}}} candidate, not projections")
                    continue
                if site == "haltReason" and ((root == "A" and not re.fullmatch(r"A(?:\.[A-Za-z_][A-Za-z0-9_]*)*", tok)) or (root == "campaign" and tok != "campaign")):
                    f.append(f"{where}: haltReason uses unsupported path {{{{{tok}}}}}; use dotted argument fields or the scalar campaign")
                    continue
                if root == "roundDir" and tok != "roundDir":
                    f.append(f"{where}: {site} roundDir is a path, not a projected object")
                    continue
                if root == "decisions":
                    # Scoped per id on purpose: honoring one decision must not
                    # hand the node every decision the campaign ever made.
                    want = tok.split(".", 1)[1] if "." in tok else ""
                    if want not in (hon or []):
                        f.append(
                            f"{where}: {site} uses {{{{{tok}}}}} but '{want}' is not "
                            f"in this node's honors — name it there, so what binds "
                            f"this node is declared rather than implied"
                        )
                    continue
                # {{prev.<field>}} projects one field of the predecessor's
                # contract instead of pasting the whole object — the cheapest
                # form of compress-before-reason. It used to pass this check on
                # its root and emit `${prev.<field>}` with no JS binding: a
                # graph that compiled clean and died at launch, which is the
                # precise failure this scope check exists to prevent. So the
                # token is validated all the way down, and emission binds it.
                if root == "prev" and "prev" in site_bound and tok != "prev":
                    if isinstance(after, list) and site != 'haltReason':
                        parts = tok.split('.')
                        if len(parts) not in (2, 3) or parts[1] not in deps or '[' in tok:
                            f.append(f"{where}: {site} requires prev.<predecessor id> or prev.<predecessor id>.<field> for a join")
                        elif len(parts) == 3:
                            pred = seen.get(parts[1]) or {}
                            if result_shape(pred) != 'object' or parts[2] not in contracts.get(pred.get('contract'), {}).get('properties', {}):
                                f.append(f"{where}: {site} {{{{{tok}}}}} does not name a field on that predecessor's object contract")
                        continue
                    if "[" in tok or tok.count(".") != 1:
                        f.append(
                            f"{where}: {site} uses {{{{{tok}}}}} — only "
                            f"{{{{prev}}}} or a single-hop {{{{prev.<field>}}}} "
                            f"is supported")
                    else:
                        pred = n if site == "haltReason" else (seen.get(after) or {})
                        field = tok.split(".", 1)[1]
                        shape = "object" if site == "haltReason" else result_shape(pred)
                        if shape != "object":
                            yields = ("a flat array of judged items"
                                      if shape == "items"
                                      else "an array of contract objects")
                            f.append(
                                f"{where}: {site} uses {{{{{tok}}}}} but "
                                f"'{after}' yields {yields}, not its contract "
                                f"object — consume {{{{prev}}}} whole, or put a "
                                f"reduce node between them")
                        else:
                            pc = pred.get("contract")
                            if pc in contracts and field not in contracts[pc].get(
                                    "properties", {}):
                                f.append(
                                    f"{where}: {site} uses {{{{{tok}}}}} but "
                                    f"'{field}' is not a field of {pc} — it "
                                    f"would interpolate null at launch")
                    continue
                if root not in site_bound:
                    f.append(
                        f"{where}: {site} uses {{{{{tok}}}}} but '{root}' is not in "
                        f"scope for this node (available: {', '.join(sorted(site_bound))}) — "
                        f"it would compile clean and throw at launch"
                    )

        # Discovery loops: unknown-size work needs a dry rule, a hard round
        # ceiling, and a dedup key, or it either never converges or never ends.
        rep = n.get("repeat")
        if "{{seen}}" in str(n.get("prompt", "")) and not rep:
            f.append(f"{where}: prompt uses {{{{seen}}}} but declares no 'repeat' block")
        if rep is not None:
            if not isinstance(rep, dict):
                f.append(f"{where}: repeat must be an object")
            elif "until" in rep:
                f += validate_repair(n, seen, ir, contracts)
            else:
                if "severityFloor" in rep:
                    f.append(f"{where}: repeat.severityFloor requires repeat.until")
                if "integrate" in rep:
                    f.append(f"{where}: repeat.integrate requires repeat.until")
                dry = rep.get("untilDryRounds")
                mx = rep.get("maxRounds")
                if not isinstance(dry, int) or dry < 1:
                    f.append(f"{where}: repeat.untilDryRounds must be an integer >= 1")
                if not isinstance(mx, int) or mx < 1:
                    f.append(f"{where}: repeat.maxRounds must be an integer >= 1 — an unbounded discovery loop has no halt condition")
                if isinstance(dry, int) and isinstance(mx, int) and dry > mx:
                    f.append(f"{where}: repeat.untilDryRounds ({dry}) exceeds maxRounds ({mx}); the dry rule can never fire")
                keys = rep.get("dedupeBy")
                if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
                    f.append(f"{where}: repeat.dedupeBy must be a non-empty list of field names — without a key the loop re-finds the same items forever")
                elif not n.get("verifyOver"):
                    f.append(f"{where}: repeat needs verifyOver naming the array field being discovered")
                elif c in contracts:
                    item_props = (
                        contracts[c].get("properties", {})
                        .get(n["verifyOver"], {})
                        .get("items", {})
                        .get("properties", {})
                    )
                    for k in keys:
                        if item_props and k not in item_props:
                            f.append(f"{where}: repeat.dedupeBy '{k}' is not a field of {c}.{n['verifyOver']} items")
                classes = rep.get("classBy")
                if classes is not None:
                    if not isinstance(classes, list) or not classes or not all(isinstance(k, str) and k for k in classes):
                        f.append(f"{where}: repeat.classBy must be a non-empty list of item field names")
                    elif not n.get("verifyOver"):
                        f.append(f"{where}: repeat.classBy needs verifyOver")
                    elif c in contracts:
                        props = contracts[c].get("properties", {}).get(n["verifyOver"], {}).get("items", {}).get("properties", {})
                        for key in classes:
                            if key not in props:
                                f.append(f"{where}: repeat.classBy '{key}' is not a field of {c}.{n['verifyOver']} items")
                    if isinstance(n.get("memory"), dict) and "classBy" in n["memory"] and n["memory"]["classBy"] != classes:
                        f.append(f"{where}: memory.classBy must agree with repeat.classBy")
                if "reframeAfter" in rep:
                    threshold = rep["reframeAfter"]
                    if not classes:
                        f.append(f"{where}: repeat.reframeAfter requires repeat.classBy")
                    if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 2:
                        f.append(f"{where}: repeat.reframeAfter must be an integer >= 2")

        # Lessons: what this node contributes to, and reads from, across
        # runs. Both directions are declared, because a sweep that silently
        # inherited state would be unreadable from the IR alone.
        mem = n.get("memory")
        if mem is not None:
            f += _unknown(f"{where} memory", mem, MEMORY_FIELDS)
            if not isinstance(mem, dict):
                f.append(f"{where}: memory must be an object")
            elif not mem.get("seed") and not mem.get("emit"):
                f.append(
                    f"{where}: memory declares neither seed nor emit — an empty "
                    f"block reads as configured and does nothing")
            else:
                for side in ("seed", "emit"):
                    tag = mem.get(side)
                    if tag is not None and not (isinstance(tag, str) and IDENT.match(tag)):
                        f.append(f"{where}: memory.{side} must be a lowercase "
                                 f"kebab-case tag")
                if mem.get("seed") and not n.get("repeat"):
                    f.append(
                        f"{where}: memory.seed without a repeat block — the seed "
                        f"feeds a discovery sweep's seen-list, and a node that "
                        f"runs once has nowhere to put it")
                if mem.get("emit"):
                    if not panel_size(n):
                        f.append(
                            f"{where}: memory.emit needs a verification tier "
                            f"(skeptic:N or panel:N) — a lesson's worth is its "
                            f"verdict and the objection behind it, and filing "
                            f"unjudged output would promote a well-formed guess "
                            f"to institutional knowledge")
                    if not n.get("verifyOver"):
                        f.append(
                            f"{where}: memory.emit needs verifyOver naming the "
                            f"array of items to file as lessons")
                    elif c in contracts:
                        item_props = (
                            contracts[c].get("properties", {})
                            .get(n["verifyOver"], {})
                            .get("items", {})
                            .get("properties", {})
                        )
                        if item_props and "claim" not in item_props:
                            f.append(
                                f"{where}: memory.emit needs {c}.{n['verifyOver']} "
                                f"items to carry a 'claim' — a lesson without one "
                                f"is a row no later sweep can act on")
                key = mem.get("key")
                if key is not None and n.get("repeat"):
                    f.append(
                        f"{where}: memory.key with a repeat block — the dedupe "
                        f"identity is already declared as repeat.dedupeBy, and two "
                        f"spellings of one key is how they drift apart")
                elif mem.get("emit") and not n.get("repeat"):
                    if not isinstance(key, list) or not key or not all(
                            isinstance(k, str) and k for k in key):
                        f.append(
                            f"{where}: memory.emit on a node with no repeat block "
                            f"needs memory.key — the cross-run identity of a lesson "
                            f"cannot be implicit")
                    elif c in contracts and n.get("verifyOver"):
                        item_props = (
                            contracts[c].get("properties", {})
                            .get(n["verifyOver"], {})
                            .get("items", {})
                            .get("properties", {})
                        )
                        for k in key:
                            if item_props and k not in item_props:
                                f.append(
                                    f"{where}: memory.key '{k}' is not a field of "
                                    f"{c}.{n['verifyOver']} items")
                # The class: a second, coarser identity carried beside the
                # instance key. The instance key answers "is this the same
                # finding"; every field it can be built from names a defect's
                # LOCATION or its WORDING, so one defect shape recurring in
                # three places produces three keys and reads as three lessons.
                # The class answers "is this the same SHAPE", and it is
                # declared rather than inferred: a class guessed from claim
                # similarity would collapse unrelated lessons, and a gate that
                # fires on everything is one people learn to skim.
                # The absence of a class is a DECISION, not a default. Every
                # field the instance key can be built from names a defect's
                # location or its wording, so one shape recurring in three
                # places files as three unrelated lessons — the measured
                # history did exactly that. A node that files lessons either
                # declares its class or declares, with `null`, that its
                # lessons have none; silence is the forgot-to-declare hole
                # this same gate exists to kill.
                cls = mem.get("classBy")
                if "classBy" not in mem:
                    if mem.get("emit"):
                        f.append(
                            f"{where}: memory.emit without a classBy decision "
                            f"— an instance key names a defect's location, so "
                            f"a shape recurring in three places files as three "
                            f"unrelated lessons. Declare classBy (the item "
                            f"field naming the SHAPE) or classBy: null to "
                            f"state these lessons have no class")
                elif cls is None:
                    if not mem.get("emit"):
                        f.append(
                            f"{where}: memory.classBy without memory.emit — a "
                            f"class on a node that files nothing groups nothing")
                else:
                    if not isinstance(cls, list) or not cls or not all(
                            isinstance(k, str) and k for k in cls):
                        f.append(
                            f"{where}: memory.classBy must be a non-empty list "
                            f"of field names — the class is declared by the "
                            f"finder, never inferred from the claim")
                    elif not mem.get("emit"):
                        f.append(
                            f"{where}: memory.classBy without memory.emit — a "
                            f"class on a node that files nothing groups nothing")
                    elif c in contracts and n.get("verifyOver"):
                        item_props = (
                            contracts[c].get("properties", {})
                            .get(n["verifyOver"], {})
                            .get("items", {})
                            .get("properties", {})
                        )
                        for k in cls:
                            if item_props and k not in item_props:
                                f.append(
                                    f"{where}: memory.classBy '{k}' is not a "
                                    f"field of {c}.{n['verifyOver']} items")
                pri = mem.get("priors")
                if pri is not None:
                    if pri is not True:
                        f.append(
                            f"{where}: memory.priors must be literally true — "
                            f"its budget (5 killed claims, 400 chars each) is "
                            f"fixed, so declare it or leave it out")
                    else:
                        if not mem.get("seed"):
                            f.append(
                                f"{where}: memory.priors without memory.seed — "
                                f"the priors are the seed tag's killed lessons, "
                                f"and a node that seeds nothing loads none")
                        if not panel_size(n):
                            f.append(
                                f"{where}: memory.priors needs a verification "
                                f"tier (skeptic:N or panel:N) — priors are "
                                f"addressed to refuters, and a node with no "
                                f"panel has nobody to tell")

        # Self-report invariant. A node that changes the tree cannot be the
        # node that certifies the change; some later independent node must
        # verify it. This is the feature.graph.js bug, promoted to a rule.
        if n.get("mutates"):
            verifiers = [
                o for o in nodes
                if o.get("independent") and o.get("verifies") == nid
            ]
            if not verifiers:
                f.append(
                    f"{where}: mutates the tree but no node with independent:true "
                    f"verifies:'{nid}' — a mutator may not certify its own work"
                )
        # Decisions. DesignV1 has summary/plan/files/risks and none of them
        # is *the choice*, so a frozen architectural decision had to be
        # smuggled into free text and the rejected alternatives had nowhere
        # to go at all. A decision that overturns the prior is precisely the
        # one a fresh context re-decides the other way, and when the
        # parameter freezes at genesis that re-decision is unrecoverable.
        if n.get("decides"):
            if c != "DecisionV1":
                f.append(
                    f"{where}: decides requires contract DecisionV1 (has '{c}') "
                    f"— the record is the point, not the prose around it"
                )
            if not IDENT.match(str(n["decides"])):
                f.append(f"{where}: decides id must be lowercase kebab-case")
            if n["decides"] in imports:
                f.append(
                    f"{where}: decides '{n['decides']}', which this campaign "
                    f"imports — an imported decision is frozen, and re-deciding "
                    f"it here is exactly the silent overturn imports exist to "
                    f"prevent; drop the import or rename the decision")
            if n["decides"] in decided:
                f.append(f"{where}: decides '{n['decides']}' is already decided by "
                         f"node '{decided[n['decides']]}'")
            else:
                decided[n["decides"]] = nid
        if n.get("honors") is not None:
            if not isinstance(n["honors"], list) or not all(
                    isinstance(h, str) for h in n["honors"]):
                f.append(f"{where}: honors must be a list of decision ids")
            else:
                for h in hon:
                    if h not in decided and h not in imports:
                        f.append(
                            f"{where}: honors '{h}' is neither decided by an "
                            f"earlier node nor listed under imports — a decision "
                            f"this node cannot see cannot bind it"
                        )
                    # Same rule as `after`: a declared dependency the prompt
                    # never reads is a phantom. It looks binding in the spec
                    # and constrains nothing in the run, which is worse than
                    # not declaring it — a reader would believe it held.
                    if ("{{decisions." + h + "}}") not in str(n.get("prompt", "")):
                        f.append(
                            f"{where}: honors '{h}' but the prompt never uses "
                            f"{{{{decisions.{h}}}}} — the decision would not reach "
                            f"the agent, so nothing would be bound by it"
                        )

        # Actors. The engine had two responses to a node it could not
        # complete — halt the campaign, or drop the item and march on with a
        # null — and no third state for "this one is blocked, work the other
        # branches". Every real delivery has nodes only a human or a third
        # party can execute.
        actor = n.get("actor", "agent")
        if actor not in ACTORS:
            f.append(f"{where}: actor must be one of {', '.join(sorted(ACTORS))}")
        if actor != "agent":
            rel = n.get("release")
            if not isinstance(rel, dict):
                f.append(
                    f"{where}: actor '{actor}' needs a release block — a node no "
                    f"agent can run is a dead stop unless it says what unblocks it"
                )
            else:
                if not str(rel.get("instructions", "")).strip():
                    f.append(
                        f"{where}: release.instructions required — this text is "
                        f"the entire message the blocked human gets"
                    )
                # Parking is a last resort, not a first response. Most things
                # that feel human-only are not: a CLI, an API, or a headless
                # browser does them. Naming what was ruled out is the cheapest
                # way to stop a node being parked out of habit.
                if not str(rel.get("whyNotAgent", "")).strip():
                    f.append(
                        f"{where}: release.whyNotAgent required — say what makes "
                        f"this impossible for an agent (key material it must not "
                        f"hold, legal authority, physical possession, another "
                        f"party's action), because a step a CLI or a headless "
                        f"browser could do should not be parked on a person"
                    )
                pc = rel.get("proofContract")
                if not pc:
                    f.append(f"{where}: release.proofContract required")
                elif pc not in contracts:
                    f.append(f"{where}: release.proofContract '{pc}' is not a known contract")
                elif c and pc != c:
                    f.append(
                        f"{where}: release.proofContract '{pc}' differs from the "
                        f"node's contract '{c}' — the node yields exactly what the "
                        f"operator pastes, so downstream would be promised a shape "
                        f"the release can never produce"
                    )
            for bad in ("mutates", "irreversible", "foreach", "repeat", "verify",
                        "onRed"):
                if n.get(bad) and not (bad == "verify" and n.get(bad) == "schema-only"):
                    f.append(
                        f"{where}: actor '{actor}' cannot be combined with "
                        f"'{bad}' — no agent runs this node, so there is nothing "
                        f"for it to isolate, fan out, verify, or fail; a parked "
                        f"node blocks, and blocking already has its own policy"
                    )
        wake = n.get("wake")
        if wake is not None:
            if actor == "agent":
                f.append(
                    f"{where}: wake is only meaningful with actor human or "
                    f"third-party — an agent node is not waiting on anyone"
                )
            if not isinstance(wake, dict):
                f.append(f"{where}: wake must be an object")
            else:
                if not str(wake.get("check", "")).strip():
                    f.append(
                        f"{where}: wake.check required — a poll with no predicate "
                        f"never fires, and the node waits forever"
                    )
                ev = wake.get("everyMinutes")
                if not isinstance(ev, int) or ev < 1:
                    f.append(f"{where}: wake.everyMinutes must be an integer >= 1")

        # Irreversible effects. `mutates` buys worktree isolation, which is
        # real containment for a filesystem write and none at all for a chain
        # write — the same marker covering "edit a test file" and "mint a
        # one-shot NFT" reads as protection it does not provide.
        if n.get("irreversible"):
            if n.get("foreach"):
                f.append(
                    f"{where}: irreversible cannot be combined with foreach — "
                    f"a fan-out of unrepeatable effects under one confirmation "
                    f"authorizes N ceremonies by naming one. Declare each"
                )
            if n.get("repeat"):
                f.append(
                    f"{where}: irreversible cannot be combined with repeat — "
                    f"a discovery loop re-fires its node by design"
                )
            # The adversarial gate has to be ordered BEFORE the effect. A
            # verifier that runs after cannot un-mint an NFT.
            guards = [
                o for o in seen.values()
                if o.get("independent") and o.get("haltWhen") and o.get("verifies")
                and (not lane_graph or o.get('id') in ancestors(n, by_id))
            ]
            if not guards:
                f.append(
                    f"{where}: irreversible but no earlier node with "
                    f"independent:true, verifies:'<node>' and a haltWhen — the "
                    f"gate must be ordered before the effect, because a verifier "
                    f"that runs afterwards cannot undo it"
                )
            elif gates and not any(prove_gate(o) for o in guards):
                # The ordering invariant was sound in structure and hollow in
                # fidelity: the guard runs the harness and then types its own
                # exit code into a contract, so the integer standing between a
                # campaign and an unrepeatable chain write was a transcription.
                # Where the repo has declared its gates, that is no longer the
                # cheapest available shape, so it is no longer an allowed one.
                f.append(
                    f"{where}: irreversible, and the gate ordered before it "
                    f"({', '.join(sorted(o['id'] for o in guards))}) reports its "
                    f"own exit code. This repo declares gates in {GATES}, so the "
                    f"guard must use verify prove:<gate> and contract "
                    f"ExecutionV1 — an effect nobody can undo may not rest on a "
                    f"number the node that ran it typed by hand. A gate longer "
                    f"than one tool call runs through attest.py --run and "
                    f"--await; CI's own statuses are prove:ci"
                )
            for package, lane in getattr(gates, "deployed", {}).items():
                required_gate = lane["gate"]
                checked = [o for o in guards if prove_gate(o) == required_gate
                           and HALT.match(str(o.get("haltWhen", "")))
                           and halt_parts(o) == ("exit", "!==", "0")]
                if not checked:
                    f.append(f"{where}: irreversible requires an earlier independent prove:{required_gate} "
                             f"guard for deployed.{package}, with haltWhen 'exit != 0' — "
                             "every production dependency lane must pass before the effect")
            if "confirm" not in (ir.get("requiredArgs") or []):
                f.append(
                    f"{where}: irreversible requires 'confirm' in requiredArgs — "
                    f"the run must refuse to start unless a human named this node "
                    f"in --confirm, not merely launched the campaign"
                )
        if n.get("verifies"):
            if n["verifies"] not in seen and n["verifies"] != nid:
                f.append(f"{where}: verifies '{n['verifies']}' is not a node defined earlier")
            if n["verifies"] == nid:
                f.append(f"{where}: cannot verify itself")
            if not n.get("independent"):
                f.append(f"{where}: verifies '{n['verifies']}' but is not marked independent:true")
            if replay_features(ir, embedded_args) and n['verifies'] not in ancestors(n, by_id):
                f.append(f"{where}: a lane/replay verifier must declare its producer as an after ancestor; verifies alone does not bind replay ancestry")
            producer = by_id.get(n['verifies']) or {}
            expected_target = branch_target(producer) if producer.get('pushes') else None
            actual_target = branch_target(n, by_id)
            if valid_branch_target(expected_target) and valid_branch_target(actual_target):
                try:
                    if push_identity(expected_target, repository_root) != push_identity(actual_target, repository_root):
                        f.append(f"{where}: gate repository/branch differs from the pushes target of the producer it verifies")
                except ValueError as exc:
                    f.append(f"{where}: cannot bind the verifying gate to its pushed ref: {exc}")
        seen[nid] = n

    for loop in repair_nodes:
        for owned in repair_owned({'nodes': [loop]}) | {loop.get('verifies')}:
            if owned in by_id and by_id[owned].get('lane') != loop.get('lane'):
                f.append(f"node '{loop.get('id')}': fixer, checker and integration nodes must stay inside one lane")

    # Budget layer: fan-out must fit the declared ceiling.
    budget = ir.get("budget") or {}
    max_nodes = budget.get("maxNodes")
    planned = plan_node_count(ir)
    if max_nodes is not None and planned > max_nodes:
        f.append(
            f"budget: graph plans {planned} agent calls but budget.maxNodes is "
            f"{max_nodes} — raise the ceiling or shrink the fan-out"
        )
    if max_nodes is None:
        f.append("budget.maxNodes: required — an unbounded graph has no halt condition")
    # The cost ceiling. maxNodes stays as the fan-out guardrail; this is the
    # number anyone actually cares about, denominated in what the bill is.
    ttl = budget.get("cacheTtl")
    if ttl is not None and ttl not in CACHE_TTLS:
        f.append(
            f"budget.cacheTtl must be one of {', '.join(sorted(CACHE_TTLS))} — "
            f"'{ttl}' names no prompt-cache lifetime the runtime offers, and an "
            f"unknown value would price every hop as warm while nothing is")
    context_cap = budget.get('repairContextBytes', REPAIR_CONTEXT_BYTES)
    if type(context_cap) is not int or not 1 <= context_cap <= 1048576:
        f.append('budget.repairContextBytes must be an integer from 1 to 1048576 UTF-8 bytes')
    cap = budget.get("maxEstimatedTokens")
    if cap is not None:
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            f.append("budget.maxEstimatedTokens must be a positive integer")
        elif ttl is None or ttl in CACHE_TTLS:
            est = estimate_tokens(ir, contracts, specification, embedded_args)
            if est["total"] > cap:
                f.append(
                    f"budget: the graph is estimated at ~{est['total']:,} tokens "
                    f"({est['calls']} agent call(s), {est['cold']} cold prefill(s), "
                    f"prompt-cache TTL {est['ttl']}) but budget.maxEstimatedTokens "
                    f"is {cap:,} — lower effort where it buys nothing, put "
                    f"same-effort work together so the prefix stays warm, declare "
                    f"cacheTtl '1h' if the session provides it, or raise the "
                    f"ceiling on purpose")
    return f


def red_team_sources(n, ir):
    """Lens producers on the declared path into a red-team gate."""
    by_id = {x.get("id"): x for x in ir.get("nodes", [])}
    found, visited = [], set()
    def visit(current):
        deps = after_ids(current) or ([(current.get('reduce') or {}).get('from')] if current.get('reduce') else [])
        for dep in deps:
            if dep in visited or dep not in by_id:
                continue
            visited.add(dep)
            producer = by_id[dep]
            if producer.get('contract') == 'RedTeamV1' and producer.get('foreach'):
                found.append(dep)
            visit(producer)
    visit(n)
    return found


# What a final red-team gate's blockAbove may name. A claim the refuters confirm at or
# below it may ship as a follow-up; nothing may ship above MEDIUM.
RED_TEAM_FOLLOWUP_SEVERITIES = ("LOW", "MEDIUM")


def red_team_followup_preamble(block_above):
    allowed = " or ".join(RED_TEAM_FOLLOWUP_SEVERITIES[:RED_TEAM_FOLLOWUP_SEVERITIES.index(block_above) + 1])
    return (f"FOLLOW-UP THRESHOLD blockAbove {block_above}. You may return SHIP while claims every refuter confirmed "
            f"survive, but only claims rated {allowed}, and only when nothing else blocks. A surviving claim's severity is the "
            "worst of its own, its restatements' and each confirming refuter's rating in the surviving rows; never lower it. "
            "List each surviving claim in followups with that severity, its target, the finding, exploit_path, minimal_fix and "
            "class copied from the row so it keys to the same claim, and a reproduction command; keep each in findings at the "
            f"same severity. A claim above {block_above}, an unverified or divided claim, a dead or missing lens, sampler or "
            "refuter, a coverage gap or a snapshot mismatch is still BLOCK. The recorder files each follow-up for a later "
            "run to fix test-first.\n")


# The four fields a shipped RedTeamV1 finding always carries. All prose but
# the severity: two reviewers who see one defect word it twice.
RED_TEAM_PROSE_KEY = ("severity", "finding", "exploit_path", "minimal_fix")


def red_team_key(n, ir):
    """The claim identity a red-team panel judges by, or None for exact text.

    A `reduce` with `dedupeBy` between the lenses and the panel is the
    graph author's statement of when two findings are one defect. The
    panel used to ignore it and key every raw lens claim on its exact
    text, so the reduce changed what the collector read and nothing about
    what was refuted. The walk stops at the lenses: a reduce upstream of
    them dedupes what the lenses were given, and says nothing about their
    own findings.
    """
    by_id = {x.get("id"): x for x in ir.get("nodes", [])}
    seen, pending = set(), [n]
    while pending:
        current = pending.pop(0)
        for dep in after_ids(current) + ([(current.get("reduce") or {}).get("from")] if is_reduce(current) else []):
            producer = by_id.get(dep)
            if not producer or dep in seen:
                continue
            seen.add(dep)
            if producer.get("contract") == "RedTeamV1" and producer.get("foreach"):
                continue
            if not red_team_sources(producer, ir):
                # A branch the lenses do not feed, reached by a second path.
                continue
            keys = (producer.get("reduce") or {}).get("dedupeBy") if is_reduce(producer) else None
            if isinstance(keys, list) and keys and all(isinstance(k, str) and k for k in keys):
                return list(keys)
            pending.append(producer)
    return None


def panel_over_sources(n, ir):
    """A RedTeamV1 panel node whose claims come from lens producers upstream."""
    return bool(not is_reduce(n) and n.get("contract") == "RedTeamV1" and panel_size(n)
                and n.get("verifyOver") and not n.get("foreach") and red_team_sources(n, ir))


def warnings(ir, agents=None, specification=None, gates=None):
    """Non-blocking findings: shapes that compile but will predictably
    disappoint. Returned separately from validate() so they inform without
    refusing to build."""
    w = []
    by_id = {x.get("id"): x for x in ir.get("nodes") or [] if isinstance(x, dict)}
    ceiling = (ir.get("budget") or {}).get("maxNodes")
    for node in ir.get("nodes") or []:
        if not isinstance(node, dict) or not prove_gate(node) or node.get("sameShaAs"):
            continue
        waits_on = ancestors(node, by_id)
        # A node that commits after the earlier gate read its commit moves the
        # commit by design: the second gate judges what the first never saw.
        # That is any committing node this gate waits on and the earlier one
        # did not, whether it sits between the two or beside the first.
        commits = {mid for mid in waits_on if (by_id.get(mid) or {}).get("mutates")}
        earlier = [nid for nid in waits_on if prove_gate(by_id.get(nid) or {})
                   and not commits - ancestors(by_id[nid], by_id)]
        if earlier:
            first = next(x.get("id") for x in ir["nodes"] if x.get("id") in earlier)
            w.append(
                f"node '{node.get('id', '?')}': a second attested gate after '{first}' with no sameShaAs. "
                f"Each gate resolves its commit when it runs, so a branch that moves between them is "
                f"certified at two heads and the run still records COMPLETE. Add "
                f"\"sameShaAs\": \"{first}\" to halt when the two commits differ.")
    parks = {x.get("id") for x in ir.get("nodes") or [] if isinstance(x, dict) and x.get("actor", "agent") != "agent"}
    for node in ir.get("nodes") or []:
        if (isinstance(node, dict) and node.get("contract") == "RedTeamV1" and node.get("foreach")
                and node.get("resume") != "never"
                # Where the field would be refused there is nothing to advise.
                and not parks - ancestors(node, by_id)
                and node not in repair_loops(ir) and node.get("id") not in repair_owned(ir)):
            w.append(
                f"node '{node.get('id', '?')}': a red-team fan-out a resume can pass. Replay is the longest "
                f"unchanged prefix of calls, so after one dead lens every later lens runs again and the review "
                f"is rolled a second time under one record. Add \"resume\": \"never\" to refuse a resume of "
                f"any run that started it; prose in a prompt does not hold.")
    for node in ir.get("nodes") or []:
        if not isinstance(ceiling, int) or isinstance(ceiling, bool) or not panel_over_sources(node, ir):
            continue
        lenses = sum(len((ir.get("lists") or {}).get((by_id.get(sid) or {}).get("foreach"), []))
                     for sid in red_team_sources(node, ir))
        key = red_team_key(node, ir)
        if lenses < 2 or (key and not set(key) & set(RED_TEAM_PROSE_KEY[1:])):
            continue
        refuters, expected = panel_size(node), node.get("expectItems")
        worst = (f"at expectItems {expected} that is {lenses * expected * refuters} refuter calls "
                 if isinstance(expected, int) and not isinstance(expected, bool)
                 else f"each defect is {lenses * refuters} refuter calls ")
        w.append(
            f"node '{node.get('id', '?')}': {lenses} lenses feed a panel:{refuters} whose claims are keyed on "
            f"{'prose (dedupeBy ' + ', '.join(key) + ')' if key else 'their exact text'}, so one defect every lens "
            f"words differently is {lenses} claims; {worst}against budget.maxNodes {ceiling}, and a run that "
            f"spends the ceiling ends BUDGET-EXHAUSTED before the verdict. Put a reduce between the lenses and "
            f"the panel whose dedupeBy names structured fields (RedTeamV1 findings carry target and class for "
            f"this), or size maxNodes for lenses times defects.")
    for node in ir.get('nodes') or []:
        if SUBST.findall(str(node.get("prompt", ""))).count("prev") > 1:
            w.append(f"node '{node.get('id', '?')}': whole {{{{prev}}}} expands more than once; project only the needed fields")
        if node.get('verify', 'schema-only') != 'schema-only' or not re.match(r'^exit\s', str(node.get('haltWhen', ''))):
            continue
        for name, command in getattr(gates, 'commands', {}).items():
            if command and command in node.get('prompt', ''):
                w.append(f"node '{node.get('id', '?')}': schema-only exit gate runs declared gate '{name}' verbatim; use verify: prove:{name} so failures and reruns are witnessed")
    if any(n.get("mutates") or n.get("irreversible") for n in ir.get("nodes") or []) and not ir.get("authorizedBy"):
        w.append("mutating graph has no authorizedBy recorded ruling; launch only from the operator's run command or go for this graph")
    for check in ((specification or {}).get("packet") or {}).get("checks", []):
        if "scopeRef" not in check and re.fullmatch(r"[^\s#]+\.[a-zA-Z0-9]+", str(check.get("scope", ""))):
            w.append(f"check '{check.get('id', '?')}': scope is a bare path ({check['scope']}); use a repo-relative path#/pointer so the binding text is resolved and frozen")
    prior = []
    for n in ir.get("nodes") or []:
        if n.get("irreversible"):
            guards = [x for x in prior if x.get("contract") == "RedTeamV1" and x.get("independent") and x.get("haltWhen")]
            counts = [sum(len((ir.get("lists") or {}).get(next(y for y in prior if y.get("id") == sid).get("foreach"), [])) for sid in red_team_sources(g, ir))
                      or len((ir.get("lists") or {}).get(g.get("foreach"), [None])) for g in guards]
            if counts and max(counts) <= 1:
                w.append(f"node '{n.get('id')}': irreversible effect's only RedTeamV1 guard is a single-agent review; use a multi-lens fan-out and independent refuters for broad changes")
        prior.append(n)
        nid = n.get("id", "?")
        # A bad agentType fails at the worst possible node: `agent type not
        # found` is raised at the spawn, so a gate late in the graph pays for
        # it only after everything upstream has run. The compiler cannot close
        # the agent namespace -- plugins and built-in types are outside its
        # view -- so this names the risk before the first spawn instead of
        # refusing IR that may be perfectly valid.
        want = n.get("agentType") or (
            (ir.get("roles") or {}).get(n.get("role"), {}) or {}).get("agentType")
        if want and agents is not None and want not in agents:
            w.append(
                f"node '{nid}': agentType '{want}' does not resolve to any agent "
                f"this compiler can see. That is not proof it is missing — "
                f"plugins and built-in types are outside its view — but if it "
                f"is, the graph dies at this node's spawn after everything "
                f"upstream has run. Confirm it is registered in this session."
            )
        # A fan-out that builds or measures against a SHARED working tree makes
        # every number a function of what the siblings are doing, and the
        # failure is silent: each node exits 0 with a confident figure. The
        # compiler cannot know what a prompt really does, so this names the
        # risk on the words that usually mean it, without refusing the IR.
        if n.get("foreach") and not n.get("isolation") and not n.get("mutates"):
            if re.search(r"\b(build|compile|measure|benchmark|bytes?|size|price)\b",
                         str(n.get("prompt", "")), re.I):
                w.append(
                    f"node '{nid}': this fan-out looks like it builds or measures, "
                    f"and its workers share ONE working tree — each measurement "
                    f"becomes a function of what every sibling is doing, silently. "
                    f"Declare isolation: 'measure' (a frozen `git archive HEAD` "
                    f"snapshot, base guaranteed) or isolation: 'worktree'."
                )
        rep = n.get("repeat") or {}
        dry, mx = rep.get("untilDryRounds"), rep.get("maxRounds")
        if isinstance(dry, int) and isinstance(mx, int):
            # A sweep needs room for productive rounds AND the dry streak that
            # proves it is finished. Without that headroom the ceiling, not the
            # dry rule, ends every run — and every run reports INCOMPLETE.
            headroom = mx - dry
            if headroom < 2:
                w.append(
                    f"node '{nid}': maxRounds {mx} leaves only {headroom} round(s) "
                    f"above untilDryRounds {dry}, so the ceiling will end the sweep "
                    f"before the dry rule can — expect INCOMPLETE. Prefer "
                    f"maxRounds >= {dry + 3} unless a short sweep is the point."
                )
        if n.get("repeat") and "until" not in n["repeat"] and not panel_size(n) and n.get("verify", "schema-only") == "schema-only":
            w.append(
                f"node '{nid}': discovery with no verification tier — a sweep's "
                f"output is usually consumed as fact; consider skeptic:1 or panel:3"
            )
    nodes = ir.get("nodes") or []
    # --- the prompt cache: effort transitions and the TTL the graph needs ---
    # A forked call shares the parent's prompt cache only on a byte-identical
    # prefix at the same model and effort. An inline effort equal to what the
    # role or default already gives changes nothing and reads as a decision;
    # a real change between consecutive nodes is a cold prefill each time.
    roles = ir.get("roles") or {}
    dflt = (ir.get("defaults") or {}).get("effort")
    for n in nodes:
        if is_reduce(n) or n.get("actor", "agent") != "agent" or not n.get("effort"):
            continue
        inherited = (roles.get(n.get("role"), {}) or {}).get("effort") or dflt
        if inherited and n["effort"] == inherited:
            w.append(
                f"node '{n.get('id', '?')}': effort '{n['effort']}' inline equals "
                f"what its {'role' if n.get('role') else 'defaults'} already "
                f"gives — it changes nothing and reads as a deliberate bump; "
                f"drop it, or bump it on purpose")
    budget = ir.get("budget") or {}
    ttl = budget.get("cacheTtl")
    trans = effort_transitions(ir)
    if trans:
        hops = ", ".join(f"'{a}'({ka[1]}{'@' + ka[0] if ka[0] else ''}) -> "
                         f"'{b}'({kb[1]}{'@' + kb[0] if kb[0] else ''})"
                         for a, ka, b, kb in trans[:4])
        more = f" (+{len(trans) - 4} more)" if len(trans) > 4 else ""
        if ttl in CACHE_TTLS and CACHE_TTLS[ttl] >= 3600:
            w.append(
                f"{len(trans)} effort/model transition(s) between consecutive "
                f"nodes into a key the run has not warmed yet ({hops}{more}) — "
                f"each is a cold prefill the estimate charges even under the "
                f"1-hour TTL, so a bump that the node's task shape does not need "
                f"is a cost error; put same-effort work together, or move the "
                f"change to a point that is cold anyway (a node that waits on a "
                f"park, which runs after the release and is priced cold)")
        else:
            w.append(
                f"{len(trans)} effort/model transition(s) between consecutive "
                f"nodes into a key the run has not warmed yet ({hops}{more}) — "
                f"under the default 5-minute prompt-cache TTL every sequential "
                f"hop is priced cold, so these cost nothing extra yet; declare "
                f"budget.cacheTtl '1h' and the same-effort hops become warm, at "
                f"which point each of these is a cold prefill the estimate "
                f"charges for")
    fans_or_parks = [n.get("id", "?") for n in nodes
                     if n.get("foreach") or n.get("repeat") or panel_size(n)
                     or n.get("actor", "agent") != "agent"]
    if fans_or_parks and ttl is None:
        w.append(
            f"{len(fans_or_parks)} node(s) fan out or park ({', '.join(fans_or_parks[:3])}"
            f"{' …' if len(fans_or_parks) > 3 else ''}) and the graph declares no "
            f"budget.cacheTtl — the default 5-minute prompt-cache TTL is counted "
            f"from the request start, so the parent's prefix expires while it "
            f"blocks; declare cacheTtl '1h' and run under a session configured "
            f"for one, or accept that every hop is priced cold (as the estimate "
            f"does now)")
    # The skill's ten-node rule, said where the author is looking. A warning
    # rather than a rejection: a big campaign is legal, but it is usually a
    # campaign that should have been split, with frozen decisions crossing
    # the boundary via imports.
    if len(nodes) > 10:
        w.append(
            f"{len(nodes)} nodes — a work graph beyond ten nodes is scope "
            f"creep per the graph-engineering skill; split the campaign and "
            f"carry frozen decisions across with imports")
    # Top-level nodes execute serially in declaration order. Two adjacent
    # nodes with no declared dependency therefore serialize work the
    # executor could overlap — either the order matters and the edge is
    # undeclared, or it does not and the shape is quietly slower than it
    # reads. Both deserve a sentence at compile time, because nothing at
    # run time will ever say it: latency has no witness in the artifact.
    serial = []
    for i in range(1, len(nodes)):
        cur = nodes[i]
        if is_reduce(cur) or cur.get("actor", "agent") != "agent":
            continue
        previous = nodes[i - 1]
        if previous.get('lane') and cur.get('lane') and previous['lane'] != cur['lane']:
            continue
        if not (cur.get("after") or cur.get("honors") or cur.get("verifies")):
            serial.append((nodes[i - 1].get("id", "?"), cur.get("id", "?")))
    shared_branches = {}
    for node in nodes:
        target = branch_target(node, {x.get('id'): x for x in nodes}) if node.get('mutates') else None
        if target:
            shared_branches.setdefault((target['repository'], target['branch']), []).append(node['id'])
    for (repository, branch), builders in shared_branches.items():
        if len(builders) > 1:
            w.append(f"builders {', '.join(builders)} share {repository}#{branch}: replay compares with the source run's final tip; intermediate gates whose judged tip differs must execute live, so opt-ins can cost more than serial prefix replay")
    if serial:
        pairs = ", ".join(f"'{a}' -> '{b}'" for a, b in serial[:3])
        more = f" (+{len(serial) - 3} more)" if len(serial) > 3 else ""
        by_id = {n.get('id'): n for n in nodes}
        different = any(by_id.get(a, {}).get('contract') != by_id.get(b, {}).get('contract') for a, b in serial)
        remedy = ('declare separate lanes and an explicit multi-predecessor join' if different else 'fold them into one foreach fan-out')
        w.append(
            f"{len(serial)} adjacent top-level pair(s) declare no dependency "
            f"({pairs}{more}) yet run serially in declaration order — if they "
            f"are truly independent, {remedy} so "
            f"they overlap; if the order matters, it is an undeclared edge")
    return w


def node_key(n, ir):
    """(model, effort) a node's spawn runs at — the prompt-cache identity."""
    roles = ir.get("roles") or {}
    role = roles.get(n.get("role"), {}) or {}
    effort = n.get("effort") or role.get("effort") or (ir.get("defaults") or {}).get("effort") or "medium"
    model = n.get("model") or role.get("model") or (ir.get("defaults") or {}).get("model") or ""
    return (str(model), str(effort))


def _model_mult(model):
    m = (model or "").lower()
    for needle, mult in MODEL_MULT:
        if needle in m:
            return mult
    return 1.0


def plan_groups(ir):
    """The campaign's spawns as groups that run concurrently, in order.

    Each group is a list of (nodeId, (model, effort)) — a fan-out's workers,
    a panel's refuters, a tree sentinel, an advisor. `park` marks an
    advisor's group. `track` is the set of parked nodes the group waits on
    (held_by): a node downstream of a park does not spawn until a person
    releases it, hours later, so it runs in a later run whose cache starts
    cold; a node that does not wait on the park runs on in the same run,
    right after the advisor, and keeps whatever that run has warmed. This is
    the same arithmetic as plan_node_count(), laid out so each call carries
    the identity the prompt cache keys on.
    """
    lists = ir.get("lists") or {}
    tree_guard = ir.get("treeGuard", True)
    held = held_by(ir)
    groups = []
    sentinel = ("", "low")
    if tree_guard:
        groups.append({"calls": [("tree-check", sentinel)], "park": False, "sentinel": True,
                       "kind": "sentinel", "track": frozenset()})
    consumed = repair_owned(ir)
    by_id = {x.get("id"): x for x in ir.get("nodes", [])}
    for n in ir.get("nodes") or []:
        if is_reduce(n) or n.get("id") in consumed:
            continue
        nid = n.get("id", "?")
        if n in repair_loops(ir):
            fan = len(lists.get(n.get("foreach"), []))
            rep = n["repeat"]
            fixer = by_id.get(n.get("verifies"), {})
            for _ in range(repair_rounds(n)):
                for work, count in [(fixer, fan), (n, fan), *[(by_id.get(k, {}), 1) for k in repair_integrations(n)]]:
                    if tree_guard and work.get("independent"):
                        groups.append({"calls": [("tree-check", sentinel)], "park": False, "sentinel": True, "kind": "sentinel", "track": frozenset()})
                    groups.append({"calls": [(work.get("id", "?"), node_key(work, ir))] * count, "park": False,
                                   "kind": "work", "node": work, "items": lists.get(n.get("foreach"), []) if count == fan else [None], "track": frozenset()})
                    if work.get("contract") == "FixCheckV1":
                        # At most six diff surface attackers plus the no-claims
                        # skeptic, and three independent refuters per claim.
                        # A repaired diff is small; expectItems is per attacker.
                        seats = 7
                        refuters = 6 * int(work.get("expectItems", 1)) * 3
                        groups.append({"calls": [(work.get("id", "?") + ":diff-attack", ("", "medium"))] * (count * seats),
                                       "park": False, "kind": "work", "node": work, "track": frozenset()})
                        groups.append({"calls": [(work.get("id", "?") + ":diff-refute", ("", "medium"))] * (count * refuters),
                                       "park": False, "kind": "refute", "track": frozenset()})
                        groups.append({"calls": [("repair-witness", sentinel)] * (count * (5 + 2 * (seats + refuters))),
                                       "park": False, "sentinel": True, "kind": "sentinel", "track": frozenset()})
                if tree_guard:
                    groups.extend([{"calls": [("tree-check", sentinel)], "park": False, "sentinel": True, "kind": "sentinel", "track": frozenset()} for _ in range(2 if repair_integrations(n) else 1)])
            continue
        track = held.get(nid, frozenset())
        if tree_guard and (prove_gate(n) or n.get("independent")):
            groups.append({"calls": [("tree-check", sentinel)], "park": False, "sentinel": True,
                           "kind": "sentinel", "track": track})
        if n.get("actor", "agent") != "agent":
            groups.append({"calls": [(nid, ("", "medium"))], "park": True,
                           "kind": "advise", "node": n, "track": track})
            continue
        key = node_key(n, ir)
        if judge_size(n):
            groups.append({"calls": [(nid, key)] * judge_size(n), "park": False,
                           "kind": "work", "node": n, "items": [None] * judge_size(n), "track": track})
            continue
        items = lists.get(n.get("foreach"), [None]) if n.get("foreach") else [None]
        fan = len(items)
        rounds = repair_rounds(n)
        cnt = panel_size(n)
        per = int(n.get("expectItems", 3))
        for _ in range(rounds):
            groups.append({"calls": [(nid, key)] * fan, "park": False,
                           "kind": "work", "node": n, "items": items, "track": track})
            if cnt:
                groups.append({"calls": [(nid, ("", "low"))] * (fan * per * cnt),
                               "park": False, "kind": "refute", "track": track})
    if tree_guard:
        groups.append({"calls": [("tree-check", sentinel)], "park": False, "sentinel": True,
                       "track": frozenset()})
        if replay_features(ir):
            extra_checks, fork_seen = 0, False
            for kind, stage in execution_stages(ir):
                if kind == 'lanes':
                    extra_checks += 1
                    fork_seen = True
                elif (fork_seen or isinstance(stage.get('after'), list)) and not (stage.get('independent') or prove_gate(stage)):
                    extra_checks += 1
            extra_checks += sum(n.get('replay') == 'inputs' for n in ir.get('nodes', []))
            groups.extend({'calls': [('tree-check', sentinel)], 'park': False, 'sentinel': True,
                           'kind': 'sentinel', 'track': frozenset()} for _ in range(extra_checks))
    # Ref guards do not consume maxNodes, but their fixed-command seats still
    # cost tokens. Include both endpoints for every potentially executed call.
    guarded_ids = {n['id'] for n in ir.get('nodes', []) if n.get('mutates') and n.get('pushes')}
    guarded = [(g['track'], sum(any(label == nid or label.startswith(nid + ':') for nid in guarded_ids)
                              for label, _ in g['calls'])) for g in groups if not g.get('sentinel')]
    for track, count in guarded:
        groups.extend({'calls': [('push-check', sentinel)], 'park': False, 'sentinel': True,
                       'kind': 'sentinel', 'track': track} for _ in range(count * 2))
    return groups


def held_by(ir):
    """nodeId -> the parked nodes it waits on, through `after` and a
    reduce's `from` — the edges the emitted BLOCKED guard follows.

    A node with an empty set spawns in the run that reaches it, parks or no
    parks: a parked node only marks itself BLOCKED and the campaign carries
    on. Only what hangs below a park waits for the release.
    """
    nodes = ir.get("nodes") or []
    by_id = {n.get("id"): n for n in nodes}
    memo = {}

    def walk(nid, stack):
        if nid in memo:
            return memo[nid]
        n = by_id.get(nid) or {}
        deps = after_ids(n) or ([(n.get('reduce') or {}).get('from')] if n.get('reduce') else [])
        out = frozenset()
        for dep in deps:
            if isinstance(dep, str) and dep in by_id and dep not in stack:
                up = walk(dep, stack | {nid})
                out = out | up | ({dep} if by_id[dep].get("actor", "agent") != "agent" else frozenset())
        memo[nid] = out
        return out

    return {n.get("id"): walk(n.get("id"), frozenset()) for n in nodes}


def _utf8(s):
    return len(str(s).encode("utf-8"))


def _js_text(v):
    """What the emitted tokenText() renders a value to: text as itself, a
    list or object as compact JSON, anything else as JS's String() would."""
    if isinstance(v, str):
        return v
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def _descend(value, path):
    """Follow a token's dotted path into a value; MISSING when it ends."""
    cur = value
    for part in path:
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


_MISSING = object()


def _item_value(item, tok):
    """What {{item}} / {{item.<field>}} renders to for one list entry."""
    v = _descend(item, tok.split(".")[1:])
    return "undefined" if v is _MISSING else _js_text(v)


def _expansion_bytes(tok, ir, item=None, index=0, bounds=None):
    """Bytes one {{token}} is estimated to render to. 0 when unknowable —
    unpriced_expansions() names those."""
    root = tok.split(".")[0].split("[")[0]
    if bounds and root in bounds:
        return bounds[root]
    if root == "A":
        defaults = ir.get("argDefaults") or {}
        if "." not in tok:
            return _utf8(_js_text(defaults))
        v = _descend(defaults, tok.split(".")[1:])
        return 0 if v is _MISSING else _utf8(_js_text(v))
    if root == "campaign":
        return _utf8(ir.get("campaign", ""))
    if root == "item" and item is not None:
        return _utf8(_item_value(item, tok))
    if root == "i":
        return len(str(index))
    return 0


def prompt_bytes(texts, ir, item=None, index=0, bounds=None):
    """(shared, varying) UTF-8 bytes of the author text one call carries.

    `shared` is everything before the first token whose value differs
    between calls of the same node — the part a sibling's prefix cache can
    hold. `varying` is the rest, paid in full by every call.
    """
    shared = varying = 0
    split = False
    for text in texts:
        pos = 0
        for m in SUBST.finditer(text):
            lit = _utf8(text[pos:m.start()])
            tok = m.group(1)
            if not split and tok.split(".")[0].split("[")[0] in VARYING_ROOTS:
                shared += lit
                split = True
                varying += _expansion_bytes(tok, ir, item, index, bounds)
            elif split:
                varying += lit + _expansion_bytes(tok, ir, item, index, bounds)
            else:
                shared += lit + _expansion_bytes(tok, ir, item, index, bounds)
            pos = m.end()
        tail = _utf8(text[pos:])
        if split:
            varying += tail
        else:
            shared += tail
    return shared, varying


def project_specification(specification, ir):
    """Only rebuildable reference metadata enters node context in reference mode."""
    if not specification or ir.get("specificationContext", "inline") == "inline":
        return specification
    packet = specification.get("packet") or {}
    return {"contextMode": "reference", "identity": specification["identity"],
            "path": specification.get("path") or ".fluxpoint-spec.json",
            "projectRoot": specification.get("projectRoot") or ".",
            "catalogue": {kind: [row["id"] for row in packet.get(kind, [])]
                          for kind in ("requirements", "checks", "decisions")}}


def plugin_pin_b64(plugin):
    """The compiled identity as a shell word with no quote or backslash (see plugin_identity.decode)."""
    import base64
    return base64.b64encode(json.dumps(plugin, sort_keys=True, separators=(",", ":")).encode("utf-8")).decode("ascii")


def reference_context_prefix(projected, plugin=None):
    import hashlib
    import shlex
    plugin = plugin or _sibling("plugin_identity").current()
    digest = hashlib.sha256(json.dumps(projected["identity"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    command = "bash " + shlex.quote(plugin["root"] + "/scripts/py.sh") + " specification.py --check --root " + shlex.quote(projected.get("projectRoot") or ".") + " --spec " + shlex.quote(projected["path"]) + " --check-identity " + digest + " --plugin-pin-b64 " + plugin_pin_b64(plugin)
    return ("First command, from your working tree's repository root: " + command + ". "
            "Stop if it fails. Run it exactly as written: the plugin pin is base64, so it needs no quoting or escaping on any shell. "
            "This compares the current packet, proof baseline and referenced archive digests "
            "with this graph's exact compiled identity, even if a changed packet was re-locked. "
            "Then read only the requirement, binding check scopes and rulings needed for your task from the named packet; "
            "resolve path#/pointer fields against the verified archives. Read the full packet when challenging its completeness. "
            "Do not substitute a newer packet or omit applicable requirements. Catalogue and identity follow:\n")


def estimate_tokens(ir, contracts=None, specification=None, embedded_args=None):
    """Cold-input-token equivalents for the worst-case plan.

    A call's prefix is warm when an earlier call at the same (model, effort)
    key is still in the cache: within one concurrent group always (siblings
    dispatch together), across groups only under a one-hour TTL, and never
    across a park for a node that waits on it — that node runs in a later
    run, after the hours a person takes (plan_groups' `track`). Everything
    else is a cold prefill. Work tokens scale with effort and the whole call
    with the model's price weight. The node's own prompt is priced by its
    bytes; its shared part is a cache read only when the same node already
    sent it under a warm key (a fan-out's siblings, a sweep's later rounds)
    — a warm key says nothing about a DIFFERENT node's text, which the cache
    has never seen. Returns the total, the call and cold-prefill counts, a
    per-node breakdown (the total is its sum), the expansions no number
    could price, and the assumptions it rested on, so a reader can disagree
    with a number rather than a feeling.
    """
    source_ir = ir
    if embedded_args is not None:
        ir = dict(ir, argDefaults=dict(ir.get("argDefaults") or {}, **embedded_args))
    budget = ir.get("budget") or {}
    ttl = budget.get("cacheTtl") or DEFAULT_CACHE_TTL
    persist = CACHE_TTLS.get(ttl, 300) >= 3600
    # Per track: the keys this run has warmed, and (key, nodeId) pairs whose
    # shared text is cached.
    tracks = {}
    calls, cold = 0, 0
    per_node, raw, by_kind = {}, {}, {}
    # One token per ASCII serialization byte is deliberately conservative.
    # Do not assume the packet, after a varying preamble, shares the cache.
    projected_spec = project_specification(specification, ir)
    reference_prefix = reference_context_prefix(projected_spec) if projected_spec and projected_spec.get("contextMode") == "reference" else ""
    spec_input = (len((SPEC_PREAMBLE + reference_prefix).encode("utf-8")) + len(json.dumps(projected_spec, ensure_ascii=True,
                                                    separators=(',', ':'))) + 1) if projected_spec else 0
    for g in plan_groups(ir):
        if not persist:
            tracks.pop(g["track"], None)
        warm, warm_prompts = tracks.setdefault(g["track"], (set(), set()))
        n = g.get("node") or {}
        for ci, (nid, (model, effort)) in enumerate(g["calls"]):
            calls += 1
            key = (model, effort)
            is_warm = key in warm
            prefix = PREFIX_TOKENS * (CACHED_PREFIX_FRACTION if is_warm else 1.0)
            work = (SENTINEL_WORK_TOKENS if g.get("sentinel")
                    else WORK_TOKENS * EFFORT_MULT.get(effort, 1.0))
            text = 0.0
            if g.get("kind") in ("work", "advise"):
                literal = 0
                if g["kind"] == "advise":
                    rel = n.get("release") or {}
                    texts = [str(n.get("prompt", "")), str(rel.get("instructions", ""))]
                    # Sent through js_str, not js_template: its braces reach
                    # the advisor as written, so they cost what they spell.
                    literal = _utf8(rel.get("whyNotAgent", "unstated"))
                    item = None
                else:
                    texts = [str(n.get("prompt", ""))]
                    items = g.get("items") or [None]
                    item = items[ci % len(items)]
                repair_ids = repair_owned(ir) | {node.get('id') for node in repair_loops(ir)}
                context_cap = budget.get('repairContextBytes', REPAIR_CONTEXT_BYTES)
                bounds = {'prev': context_cap, 'lastCheck': context_cap} if n.get('id') in repair_ids and nid == n.get('id') and type(context_cap) is int and context_cap > 0 else None
                shared, varying = prompt_bytes(texts, ir, item, ci, bounds)
                shared += literal
                seen_text = is_warm and (key, nid) in warm_prompts
                text = (shared * (CACHED_PREFIX_FRACTION if seen_text else 1.0)
                        + varying) * PROMPT_TOKENS_PER_BYTE
                warm_prompts.add((key, nid))
            cost = (prefix + work + text
                    + (0 if g.get("sentinel") else spec_input)) * _model_mult(model)
            if not is_warm:
                cold += 1
                warm.add(key)
            raw[nid] = raw.get(nid, 0.0) + cost
            share = by_kind.setdefault(nid, {}).setdefault(
                "sentinel" if g.get("sentinel") else g.get("kind") or "work", [0.0, 0])
            share[0] += cost
            share[1] += 1
            rec = per_node.setdefault(nid, {"calls": 0, "estimatedTokens": 0, "effort": effort,
                                            "model": model or "default", "specificationInputTokens": 0 if g.get("sentinel") else spec_input})
            rec["calls"] += 1
    # Rounded once per node, and the headline is the sum of those: a profile
    # that does not add up to the estimate beside it is two numbers to argue
    # with, and the sweep and the metrics fold compare against the profile.
    for nid, rec in per_node.items():
        rec["estimatedTokens"] = int(round(raw[nid]))
    return {
        "total": sum(r["estimatedTokens"] for r in per_node.values()),
        "calls": calls, "cold": cold, "ttl": ttl,
        "perNode": per_node,
        # The same total by what each call was: a node's own work, a
        # refuter of it, an advisor, a sentinel. The compiled script prices
        # the calls it actually makes from this.
        "byKind": {nid: {kind: {"estimatedTokens": cost, "calls": count} for kind, (cost, count) in kinds.items()}
                   for nid, kinds in by_kind.items()},
        "unpriced": unpriced_expansions(source_ir, embedded_args),
        "assumptions": {"prefixTokens": PREFIX_TOKENS,
                        "specificationInputTokens": spec_input,
                        "promptTokensPerByte": PROMPT_TOKENS_PER_BYTE,
                        "repairContextBytes": budget.get("repairContextBytes", REPAIR_CONTEXT_BYTES),
                        "unpricedExpansions": list(UNPRICED_EXPANSIONS),
                        "cachedPrefixFraction": CACHED_PREFIX_FRACTION,
                        "workTokens": WORK_TOKENS, "effortMult": EFFORT_MULT,
                        "modelMult": dict(MODEL_MULT)},
    }


def call_prices(est):
    """({profile id: {kind: tokens per call}}, tokens charged up front) for the run-time cap.

    The estimate is a sum over planned calls, so pricing each call the run
    makes at its node's planned figure for that kind of call makes a run
    that follows its plan spend the estimate exactly, and one that outgrows
    it spend more. Prices are scaled so each node's calls add up to its
    rounded figure in the profile: a cap set to the estimate must never
    decline a planned call over a fraction of a token. Sentinel calls do
    not pass through the spawn wrapper, so their planned cost is charged
    before the first call. A node may carry a sentinel's name, so an id
    is split by kind: only its sentinel calls are charged up front.
    """
    prices, upfront = {}, 0.0
    for nid, kinds in est["byKind"].items():
        planned = est["perNode"][nid]["estimatedTokens"]
        raw = sum(row["estimatedTokens"] for row in kinds.values())
        scale = planned / raw if raw else 1.0
        row = {}
        for kind, cost in kinds.items():
            if kind == "sentinel":
                upfront += cost["estimatedTokens"] * scale
            elif cost["calls"]:
                row[kind] = cost["estimatedTokens"] * scale / cost["calls"]
        if row:
            prices[nid] = row
    return prices, upfront


DIFF_TIER = (("attack", ":diff-attack", "work"), ("refute", ":diff-refute", "refute"))


def diff_tier_prices(ir, est):
    """({'attack'|'refute': {item key: tokens per call}}, the plan ids they came from).

    The repair diff review spawns as repair-diff:<item>:r<round>:attack:<lens>
    and ...:refute:<claim>:<lens>. That label names the slice it reviews.
    The plan prices the same calls under the checker that owns them, as
    <checker>:diff-attack and <checker>:diff-refute, so a lookup by label
    prefix finds nothing and the call was charged at the dearest one. The
    table is keyed the way the label is: by the item, with `_integration`
    for the merged tree. Two loops that share an item key are charged the
    mean over their planned calls, which still adds up to the plan.
    """
    prices, _ = call_prices(est)
    lists = ir.get("lists") or {}
    by_id = {n.get("id"): n for n in ir.get("nodes") or [] if isinstance(n, dict)}
    owners = {}
    for loop in repair_loops(ir):
        for work in (by_id.get(loop.get("verifies")) or {}, loop):
            if work.get("contract") == "FixCheckV1":
                for item in lists.get(loop.get("foreach"), []):
                    owners.setdefault(str(item.get("key")) if isinstance(item, dict) else str(item), []).append(work["id"])
        for nid in repair_integrations(loop):
            if (by_id.get(nid) or {}).get("contract") == "FixCheckV1":
                owners.setdefault("_integration", []).append(nid)
    table, used = {seat: {} for seat, _, _ in DIFF_TIER}, set()
    for item, ids in owners.items():
        for seat, suffix, kind in DIFF_TIER:
            rows = [(prices[nid + suffix][kind], est["byKind"][nid + suffix][kind]["calls"])
                    for nid in ids if kind in prices.get(nid + suffix, {})]
            calls = sum(count for _, count in rows)
            if calls:
                table[seat][item] = sum(price * count for price, count in rows) / calls
                used.update(nid + suffix for nid in ids)
    return table, used


def dearest_call(est):
    """The most any one planned call is priced at."""
    prices, _ = call_prices(est)
    return max((price for row in prices.values() for price in row.values()), default=0.0)


def unpriced_expansions(ir, embedded_args=None):
    """[(token, [nodeId, ...])] for every {{token}} the estimate prices at 0.

    A run-time value — a predecessor's result, an honored decision, what a
    sweep has seen — has no size until the run, and neither has a launch
    argument with no argDefault. The estimate cannot see them, so it says
    which ones it could not see and where, rather than letting the number
    read as complete.
    """
    defaults = ir.get("argDefaults") or {}
    found = {}
    for n in ir.get("nodes") or []:
        if is_reduce(n):
            continue
        texts = [str(n.get("prompt", ""))]
        if n.get("actor", "agent") != "agent":
            texts.append(str((n.get("release") or {}).get("instructions", "")))
        for text in texts:
            for tok in SUBST.findall(text):
                root = tok.split(".")[0].split("[")[0]
                label = None
                bounded_repair = n.get("id") in (repair_owned(ir) | {node.get("id") for node in repair_loops(ir)}) and root in ("prev", "lastCheck")
                if root in UNPRICED_EXPANSIONS and not bounded_repair:
                    label = "{{" + (root + ".*" if root == "decisions" else root) + "}}"
                elif root == "A":
                    arg = tok.split(".")[1].split("[")[0] if "." in tok else None
                    if arg is None:
                        label = "{{A}} (launch args)"
                    elif arg not in (embedded_args or {}):
                        label = "{{A." + arg + "}} (" + ("priced at default" if arg in defaults else "launch arg") + ")"
                if label:
                    ids = found.setdefault(label, [])
                    if n.get("id", "?") not in ids:
                        ids.append(n.get("id", "?"))
    return list(found.items())


def unpriced_note(est):
    """The estimate's blind spots as one clause, or '' when it has none."""
    if not est.get("unpriced"):
        return ""
    return "unpriced: " + "; ".join(
        f"{tok} in {', '.join(ids[:4])}{' …' if len(ids) > 4 else ''}"
        for tok, ids in est["unpriced"])


def effort_transitions(ir):
    """Consecutive agent nodes of one run whose (model, effort) key changes
    to a key that run has not warmed yet.

    Each is a cold prefill for the second node the estimate charges under a
    one-hour TTL. Returns [(from_id, from_key, to_id, to_key)]. It walks the
    groups estimate_tokens() prices, so a hop is reported exactly when the
    estimator charges it:

    - A change back to a key an earlier call of the same run already warmed
      is read from the cache, and is not reported.
    - A node that waits on a park runs in a later run, after the hours a
      person takes; its first call is cold whatever its key, so a change
      placed there costs nothing extra and is not reported either. Reporting
      it warned authors who followed this warning's own advice.
    - A node that does NOT wait on the park runs on in the same run, right
      after the advisor, and keeps its relation to the node before it.
    """
    out, warm, prev = [], {}, {}
    for g in plan_groups(ir):
        track = g["track"]
        keys = warm.setdefault(track, set())
        if g.get("kind") == "work" and g["calls"]:  # an empty foreach spawns nothing
            nid = g["node"].get("id", "?")
            key = g["calls"][0][1]
            p = prev.get(track)
            if p is not None and p[0] != nid and key != p[1] and key not in keys:
                out.append((p[0], p[1], nid, key))
            prev[track] = (nid, key)
        keys.update(k for _, k in g["calls"])
    return out


def plan_node_count(ir):
    """Worst-case budgeted calls; sentinels use agent() outside the ceiling."""
    return sum(len(g["calls"]) for g in plan_groups(ir) if not g.get("sentinel"))


# ------------------------------------------------------------------ emission
def list_var(name):
    """JS identifier for a lists key. Validated by IDENT, so this is a
    rename, not sanitisation — the guarantee lives in validate()."""
    return "LIST_" + name.replace("-", "_")


def panel_size(n):
    """Refuters per item for this node's tier; 0 when it needs none."""
    m = TIER.match(str(n.get("verify", "schema-only")))
    return int(m.group(2) or m.group(3) or 0) if m else 0


def lesson_sink(n, need):
    """JS arrow filing one judged item as a lesson.

    The killed half is the point. Today `verifyItems` filters rejects away
    and the reasoning dies with them, so the next sweep re-finds the item
    and pays a fresh panel to reach the verdict that already existed.
    """
    mem = n["memory"]
    keys = (n.get("repeat") or {}).get("dedupeBy") or mem.get("key")
    keyexpr = " + '|' + ".join(f"String(it[{js_str(k)}])" for k in keys)
    status = (f"(it.kills || 0) >= {need} ? 'killed' : 'surviving'"
              if need > 0 else "'surviving'")
    cls = mem.get("classBy")
    clsexpr = (", classKey: " + " + '|' + ".join(
        f"String(it[{js_str(k)}] || '')" for k in cls)) if cls else ""
    return (
        f"it => MEMORY.push({{ tag: {js_str(mem['emit'])}, dedupeKey: {keyexpr}, "
        f"claim: String(it.claim || ''), status: {status}, "
        f"objection: (it.objections || [])[0] || '', kills: it.kills || 0, "
        f"node: {js_str(n['id'])}{clsexpr} }})"
    )


def js_str(s):
    return json.dumps(str(s))


def js_tmpl(s):
    """Escape for a JS TEMPLATE literal: backslash, backtick, and ${.

    json.dumps closes the quote-termination hole but not this one -- its
    output is a DOUBLE-quoted string, and ${ inside a backtick context
    interpolates, so a haltWhen literal reached executable position through
    the very log line that reported the halt.
    """
    return (str(s).replace(chr(92), chr(92) * 2)
            .replace(chr(96), chr(92) + chr(96))
            .replace("${", chr(92) + "${"))


# Roots whose values are launch or list data: rendered through tokenText(),
# so an object or a list reaches the prompt as JSON rather than as
# "[object Object]" or a comma-joined flattening.
TEXT_ROOTS = {"item", "A", "lastCheck"}


def js_template(s, mapping=None, safe_args=False):
    """Render an IR prompt as a JS template literal, honoring {{expr}}.

    mapping rewrites bare tokens to JS expressions, which is how {{prev}}
    reaches a downstream node's prompt without a global temp binding. An
    unmapped {{item...}} or {{A...}} goes through tokenText(): a bare
    {{item}} over a list of objects used to hand the worker the string
    "[object Object]" — no item data at all — while the estimate priced it
    as the object's JSON.
    """
    mapping = mapping or {}
    s = s.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")

    def bind(m):
        tok = m.group(1)
        if tok in mapping:
            return "${" + mapping[tok] + "}"
        if safe_args and tok.split('.')[0].split('[')[0] == 'A':
            path = re.findall(r'[^.\[\]]+', tok)[1:]
            return '${tokenText(promptArg(' + json.dumps(path) + '))}'
        if tok.split(".")[0].split("[")[0] in TEXT_ROOTS:
            return "${tokenText(" + tok + ")}"
        return "${" + tok + "}"
    s = SUBST.sub(bind, s)
    return "`" + s + "`"


def subst_mapping(n, var=None, texts=None):
    """The JS expression each blessed {{token}} binds to.

    validate() proves a token is in scope; this is the other half of that
    promise -- the binding the emitter actually makes. A token blessed there
    and left unmapped here emits `${prev}` against no such variable: a graph
    that compiles clean and throws ReferenceError at launch, which is the
    precise failure the scope check exists to prevent.

    `texts` names the strings scanned for {{prev.<field>}} projections, so a
    field a parked node uses only in its release instructions is bound too.
    """
    texts = [str(n.get("prompt", ""))] if texts is None else texts
    mapping = {}
    if isinstance(n.get('after'), list):
        for dep in after_ids(n):
            mapping['prev.' + dep] = f"JSON.stringify(RESULTS[{js_str(dep)}])"
            for text in texts:
                for tok in SUBST.findall(text):
                    if tok.startswith('prev.' + dep + '.'):
                        fld = tok.split('.', 2)[2]
                        mapping[tok] = f"JSON.stringify((RESULTS[{js_str(dep)}] || {{}})[{js_str(fld)}] ?? null)"
    elif n.get("after"):
        mapping["winner"] = f"JSON.stringify(WINNERS[{js_str(n['after'])}])"
        # {{prev}} carries the predecessor's contract into this prompt -- the
        # justified barrier (judging candidates side by side, reducing a set).
        # {{prev.<field>}} projects one validated field instead: bracket access
        # through js_str so the field name can never become code, `?? null` so
        # an absent optional field reads as null rather than the string
        # "undefined". validate() already proved the field is in the contract.
        mapping["prev"] = f"JSON.stringify(RESULTS[{js_str(n['after'])}])"
        for text in texts:
            for tok in SUBST.findall(text):
                if (tok.startswith("prev.") and tok.count(".") == 1
                        and "[" not in tok):
                    fld = tok.split(".", 1)[1]
                    mapping[tok] = (
                        f"JSON.stringify((RESULTS[{js_str(n['after'])}] || {{}})"
                        f"[{js_str(fld)}] ?? null)")
    if n.get("repeat") and var:
        # Later rounds are told what earlier rounds already surfaced, so the
        # finder spends its round on new ground instead of re-reporting.
        mapping["seen"] = f"(seenList_{var}.join('; ') || 'nothing yet')"
    # Honored decisions arrive as the record alone, at any distance and with
    # no `after` chain. Pasting the deciding node's whole result instead is
    # the context-packet smell graph-auditor already flags -- and `after` is
    # single-valued, so a chain could not carry more than one hop anyway.
    for h in (n.get("honors") or []):
        mapping[f"decisions.{h}"] = f"JSON.stringify(DECISIONS[{js_str(h)}])"
    return mapping


def worktree_base_node(n):
    return n.get('isolation') != 'measure' and (n.get('isolation') in (True, 'worktree') or bool(n.get('mutates')))


def opts(n, ir, phase, label, schema_expr=None):
    roles = ir.get("roles") or {}
    role = roles.get(n.get("role"), {})
    schema = schema_expr or 'C[' + js_str(n['contract']) + ']'
    if prove_gate(n):
        schema = 'judgedSchema(' + schema + ')'
    if n.get('cites'):
        schema = 'citationSchema(' + schema + ', ' + json.dumps(n['cites']) + ')'
    if worktree_base_node(n):
        schema = 'baseSchema(' + schema + ')'
    parts = [f"label: {label}", f"phase: {js_str(phase)}", f"schema: {schema}"]
    agent_type = n.get("agentType") or role.get("agentType")
    if agent_type:
        parts.append(f"agentType: {js_str(agent_type)}")
    effort = n.get("effort") or role.get("effort") or (ir.get("defaults") or {}).get("effort")
    if effort:
        parts.append(f"effort: {js_str(effort)}")
    model = n.get("model") or role.get("model")
    if model:
        parts.append(f"model: {js_str(model)}")
    if n.get("isolation") == "measure":
        # No runtime worktree: the node snapshots `git archive HEAD` itself
        # in the shared cwd (see measurePreamble), which both freezes the
        # tree and guarantees the base is the campaign's — the runtime's
        # worktree promises neither.
        pass
    elif n.get("isolation") or n.get("mutates"):
        parts.append("isolation: 'worktree'")
    return "{ " + ", ".join(parts) + " }"


def halt_parts(n):
    """(field, js_operator, js_literal) for a validated haltWhen.

    The literal is re-emitted from its parsed value rather than pasted from
    the regex match: a crafted quote in the source text must not be able to
    terminate the string it lands in.
    """
    m = HALT.match(str(n["haltWhen"]))
    field, op, lit = m.group(1), m.group(2), m.group(3)
    if lit == 'null':
        return field, op, 'null'
    op = {"==": "===", "!=": "!=="}.get(op, op)
    lit = json.dumps(int(lit)) if re.fullmatch(r"-?\d+", lit) else json.dumps(lit[1:-1])
    return field, op, lit


def git_prefix(root):
    """The project's path inside its git repository ('' at the top level).

    A project below a monorepo's top level is supported by every hook, and
    `git status --porcelain` names paths from the repository root, so the
    tree guard's ignore list has to carry this prefix to match anything.
    """
    try:
        import subprocess
        r = subprocess.run(["git", "-C", root or ".", "rev-parse", "--show-prefix"],
                           capture_output=True, text=True, encoding='utf-8', timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def red_team_checked(n):
    """A node whose raw RedTeamV1 result the emitted code can re-derive."""
    return (not is_reduce(n) and n.get("contract") == "RedTeamV1"
            and n.get("actor", "agent") == "agent"
            and (not n.get("repeat") or "until" in n["repeat"]) and not panel_size(n))


def emit_red_team_check(n, var, many=False):
    """Halt on a red-team result its own findings contradict."""
    nid = n["id"]
    items = var if many else f"[{var}]"
    return (
        f"const incoherent_{var} = {items}.map(redTeamIncoherent).filter(Boolean)\n"
        f"if (incoherent_{var}.length) {{\n"
        f"  log(`HALT at {nid}: red-team result contradicts itself — ${{incoherent_{var}[0]}}`)\n"
        f"  note({js_str(nid)}, 'HALTED', incoherent_{var}.join('; '))\n"
        f"  RESULTS[{js_str(nid)}] = {var}\n"
        f"  return summary('HALTED')\n"
        f"}}"
    )


def halt_reason(n, var):
    """At halt time prev is the result that tripped the halt, not its input."""
    text = str(n.get("haltReason", "halt condition met"))
    mapping = subst_mapping(n, texts=[text])
    mapping["prev"] = f"tokenText({var})"
    for tok in SUBST.findall(text):
        if tok.startswith("prev."):
            mapping[tok] = f"tokenText(({var} || {{}})[{js_str(tok.split('.', 1)[1])}] ?? null)"
    return js_template(text, mapping)


def emit_halt(n, var):
    field, op, lit = halt_parts(n)
    return (
        f"if ({var} && {var}.{field} {op} {lit}) {{\n"
        f"  log(`HALT at {n['id']}: {field}=${{{var}.{field}}} — ` + {halt_reason(n, var)})\n"
        f"  RESULTS[{js_str(n['id'])}] = {var}\n"
        f"  return summary('HALTED')\n"
        f"}}"
    )


def emit_halt_any(n, var):
    """haltWhen across a fan-out: any tripping item halts the campaign."""
    field, op, lit = halt_parts(n)
    return (
        f"const tripped_{var} = {var}.filter(r => r && r.{field} {op} {lit})\n"
        f"if (tripped_{var}.length) {{\n"
        f"  log(`HALT at {n['id']}: ${{tripped_{var}.length}}/${{{var}.length}} item(s) "
        f"tripped {js_tmpl(field)} {js_tmpl(op)} {js_tmpl(lit)} — ` + {halt_reason(n, 'tripped_' + var + '[0]')})\n"
        f"  note({js_str(n['id'])}, 'HALTED', `${{tripped_{var}.length}} item(s) tripped "
        f"{field}`)\n"
        f"  RESULTS[{js_str(n['id'])}] = {var}\n"
        f"  return summary('HALTED')\n"
        f"}}"
    )


def compiler_version():
    """Version the launcher requirements with the installed compiler."""
    manifest = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            ".claude-plugin", "plugin.json")
    try:
        with open(manifest, encoding="utf-8") as fh:
            return str(json.load(fh)["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return "unknown"


def launch_requirements(ir, embedded_args=None):
    """One launch contract for emitted refusals, metadata and CLI reports.

    A tree-guarded non-isolated graph still accepts an absent launch reading
    for compatibility, but a supplied reading must include porcelain. Root is
    optional for shared/measurement-only graphs. Worktree nodes require it so
    an isolated worker can refuse the shared checkout before moving its branch.
    """
    nodes = ir.get("nodes") or []
    args = []
    if ir.get("treeGuard", True) or any(n.get("isolation") or n.get("mutates") for n in nodes):
        required = any(n.get("isolation") or n.get("mutates") for n in nodes)
        worktree = any(worktree_base_node(n) for n in nodes)
        base_check = "!v || typeof v !== 'object' || Array.isArray(v) || typeof v.sha !== 'string' || !v.sha.trim() || typeof v.porcelain !== 'string' || (v.branch !== undefined && typeof v.branch !== 'string') || (v.root !== undefined && (typeof v.root !== 'string' || !v.root.trim()))"
        if worktree:
            base_check += " || !/^[0-9a-f]{40}$/.test(v.sha) || typeof v.root !== 'string' || !v.root.trim()"
        args.append(dict(name="_base", fields=["sha", "branch", "porcelain"] + (["root"] if worktree else []), optionalFields=[] if worktree else ["root"],
                         required=required, condition="isolated nodes" if required else "when a tree-guard launch reading is supplied",
                         producer="git rev-parse HEAD; git branch --show-current; git status --porcelain; git rev-parse --show-toplevel" + (" (required root and full commit SHA for worktree nodes)" if worktree else " (optional root)"),
                         check=base_check))
    prove = any(prove_gate(n) or n.get("cites") for n in nodes)
    repair = bool(repair_loops(ir))
    if prove or repair:
        fields = (["since"] if prove else []) + ["nonce"] + (["root"] if repair else [])
        check = "!v || typeof v !== 'object' || Array.isArray(v) || typeof v.nonce !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(v.nonce) || (v.root !== undefined && (typeof v.root !== 'string' || !v.root.trim()))"
        if prove:
            check += " || typeof v.since !== 'string' || !v.since.trim()"
        if repair:
            check += " || typeof v.root !== 'string' || !v.root.trim()"
        args.append(dict(name="_launch", fields=fields, required=True,
                         condition="prove: or repair nodes", producer="attest.py --stamp", check=check))
    if replay_features(ir, embedded_args) and not any(a['name'] == '_launch' for a in args):
        args.append(dict(name='_launch', fields=['nonce', 'root'], required=True,
                         condition='lanes or per-node replay', producer='graph-run launcher (immutable across resumes)',
                         check="!v || typeof v !== 'object' || Array.isArray(v) || typeof v.nonce !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(v.nonce) || typeof v.root !== 'string' || !v.root.trim()"))
    if replay_features(ir, embedded_args) or repair:
        args.append(dict(name='_replayLaunchNonce', fields=[], required=True,
                         condition='fresh tree/repair sentinels on every launch and resume', producer='graph-run launcher secrets.token_hex(32)',
                         check="typeof v !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(v)"))
    for name, needed, producer, condition in (
            ("_ledger", any(n.get("irreversible") for n in nodes), "ledger.py --load", "irreversible nodes"),
            ("_releases", any(n.get("actor", "agent") != "agent" for n in nodes), "release.py --load", "human or third-party nodes")):
        if needed:
            args.append(dict(name=name, fields=[], required=True, condition=condition,
                             producer=producer, check="!v || typeof v !== 'object' || Array.isArray(v)"))
    for name in ir.get("requiredArgs") or []:
        known = next((item for item in args if item["name"] == name), None)
        if known:
            known["required"] = True
        else:
            args.append(dict(name=name, fields=[], required=True, condition="IR requiredArgs",
                             producer="caller (requiredArgs)", check="!v"))
    return dict(args=args, postLaunch=[dict(
        command="watchdog.py --run <runId> --root <project-root> --base <args._base.sha>",
        condition="every launch and resume, in the background")])


def public_launch_requirements(requirements):
    return dict(args=[{k: v for k, v in item.items() if k != "check"}
                      for item in requirements["args"]], postLaunch=requirements["postLaunch"])


def launch_requirements_note(ir):
    requirements = launch_requirements(ir)
    args = ", ".join(item["name"] + ("{" + ",".join(item["fields"]) + "}" if item["fields"] else "")
                     + (" [optional reading]" if not item["required"] else "")
                     + " (" + item["producer"] + ")" for item in requirements["args"]) or "none"
    post = "; ".join(item["command"] for item in requirements["postLaunch"])
    return f"compiler: fluxpoint {compiler_version()}; launch args: {args}; post-launch: {post}"


def emit(ir, contracts, imports_resolved=None, specification=None, graph_file=None,
         project_prefix="", embedded_args=None, replay_state=None):
    if specification and ir.get('specificationContext') == 'reference' and project_prefix:
        specification = dict(specification, projectRoot=project_prefix.rstrip('/'))
    if embedded_args is not None:
        embedded_args = dict({key: value for key, value in (ir.get('argDefaults') or {}).items() if not key.startswith('_')}, **embedded_args)
    nodes = ir["nodes"]
    lists = ir.get("lists") or {}
    nodes_by_id = {x.get("id"): x for x in nodes}
    modern = replay_features(ir, embedded_args)
    tree_guard = ir.get("treeGuard", True)
    measure_nodes = [n for n in nodes if n.get("isolation") == "measure"]
    worktree_nodes = [n for n in nodes if worktree_base_node(n)]
    used = sorted({n["contract"] for n in nodes if not is_reduce(n)}
                  | ({"VerdictV1"} if any(panel_size(n) for n in nodes) else set())
                  | ({"JudgmentV1"} if any(judge_size(n) for n in nodes) else set())
                  # The advisor emits DecisionV1 whether or not a node
                  # declares it, so its schema has to be in scope.
                  | ({"DecisionV1"} if any(
                      x.get("actor", "agent") != "agent" for x in nodes) else set())
                  # The tree sentinel is not a node, but its schema still has
                  # to be in scope for the agent call to be schema-forced.
                  | ({"TreeCheckV1"} if tree_guard else set()))
    phases, seen_phase = [], set()
    for n in nodes:
        p = n.get("phase", "Run")
        if p not in seen_phase:
            seen_phase.add(p)
            phases.append(p)
    needs_panel = any(panel_size(n) for n in nodes)

    est = estimate_tokens(ir, contracts, specification, embedded_args)
    if not modern and embedded_args is None:
        # CLI preflight reports default-priced argument blind spots, while
        # legacy source bytes (and therefore runtime keys) stay unchanged.
        est = dict(est, unpriced=[(label, ids) for label, ids in est['unpriced']
                                  if not label.endswith('(priced at default)')])
    launch = launch_requirements(ir, embedded_args)
    version = compiler_version()
    plugin = _sibling("plugin_identity").current()
    L = []
    a = L.append
    a("// GENERATED by fluxpoint compile-graph.py — DO NOT EDIT.")
    a(f"// compiled by fluxpoint {version}; launch requirements below belong to this version.")
    a("// Source of truth is the ```json graph-ir block in WORK.md.")
    a("// Regenerate with /fluxpoint:graph-run (or compile-graph.py).")
    a(f"// estimate: ~{est['total']:,} tokens across {est['calls']} agent call(s), "
      f"{est['cold']} cold prefill(s), prompt-cache TTL {est['ttl']} "
      f"(stated assumptions live in compile-graph.py; metrics.py checks them "
      f"against spent)")
    if unpriced_note(est):
        a(f"// {unpriced_note(est)}")
    a("export const meta = {")
    a(f"  name: {js_str(ir.get('name') or 'graph-campaign')},")
    a(f"  description: {js_str(ir['campaign'])},")
    a(f"  compilerVersion: {js_str(version)},")
    a("  specificationContext: " + js_str(ir.get("specificationContext", "inline")) + ",")
    a("  plugin: " + json.dumps(plugin, ensure_ascii=False, sort_keys=True) + ",")
    a("  launchRequirements: " + json.dumps(public_launch_requirements(launch)) + ",")
    a("  phases: [")
    for p in phases:
        a(f"    {{ title: {js_str(p)} }},")
    a("  ],")
    a("}")
    a("const PLUGIN = " + json.dumps(plugin, ensure_ascii=False, sort_keys=True) + ";")
    a("")
    a("// --- contracts (from contracts/*.schema.json, referenced by name) ---")
    a("const C = {")
    for name in used:
        a(f"  {json.dumps(name)}: {json.dumps(contracts[name], indent=2)},")
    a("}")
    a("")
    a("// --- inputs: normalize object | JSON string | bare string, fail loudly ---")
    if embedded_args is not None:
        import hashlib
        packed = json.dumps(embedded_args, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        a('const ARGS = ' + packed + ';')
        a('const ARGS_SHA256 = ' + json.dumps(hashlib.sha256(packed.encode('utf-8')).hexdigest()) + ';')
    a("const A =")
    a("  args && typeof args === 'object'")
    a("    ? args")
    a("    : typeof args === 'string' && args.trim()")
    a("    ? (() => { try { return JSON.parse(args) } catch { return { target: args } } })()")
    a("    : {}")
    if modern or replay_state is not None:
        import hashlib
        packed_state = json.dumps(replay_state or {}, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)
        a('const REPLAY_STATE = JSON.parse(' + js_str(packed_state) + ');')
        a('const REPLAY_STATE_SHA256 = ' + json.dumps(hashlib.sha256(packed_state.encode('utf-8')).hexdigest()) + ';')
        a("for (const key of ['_memo', '_prefix', '_capture', '_ledgerCalls']) if (Object.prototype.hasOwnProperty.call(A, key)) throw new Error('compiled replay state cannot be overridden inline: ' + key)")
        a("Object.assign(A, REPLAY_STATE)")
    if embedded_args is not None:
        a("for (const key of Object.keys(A)) if (!key.startsWith('_')) throw new Error('embedded launch argument cannot be overridden inline: ' + key)")
        a("Object.assign(A, ARGS)")
    for req in launch["args"]:
        shape = req["name"] + (" {" + ", ".join(req["fields"]) + "}" if req["fields"] else "")
        message = (f"compiled by fluxpoint {version}, which needs args.{shape} from {req['producer']} "
                   f"({req['condition']}); refresh graph-run instructions if they omit this requirement")
        if req["name"] == "_base":
            message += "; include git status --porcelain, even when clean (empty string); no base was passed or its shape is stale"
        check = re.sub(r"\bv\b", "value", req["check"])
        prefix = "" if req["required"] else f"A[{js_str(req['name'])}] !== undefined && "
        a(f"if ({prefix}((value) => {check})(A[{js_str(req['name'])}])) throw new Error({js_str(message)})")
    for k, v in (ir.get("argDefaults") or {}).items():
        condition = f"!Object.prototype.hasOwnProperty.call(A, {js_str(k)})" if embedded_args is not None else f"!A[{js_str(k)}]"
        a(f"if ({condition}) A[{js_str(k)}] = {js_str(v)}")
    a(f"const campaign = {js_str(ir['campaign'])}")
    no_resume = no_resume_reach(ir)
    if no_resume:
        a("// --- resume: never ---")
        a("// Each node below is a review that runs once. A resume replays the longest")
        a("// unchanged prefix of calls and runs the rest again, so resuming a run that")
        a("// started one rolls it a second time under the same record. This launch")
        a("// names a source run when it is a resume; what that run started comes from")
        a("// the launcher's reading of its record, from prior results carried in, and")
        a("// from the replay state compiled into this script, which is read whether or")
        a("// not a source is named. A resume that does not say what its source started")
        a("// cannot be shown to stop short, and is refused.")
        a("const NO_RESUME = " + json.dumps(no_resume, sort_keys=True))
        a("{")
        a("  const resumed = A._resumeFromRunId !== undefined && A._resumeFromRunId !== null")
        a("  const held = new Set(), owner = label => typeof label === 'string' && label && !label.endsWith(':advice') ? label.split(':')[0] : null")
        a("  for (const entry of Array.isArray(A._prefix) ? A._prefix : []) { const id = owner(entry && entry.label); if (id) held.add(id) }")
        a("  for (const entry of Object.values(A._memo && typeof A._memo === 'object' ? A._memo : {})) { const id = owner(entry && (entry.node || (entry.payload || {}).id)); if (id) held.add(id) }")
        a("  for (const entry of Object.values(A._ledgerCalls && typeof A._ledgerCalls === 'object' ? A._ledgerCalls : {})) { const id = owner(entry && entry.node); if (id) held.add(id) }")
        a("  for (const [id, value] of Object.entries(A._priorResults && typeof A._priorResults === 'object' ? A._priorResults : {})) if (value !== null && value !== undefined && !(Array.isArray(value) && !value.length)) held.add(id)")
        a("  const reach = Array.isArray(A._resumeReach) ? A._resumeReach : null")
        a("  for (const id of reach || []) held.add(String(id))")
        a("  for (const [node, after] of Object.entries(NO_RESUME)) {")
        a("    const hit = after.filter(id => held.has(id))")
        a("    if (hit.length) throw new Error(`RESUME-PAST-NO-RESUME-NODE: ${node} — the run this launch resumes${resumed ? ' (' + A._resumeFromRunId + ')' : ''} started ${hit.join(', ')}, and '${node}' declares \"resume\": \"never\". Launch fresh.`)")
        a("  }")
        a("  if (resumed && reach === null) throw new Error(`RESUME-REACH-UNKNOWN: this launch resumes ${A._resumeFromRunId} and does not say which nodes that run started (args._resumeReach), so nothing shows it stops before ${Object.keys(NO_RESUME).join(', ')}, which declare${Object.keys(NO_RESUME).length > 1 ? '' : 's'} \"resume\": \"never\". Assemble the resume with resume.py, which reads the recorded run.`)")
        a("}")
    a("// {{item...}} / {{A...}} render text as itself and structure as JSON.")
    a("function tokenText(v) { return v !== null && typeof v === 'object' ? JSON.stringify(v) : String(v) }")
    a("function longPreamble() { return " + js_str(LONG_PREAMBLE) + "; }")
    if specification:
        projected = project_specification(specification, ir)
        a("const SPECIFICATION = " + json.dumps(projected, ensure_ascii=False))
        prefix = SPEC_PREAMBLE + (reference_context_prefix(projected, plugin) if projected.get("contextMode") == "reference" else "")
        a("function specificationPreamble() { return " + js_str(prefix) + " + JSON.stringify(SPECIFICATION) + '\\n'; }")
    a("// Resolved inputs are logged, never silently defaulted behind your back.")
    a("log(`inputs: ${JSON.stringify(A)}`)")
    # What the spec priced, next to what the run will meter. The profile is
    # per node — effort, model, calls, estimated tokens — so a later sweep of
    # effort settings has a per-role number to compare against `spent`.
    a("// --- cost: what the compiler estimated, so the run can be held to it ---")
    a("const ESTIMATE = " + json.dumps(
        {"total": est["total"], "calls": est["calls"], "cold": est["cold"],
         "cacheTtl": est["ttl"]}, sort_keys=True))
    a("const PROFILE = " + json.dumps(est["perNode"], sort_keys=True))
    a(f"log(`estimate: ~${{ESTIMATE.total}} tokens across ${{ESTIMATE.calls}} call(s), "
      f"${{ESTIMATE.cold}} cold prefill(s), prompt-cache TTL {est['ttl']}`)")
    blocking = [n for n in nodes if n.get("foreach") or n.get("repeat") or panel_size(n)
                or n.get("actor", "agent") != "agent"]
    if blocking:
        if CACHE_TTLS.get(est["ttl"], 300) >= 3600:
            a("log('prompt cache: this graph fans out or parks and declares a 1-hour "
              "TTL — run it in a session configured for one, or every hop below is "
              "a cold prefill the estimate did not charge for')")
        else:
            a("log('prompt cache: this graph fans out or parks under the default "
              "5-minute TTL — the parent prefix expires while it blocks, and every "
              "hop is priced cold; declare budget.cacheTtl 1h once the session "
              "provides it')")
    a("")
    if lists:
        a("// --- lists ---")
        for name, items in lists.items():
            a(f"const {list_var(name)} = {json.dumps(items, indent=2)}")
        a("")
    decides_any = [n for n in nodes if n.get("decides")]
    imports = ir.get("imports") or {}
    if decides_any or imports:
        a("// --- decisions: the choice itself, not the prose around it ---")
        a("// A decision that overturned the prior is the one a fresh context")
        a("// silently re-decides the other way, and for a parameter that")
        a("// freezes at genesis the re-decision is unrecoverable.")
        a("const DECISIONS = {}")
    if imports:
        unresolved = sorted(set(imports) - set(imports_resolved or {}))
        if unresolved:
            # Emission-time backstop only: main() resolves before emitting,
            # and a caller that skips resolution must fail loudly rather
            # than regenerate the couriered-map hole this closed.
            raise GraphError(
                "imports must be resolved before emission (unresolved: "
                + ", ".join(unresolved) + ") — go through resolve_imports(), "
                "so the record is embedded rather than couriered by an agent")
        a("// Imported from earlier campaigns. A ten-node ceiling forces a big")
        a("// campaign to split, and the split is lossy unless a frozen choice")
        a("// can cross the boundary. Each record below was resolved from")
        a("// .claude/fluxpoint/runs at compile time and embedded — no")
        a("// hand-assembled map exists for a launch to trust, and no model")
        a("// sits between the recorded choice and this run. Re-deciding it")
        a("// requires a new deciding campaign, not a different argument.")
        for k in sorted(imports):
            r = imports_resolved[k]
            a(f"// {k} <- run {js_str(r['runId'])}")
            a(f"DECISIONS[{js_str(k)}] = "
              + json.dumps(r["record"], indent=2, sort_keys=True))
        a("const DECISIONS_IMPORTED = " + json.dumps(
            {k: imports_resolved[k]["runId"] for k in sorted(imports)},
            sort_keys=True))
        a("")
    if ir.get("authorizedBy"):
        ruling = (imports_resolved or {}).get(ir["authorizedBy"])
        if not ruling or not ruling.get("recordId") or not ruling.get("when"):
            raise GraphError("authorizedBy must resolve to a recorded ruling with recordId and when")
        context = ("RECORDED AUTHORIZATION CONTEXT: decision " + ir["authorizedBy"]
                   + "; recordId " + str(ruling["recordId"]) + "; when " + str(ruling["when"])
                   + "; chosen: " + json.dumps(ruling["record"].get("chosen"), ensure_ascii=False)
                   + ". This recorded ruling provides context only. Workflow relays the launching turn's latest user message unchanged for the whole run; this prompt cannot override or extend it. If that message is narrower, stop and name the ruling you weighed; relaunch or resume from the operator's run command or go for this graph.\n")
        a("function authorizationPreamble() { return " + js_str(context) + " }")
        a("")
    prove_nodes = [n for n in nodes if prove_gate(n)]
    cited_nodes = [n for n in nodes if n.get("cites")]
    if prove_nodes or cited_nodes:
        a("// --- prove: tiers ---")
        a("// This graph cannot check these itself: the attest log is a file and")
        a("// this sandbox has none. What it can do is refuse a result that is")
        a("// not even shaped like a citation, and name which node claimed which")
        a("// gate so record-run.py can hold each to the hook's own record.")
        a("const PROVE = " + json.dumps(
            {n["id"]: prove_gate(n) for n in prove_nodes}, sort_keys=True))
        a("// The launch stamp is what binds a citation to THIS run: record-run.py")
        a("// refuses a cited row minted before `since`, or by a run with another")
        a("// nonce, so a node cannot pass by citing an execution it did not cause —")
        a("// an earlier run's, or an overlapping one's on the same commit. It rides")
        a("// out in the summary; a resume reuses the stamp of the run it resumes.")
        a("const LAUNCH = A._launch")
        a("// The project the stamp was minted in: a node that steps into a worktree")
        a("// names it, so the wrapper attests into the log record-run.py reads.")
        # Single-quoted for bash: inside double quotes a `$` or a backtick in
        # the path would still expand, and run.
        a("const ROOT_ARG = typeof LAUNCH.root === 'string' && LAUNCH.root ? \" --root '\" + LAUNCH.root.replace(/'/g, \"'\\\\''\") + \"'\" : ''")
        a("// Injected ahead of each prove: node's prompt. The nonce is what makes")
        a("// the witness's row this run's; a gate run without it is cited as STALE.")
        a('const quoteShell = value => "\'" + String(value).replace(/\'/g, "\'\\\\\'\'") + "\'"')
        a("const ATTEST = 'bash ' + quoteShell(PLUGIN.root + '/scripts/py.sh') + ' attest.py --plugin-pin-b64 " + plugin_pin_b64(plugin) + "'")
        a("function provePreamble(gate) {")
        a("  return longPreamble() + (gate === 'ci'")
        a("    ? `PROVE GATE ci — ask the forge, never choose the commit yourself: run ${ATTEST} --ci${ROOT_ARG} --pr <the pull request> --wait --nonce ${LAUNCH.nonce} (or --ref <branch>), and return gate 'ci', the exit and attestId it prints, and the sha it names. Whatever merges after this gate must pin that sha (gh pr merge --match-head-commit <sha>).\\n\\n`")
        a("    : `PROVE GATE ${gate} — use the pinned witness command, which verifies the compiler identity before executing the declared gate: ${ATTEST} --run ${gate}${ROOT_ARG} --detach --nonce ${LAUNCH.nonce} and collect it with foreground ${ATTEST} --await <token>${ROOT_ARG}. A red whose wrapper row carries fault can be settled only by ${ATTEST} --rerun-fault <attestId>${ROOT_ARG} --detach --nonce ${LAUNCH.nonce}; await its one sequential native/reference pair and cite the pair. Every other red stays red. Never rerun until green: a later pass does not erase any unsettled red at the same tree and nonce. Return gate '${gate}', the exit, the full judged commit sha, and the attestId the witness recorded (${ATTEST} --last ${gate}${ROOT_ARG} --nonce ${LAUNCH.nonce} prints it). Run each of these commands exactly as written. They begin with bash and the plugin's py.sh, which is the spelling the isolation check accepts and the one that picks the right shell on Windows; if another spelling is refused, come back to this one and never start attest.py with python directly.\\n\\n`)")
        a("}")
        a("const CITES = " + json.dumps({n['id']: n['cites'] for n in cited_nodes}, sort_keys=True))
        a("function citesPreamble(gates) {")
        a("  return `INDEPENDENT STEP CITATIONS: for gate ci use ${ATTEST} --ci with the forge target directly; no local alias exists. For each other gate of ${JSON.stringify(gates)}, start the manifest's local lane with ${ATTEST} --run <gate>${ROOT_ARG} --detach --nonce ${LAUNCH.nonce}. Concurrently poll ${ATTEST} --reuse <gate>${ROOT_ARG} --pr <PR> --wait --nonce ${LAUNCH.nonce} (or --ref <branch>), in foreground slices of at most 570 seconds. Coverage, witness pins and packet base come only from the manifest. Undecided (3) means continue/collect the local lane, never pass. A completed failure from either source is red even if the other is green. Only a green forge result may cancel the local token with ${ATTEST} --cancel <token>${ROOT_ARG}; collect/await cancellation and inspect whether the local lane already completed red. Never end your turn with a local lane running. Return your normal contract plus sha (the full judged commit) and citations: exactly one {gate, exit, attestId, sha, target} per declared step, with full judged SHA and target pr:N or ref:branch. For a local winner retain sha and target as well, so record-run checks the other source for red. Never cite a builder's local row.\\n\\n`")
        a("}")
        a("function judgedSchema(schema) { return { ...schema, required: [...new Set([...(schema.required || []), 'sha'])], properties: { ...schema.properties, sha: {type:'string', pattern:'^[0-9a-f]{40}$'} } } }")
        a("function citationSchema(schema, gates) {")
        a("  return { ...schema, required: [...new Set([...(schema.required || []), 'sha', 'citations'])], properties: { ...schema.properties, sha: { ...((schema.properties || {}).sha || {}), type: 'string', pattern: '^[0-9a-f]{40}$' }, citations: { type: 'array', minItems: gates.length, maxItems: gates.length, items: { type: 'object', additionalProperties: false, required: ['gate', 'exit', 'attestId', 'sha', 'target'], properties: { gate: { type: 'string', enum: gates }, exit: { type: 'integer' }, attestId: { type: 'string', minLength: 1 }, sha: { type: 'string', pattern: '^[0-9a-f]{40}$' }, target: { type: 'string', minLength: 1 } } } } } }")
        a("}")
        a("function stepCitations(id, r) {")
        a("  if (Array.isArray(r)) { for (const item of r) { const problem = stepCitations(id, item); if (problem) return problem }; return r.length ? null : `${id}: no step results` }")
        a("  const gates = CITES[id] || []; const claims = r && r.citations")
        a("  if (!Array.isArray(claims) || claims.length !== gates.length) return `${id}: missing step citations`")
        a("  for (const gate of gates) { const matching = claims.filter(c => c && c.gate === gate); if (matching.length !== 1) return `${id}: step ${gate} needs one citation`; if (!/^[0-9a-f]{40}$/.test(r.sha || '') || matching[0].sha !== r.sha) return `${id}: step ${gate} did not judge the node's exact sha`; const error = citation(id, gate, matching[0]); if (error) return error; if (matching[0].exit !== 0) return `${id}: step ${gate} is red` }")
        a("  return null")
        a("}")
        a("function citation(id, gate, r) {")
        a("  if (!r || typeof r !== 'object') return `${id}: no result to prove`")
        a("  if (r.gate !== gate) return `${id}: claims gate '${r.gate}', declared '${gate}'`")
        a("  if (typeof r.exit !== 'number') return `${id}: no integer exit`")
        a("  if (!r.attestId) return `${id}: no attestId — an exit code nothing witnessed`")
        a("  if (gate === 'ci' && !r.sha) return `${id}: CI verdict names no commit — the merge cannot be pinned to it`")
        a("  if (!/^[0-9a-f]{40}$/.test(r.sha || '')) return `${id}: verdict names no exact judged commit (sha)`")
        a("  return null")
        a("}")
        a("")
    if any(n.get("contract") == "RedTeamV1" for n in nodes):
        a("// --- red-team coherence: the verdict its own findings allow ---")
        a("// RedTeamV1 binds worstSeverity to the findings and refuses a SHIP over")
        a("// HIGH or CRITICAL, but a runtime validator that skipped conditional")
        a("// keywords would let exactly that through to the next node — often a")
        a("// person about to sign. Re-derived here from the findings, in code.")
        a("const SEVERITY_RANK = { NONE: 0, LOW: 1, MEDIUM: 2, HIGH: 3, CRITICAL: 4 }")
        expected = {n["id"]: list_var(n["foreach"]) for n in nodes if n.get("contract") == "RedTeamV1" and n.get("foreach")}
        a("const RED_TEAM_EXPECTED = {" + ", ".join(json.dumps(k) + ": " + v for k, v in expected.items()) + "}")
        a("const RED_TEAM_CHECKS = {}")
        a("const REVIEW_GATE_EVIDENCE = {}")
        a("const REVIEW_GATE_NODES = " + json.dumps({node['id']: {'prove': prove_gate(node), 'cites': node.get('cites', [])} for node in nodes if prove_gate(node) or node.get('cites')}))
        a("function gateEvidencePreamble(id) {")
        a("  const pointers = []; const nonce = (A._launch || {}).nonce || null")
        a("  for (const [node, declaration] of Object.entries(REVIEW_GATE_NODES)) for (const r of (Array.isArray(RESULTS[node]) ? RESULTS[node] : [RESULTS[node]]).filter(Boolean)) {")
        a("    const rows = declaration.prove ? [{...r, gate: declaration.prove}] : (Array.isArray(r.citations) ? r.citations : []).filter(c => c && declaration.cites.includes(c.gate))")
        a("    for (const row of rows) if (row && typeof row.attestId === 'string') pointers.push({node, gate: row.gate, attestId: row.attestId, exit: row.exit, sha: row.sha || null, logSha256: row.logSha256 || null, nonce, runtime: row.runtime || null})")
        a("  }")
        a("  REVIEW_GATE_EVIDENCE[id] = pointers")
        a("  if (!pointers.length) return ''")
        a("  return 'UPSTREAM SUITE EVIDENCE — candidate witness pointers, not worker proof. Read each applicable source row with ' + ATTEST + ' --show <attestId>' + ROOT_ARG + ' --nonce ' + nonce + '. A green row at the reviewed head and launch is suite evidence: cite it and do not rerun a covered suite. Spend tool time on attacks, valid controls and new PoCs. Rerun only for a named claim and record that reason. coverage.suites names claimed gate coverage; coverage.citedGates contains reused {gate,attestId,exit,sha,logSha256,nonce,runtime?}; coverage.executedGates records your own witnessed runs with a reason naming the claim. Missing/red/stale evidence is a blocker. Unknown runtime remains unknown. The recorder validates all citations against source rows.\\n' + JSON.stringify(pointers) + '\\n'")
        a("}")
        a("function reviewGateCitationIssue(c) {")
        a("  const suites = c.suites === undefined ? [] : c.suites, reused = c.citedGates === undefined ? [] : c.citedGates, own = c.executedGates === undefined ? [] : c.executedGates")
        a("  if (!Array.isArray(suites) || suites.some(g => typeof g !== 'string' || !g) || new Set(suites).size !== suites.length || !Array.isArray(reused) || !Array.isArray(own)) return 'invalid review suite coverage'")
        a("  const claims = [...reused, ...own], heads = new Set((c.subject || []).map(s => s.head)), nonce = (A._launch || {}).nonce")
        a("  if (claims.some(r => !r || typeof r.gate !== 'string' || !r.gate || typeof r.attestId !== 'string' || !r.attestId || !/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i.test(r.sha || '') || !/^[0-9a-f]{64}$/.test(r.logSha256 || '') || r.exit !== 0 || typeof r.nonce !== 'string' || r.nonce !== nonce || !heads.has(r.sha))) return 'review citation is malformed, red or names another head/launch'")
        a("  if (new Set(claims.map(r => r.gate + ':' + r.attestId)).size !== claims.length) return 'review repeats an execution citation'")
        a("  if (suites.some(g => !claims.some(r => r.gate === g))) return 'review suite claim has no execution witness'")
        a("  if (own.some(r => typeof r.reason !== 'string' || r.reason.trim().length < 10)) return 'own suite rerun must name the claim it tests'")
        a("  const offered = Object.values(REVIEW_GATE_EVIDENCE).flat()")
        a("  if (own.some(r => offered.some(p => p.gate === r.gate && p.attestId === r.attestId))) return 'own rerun cites an upstream execution; record it as reused'")
        a("  if (reused.some(r => !offered.some(p => p.gate === r.gate && p.attestId === r.attestId))) return 'review citation was not offered by an upstream gate'")
        a("  return null")
        a("}")
        terminals = {}
        for gate in nodes:
            if gate.get("contract") != "RedTeamV1" or not gate.get("haltWhen"):
                continue
            sources = red_team_sources(gate, ir)
            if not sources:
                continue
            stages, visited, pending = [], set(), [gate]
            while pending:
                current = pending.pop()
                deps = after_ids(current) + ([(current.get("reduce") or {}).get("from")] if current.get("reduce") else [])
                for dep in deps:
                    if not isinstance(dep, str) or dep in visited:
                        continue
                    visited.add(dep)
                    producer = nodes_by_id.get(dep)
                    if producer:
                        if producer.get("contract") == "RedTeamV1" or is_reduce(producer):
                            stages.append(dep)
                        pending.append(producer)
            terminals[gate["id"]] = {"sources": sources, "stages": stages,
                                     **({"blockAbove": gate["blockAbove"]} if gate.get("blockAbove") else {})}
        a("const RED_TEAM_TERMINALS = " + json.dumps(terminals))

        a("// A claim's identity for the panel. `by` is the dedupeBy of a reduce the graph put between the")
        a("// lenses and the panel. A claim missing any of those fields keeps its exact text as its key, so")
        a("// an absent field never merges two claims.")
        a(f"const RED_TEAM_PROSE_KEY = {json.dumps(list(RED_TEAM_PROSE_KEY))}")
        a("const redTeamClaimKey = (f, by) => {")
        a("  const keyed = Array.isArray(by) && by.length && by.every(k => f && f[k] !== undefined && f[k] !== null && String(f[k]).trim() !== '')")
        a("  return JSON.stringify([keyed ? 'key' : 'text', ...(keyed ? by : RED_TEAM_PROSE_KEY).map(k => f && f[k])])")
        a("}")
        a("function redTeamClaims(ids) { return ids.flatMap(id => (Array.isArray(RESULTS[id]) ? RESULTS[id] : []).flatMap(r => Array.isArray(r && r.findings) ? r.findings : [])) }")

        a("function redTeamPreamble(ids) { return 'RAW LENS COVERAGE — bind the final verdict to these completed source reviews. Missing coverage, blockers, mismatched snapshots or incomplete sampling must be stated and cannot silently become full coverage.\\n' + JSON.stringify(ids.map(id => ({ node: id, reviews: (Array.isArray(RESULTS[id]) ? RESULTS[id] : [RESULTS[id]]).filter(Boolean).map(r => ({ verdict: r.verdict, findingCount: (r.findings || []).length, coverage: r.coverage || null, blockers: (r.review || {}).blockers || [] })) }))) + '\\n'; }")
        a("// A claim every refuter confirmed may ship beside a SHIP only under the gate's blockAbove, at the")
        a("// worst severity its wordings and its refuters gave it, carried in followups and in findings.")
        a("function redTeamFollowupProblem(row, by, result, limit, blockAbove) {")
        a("  if (row.kills > 0) return 'a divided panel leaves a claim unresolved'")
        a("  const votes = Array.isArray(row.votes) ? row.votes : []")
        a("  if (votes.length !== row.cast || votes.some(v => !v || !['LOW','MEDIUM','HIGH','CRITICAL'].includes(v.severity))) return 'a standing claim lacks a severity from every refuter'")
        a("  const agreed = [row, ...(Array.isArray(row.restatements) ? row.restatements : []), ...votes].reduce((w, x) => Math.max(w, SEVERITY_RANK[x && x.severity] || 0), 0)")
        a("  const name = Object.keys(SEVERITY_RANK).find(k => SEVERITY_RANK[k] === agreed)")
        a("  if (agreed > limit) return `a ${name} claim survives above blockAbove ${blockAbove}`")
        a("  const same = f => !!f && typeof f === 'object' && redTeamClaimKey({ ...f, severity: row.severity }, by) === redTeamClaimKey(row, by)")
        a("  const carried = (Array.isArray(result.followups) ? result.followups : []).filter(same)")
        a("  if (!carried.length) return `a standing ${name} claim has no follow-up`")
        a("  const understated = carried.find(f => f.severity !== name)")
        a("  if (understated) return `follow-up rates a ${name} claim ${understated.severity}`")
        a("  if (carried.some(f => ['target','reproduction'].some(k => typeof f[k] !== 'string' || !f[k].trim()))) return 'follow-up needs a target and a reproduction'")
        a("  if (!(Array.isArray(result.findings) ? result.findings : []).some(f => same(f) && f.severity === name)) return 'follow-up is missing from the final findings'")
        a("  return null")
        a("}")
        a("function redTeamSourceProblem(ids, result, judged, blockAbove) {")
        a("  if (!result || result.verdict !== 'SHIP') return null")
        a("  const checks = Object.values(RED_TEAM_CHECKS).filter(c => ids.some(id => c.ids.includes(id)))")
        a("  const limit = SEVERITY_RANK[blockAbove] || 0, followed = new Set()")
        a("  if (checks.some(c => c.unresolved || c.rows.some(v => v.unverified || v.cast !== c.requested || (!limit && v.kills !== c.requested)))) return 'final verdict drops a surviving or unverified claim'")
        a("  for (const c of checks) for (const row of c.rows.filter(v => v.kills !== c.requested)) {")
        a("    const problem = redTeamFollowupProblem(row, c.keyBy, result, limit, blockAbove)")
        a("    if (problem) return problem")
        a("    followed.add(row)")
        a("  }")
        a("  if (checks.some(c => c.rows.some(v => ['MEDIUM','HIGH','CRITICAL'].includes(v.severity) && c.requested < 3))) return 'MEDIUM+ claim requires three independent refuters'")
        a("  for (const claim of redTeamClaims(ids)) {")
        a("    const votes = checks.flatMap(c => c.rows.filter(v => redTeamClaimKey(v, c.keyBy) === redTeamClaimKey(claim, c.keyBy)))")
        a("    if (!votes.length || votes.some(v => v.unverified || (v.kills < v.cast && !followed.has(v)))) return 'final verdict drops an unchecked, surviving or unverified claim'")
        a("  }")
        a("  for (const id of ids) {")
        a("    const expected = RED_TEAM_EXPECTED[id] || []")
        a("    const returned = Array.isArray(RESULTS[id]) ? RESULTS[id] : []")
        a("    if (returned.length !== expected.length) return 'final verdict omits a dead or missing source attacker'")
        a("    const named = returned.flatMap(r => ((r || {}).coverage || {}).lenses || [])")
        a("    if (expected.some(item => typeof item.key === 'string' && !named.includes(item.key))) return 'final verdict omits a configured source lens'")
        a("  }")
        a("  const final = result.coverage || {}, sources = ids.flatMap(id => Array.isArray(RESULTS[id]) ? RESULTS[id] : [])")
        a("  const identity = c => JSON.stringify((c.subject || []).slice().sort((a,b) => String(a.repository).localeCompare(String(b.repository))))")
        a("  let attackers = 0")
        a("  for (const source of sources) {")
        a("    const c = source.coverage")
        a("    if (source.verdict === 'BLOCK' && !(source.findings || []).length) return 'source lens blocked without a refutable claim'")
        a("    if (redTeamCoverageIssue(c)) return 'source lens lacks complete pinned coverage'")
        a("    if (identity(c) !== identity(final)) return 'source lens coverage names a different snapshot or diff counts'")
        a("    if (redTeamUnresolved(source)) return 'source lens has unresolved coverage blockers'")
        a("    if (c.sampled && !final.sampled) return 'final verdict hides sampled source coverage'")
        a("    if (c.lenses.some(lens => !(final.lenses || []).includes(lens))) return 'final verdict omits a source lens'")
        a("    attackers += Number.isInteger(c.attackers) ? c.attackers : 0")
        a("  }")
        a("  return !sources.length || final.attackers !== attackers ? 'final verdict misstates completed attacker coverage' : null")
        a("}")
        a("function redTeamUnresolved(r) {")
        a("  if (r.review === undefined) return false")
        a("  if (!r.review || typeof r.review !== 'object' || Array.isArray(r.review)) return true")
        a("  return ['blockers','unverified','deadLenses'].some(k => r.review[k] !== undefined && (!Array.isArray(r.review[k]) || r.review[k].length > 0))")
        a("}")
        a("function redTeamCoverageIssue(c) {")
        a("  if (!c || !Array.isArray(c.subject) || !c.subject.length || !Number.isSafeInteger(c.attackers) || c.attackers < 1 || !Array.isArray(c.lenses) || !c.lenses.length || c.lenses.some(x => typeof x !== 'string' || !x.trim()) || new Set(c.lenses).size !== c.lenses.length || typeof c.sampled !== 'boolean') return 'SHIP without complete coverage metadata'")
        a("  const oid = /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/i")
        a("  if (c.subject.some(s => !s || typeof s.repository !== 'string' || !s.repository.trim() || !oid.test(s.base) || !oid.test(s.head) || ['files','additions','deletions'].some(k => !Number.isSafeInteger(s[k]) || s[k] < 0)) || new Set(c.subject.map(s => s.repository)).size !== c.subject.length) return 'SHIP with invalid or unpinned reviewed range/counts'")
        a("  return reviewGateCitationIssue(c)")
        a("}")
        a("function redTeamIncoherent(r) {")
        a("  if (!r || typeof r !== 'object') return null")
        a("  if (!['SHIP','BLOCK'].includes(r.verdict) || !Array.isArray(r.findings)) return 'invalid red-team verdict or findings array'")
        a("  if (r.findings.some(f => !f || !Object.prototype.hasOwnProperty.call(SEVERITY_RANK, f.severity) || f.severity === 'NONE' || ['finding','exploit_path','minimal_fix'].some(k => typeof f[k] !== 'string'))) return 'malformed finding or unknown severity cannot be omitted'")

        a("  if (r.verdict === 'SHIP') {")
        a("    const c = r.coverage")
        a("    if (redTeamUnresolved(r)) return 'SHIP has unresolved coverage or exploit blockers'")
        a("    const issue = redTeamCoverageIssue(c); if (issue) return issue")
        a("  }")
        a("  const worst = (Array.isArray(r.findings) ? r.findings : [])")
        a("    .reduce((w, f) => Math.max(w, SEVERITY_RANK[f && f.severity] || 0), 0)")
        a("  const name = Object.keys(SEVERITY_RANK).find(k => SEVERITY_RANK[k] === worst)")
        a("  if (r.verdict === 'SHIP' && worst >= SEVERITY_RANK.HIGH) return `SHIP over a ${name} finding`")
        a("  // A repo-local RedTeamV1 without the ordinal is still held to the SHIP rule.")
        a("  if (('worstSeverityRank' in r || 'worstSeverity' in r) &&")
        a("      (r.worstSeverityRank !== worst || SEVERITY_RANK[r.worstSeverity] !== worst))")
        a("    return `worstSeverity ${r.worstSeverity}/${r.worstSeverityRank} disagrees with its findings, whose worst is ${name}`")
        a("  return null")
        a("}")
        a("")
    mem_nodes = [n for n in nodes if n.get("memory")]
    seeds = sorted({n["memory"]["seed"] for n in mem_nodes if n["memory"].get("seed")})
    if mem_nodes:
        a("// --- lessons: what earlier campaigns established ---")
        a("// Rows are filed by record-run.py from this summary, never written")
        a("// by an agent, and keyed by the same dedupe fields the IR already")
        a("// declares — so cross-run identity costs no new vocabulary.")
        a("const MEMORY = []")
        a("const MEMORY_SEEDED = {}")
    if seeds:
        a("// Seeds are ADVISORY and only ever reach a prompt. Seeding the")
        a("// dedup set instead would silently drop a re-found item, which is")
        a("// precisely how a stale lesson hides a live regression: the finder")
        a("// reports it, the loop discards it as already-known, and the sweep")
        a("// reads clean. So a seeded key tells the finder where the frontier")
        a("// was; it never decides what this run is allowed to find.")
        a("const _seedSrc = (A && A._seen) || {}")
        for tag in seeds:
            a(f"MEMORY_SEEDED[{js_str(tag)}] = "
              f"((_seedSrc[{js_str(tag)}] || {{}}).keys || []).length")
        a("// A first sweep and one whose loader never ran look identical from")
        a("// inside; the count rides out in the summary so they do not read")
        a("// the same in the record.")
        for tag in seeds:
            a(f"log(`memory: seeded ${{MEMORY_SEEDED[{js_str(tag)}]}} prior key(s) "
              f"for tag {tag}`)")
        a("")
    pri_tags = sorted({n["memory"]["seed"] for n in mem_nodes
                       if n["memory"].get("priors") and n["memory"].get("seed")})
    if pri_tags:
        a("// Killed priors ride into refuter prompts: the objection that")
        a("// killed a claim once is the argument a fresh panel would pay a")
        a("// full fan-out to rediscover. Priors, never verdicts — the code")
        a("// may have changed, so a re-found item is still judged on its")
        a("// merits and a prior can be overturned by anyone who reads it.")
        a("const PRIORS = {}")
        for tag in pri_tags:
            a("{")
            a(f"  const k = ((_seedSrc[{js_str(tag)}] || {{}}).killed || [])"
              f".slice(0, 5)")
            a(f"  PRIORS[{js_str(tag)}] = k.length")
            a("    ? `Related claims earlier panels KILLED — priors, not "
              "verdicts; the code may have changed since:\\n` +")
            a("      k.map(p => `- ${String(p.claim || '').slice(0, 400)}"
              "${p.objection ? ` [killed because: "
              "${String(p.objection).slice(0, 400)}]` : ''}`).join('\\n') + "
              "`\\n\\n`")
            a("    : ''")
            a("}")
        a("")
    parked = [n for n in nodes if n.get("actor", "agent") != "agent"]
    if parked:
        a("// --- actors: nodes no agent can run ---")
        a("// Without this the engine had two answers for a node it could not")
        a("// complete: halt everything, or drop it and continue with a null.")
        a("// Neither is 'this one is blocked, work the other branches'.")
        a("const RELEASES = A._releases")
        a("// Blocked is inherited: handing a dependent the literal null of a")
        a("// node nobody ran would report a failure where there is a wait.")
        a("const BLOCKED = new Set()")
        a("// A block handed over with no recommendation is a punt. Each")
        a("// one carries the reasoned alternative the advisor produced.")
        a("const RECOMMENDATIONS = {}")
        a("const WAITS = []")
        a("")
    if any(n.get("irreversible") for n in nodes):
        a("// --- irreversible effects: once-only ledger ---")
        a("// Resume is the flagship recovery path and also the operation that")
        a("// double-mints: repairing any upstream node re-fires everything")
        a("// after it. The ledger is consulted before every irreversible")
        a("// spawn, so replay-safety is structural rather than something the")
        a("// operator has to remember. It cannot help across a crash between")
        a("// the effect and the run's end — nothing this script can reach")
        a("// could, since it has no filesystem.")
        a("const LEDGER = A._ledger")
        a("const LEDGER_WRITES = []")
        if not modern:
            with open(os.path.join(os.path.dirname(__file__), 'graph-replay.js'), encoding='utf-8') as helpers:
                a(helpers.read().split('const CALL_RECORDS')[0])
        a("function ledgerKey(id, prompt) { return `${campaign}|${id}|sha256:${sha256(prompt)}` }")
        a("// Read prior FNV keys during migration so an already-fired effect never re-arms.")
        a("function legacyLedgerKey(id, prompt) {")
        a("  let h = 2166136261")
        a("  for (let i = 0; i < prompt.length; i++) {")
        a("    h ^= prompt.charCodeAt(i); h = Math.imul(h, 16777619)")
        a("  }")
        a("  return `${campaign}|${id}|${(h >>> 0).toString(16)}`")
        a("}")
        a("// Naming the campaign is not naming the effect: --confirm lists the")
        a("// node ids a human authorized, so a blanket yes cannot carry an")
        a("// unrelated ceremony along with it.")
        a("function confirmed(id) {")
        a("  return String((A && A.confirm) || '').split(',')")
        a("    .map(s => s.trim()).filter(Boolean).includes(id)")
        a("}")
        a("")
    if repair_loops(ir):
        a("const REPAIR_LAUNCH = A._launch")
        a("const REPAIR_PACKET = " + json.dumps(specification.get("path") if specification else None))
        residuals = [dict(claim, decisionId=did, recordId=value['recordId'])
                     for did, value in (imports_resolved or {}).items()
                     if str(value.get('recordId', '')).startswith('dec_')
                     for claim in value.get('record', {}).get('acceptedRepairClaims', [])]
        a("const REPAIR_RESIDUAL_RULINGS = " + json.dumps(residuals, ensure_ascii=True))
        a("const REPAIR_CONTEXT_BYTES = " + str((ir.get("budget") or {}).get("repairContextBytes", REPAIR_CONTEXT_BYTES)))
        a("function repairRoundDir(key, round) { return REPAIR_LAUNCH.root.replace(/[/\\\\]$/, '') + '/.claude/fluxpoint/rounds/' + REPAIR_LAUNCH.nonce + '/' + A._replayLaunchNonce + '/' + key + '/r' + round + '/'; }")
        a("const FIX_ORIGINS = []")
        with open(os.path.join(os.path.dirname(__file__), "repair-origins.js"), encoding="utf-8") as helpers:
            a(helpers.read())
        if any('subsetAttempts' in n['repeat'] for n in repair_loops(ir)):
            with open(os.path.join(os.path.dirname(__file__), "repair-subsets.js"), encoding="utf-8") as helpers:
                a(helpers.read())
        a("const REPAIR_DIFF_REVIEWS = []")
        plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # An absolute bash, not a bare `bash`: a seat may hand this argv to a
        # launcher with no shell, and on Windows CreateProcess resolves a bare
        # `bash` in System32 first, which is WSL's launcher.
        from process_tree import bash_path
        a("const REPAIR_PROOF_ARGV = " + json.dumps([bash_path().replace("\\", "/"),
                                                     os.path.join(plugin_root, "scripts", "py.sh").replace("\\", "/"),
                                                     "repair-proof.py"]))
        a("const REPAIR_REPLAY_ARGV = " + json.dumps([sys.executable.replace("\\", "/"), os.path.join(plugin_root, "scripts", "repair-replay.py").replace("\\", "/")]))
        a("const REPAIR_REVIEW_AGENT = " + js_str(os.path.join(plugin_root, "agents", "red-team-reviewer.md").replace("\\", "/")))
        with open(os.path.join(plugin_root, "workflows", "red-team.js"), encoding="utf-8") as source:
            catalogue = source.read()
        for name in ("LENSES", "REFUTERS"):
            match = re.search(r"const " + name + r" = \[\n.*?\n\]", catalogue, re.S)
            if not match:
                raise GraphError("repair review catalogue missing from workflows/red-team.js: " + name)
            a(match.group(0).replace("const " + name, "const REPAIR_REVIEW_" + name, 1))
        with open(os.path.join(os.path.dirname(__file__), "repair-proof.js"), encoding="utf-8") as helpers:
            a(helpers.read())
    if any(judge_size(n) for n in nodes):
        a("const WINNERS = {}")
    a("const RESULTS = {}")
    a("const PROVENANCE = []")
    if any(n.get("sameShaAs") for n in nodes):
        a("// Two nodes that must certify one head: this node's commit against an earlier node's.")
        a("function sameSha(id, r, other) {")
        a("  const exact = /^[0-9a-f]{40}$/, mine = r && r.sha, theirs = RESULTS[other] && RESULTS[other].sha")
        a("  if (!exact.test(mine || '') || !exact.test(theirs || '')) return `${id}: sameShaAs '${other}' needs an exact commit on both nodes, and one of them returned none`")
        a("  return mine === theirs ? null : `${id} judged ${mine} and '${other}' judged ${theirs}: the commit moved between the two, so they do not certify one head`")
        a("}")
    a("const RECURRING_CLASSES = []")
    a("// The optional data arg is structured, not prose: round counts, worker")
    a("// tallies, reduce before/after. metrics.py aggregates these across runs,")
    a("// and numbers buried in detail strings would make it parse sentences.")
    a("function note(id, status, detail, data) { PROVENANCE.push(data ? { node: id, status, detail: detail || '', data } : { node: id, status, detail: detail || '' }) }")
    # Which node returned which contract is known here and nowhere else.
    # Without it a reader of the summary has to guess a result's type from
    # its shape, and a recorder that guesses will eventually file a harness
    # exit code as a red-team verdict.
    a("// nodeId -> contract, so a consumer of the summary reads types rather")
    a("// than sniffing them out of the result's shape. A reduce node carries")
    a("// its source's contract: its output is that contract's items, fewer.")
    a("const CONTRACTS = {")
    for n in ir["nodes"]:
        c = n["contract"] if not is_reduce(n) else derived_contract(n, nodes_by_id)
        a(f"  {js_str(n['id'])}: {js_str(c)},")
    a("}")
    a("// Set whenever the campaign covered less ground than it set out to —")
    a("// budget declined work, or a sweep ended on its ceiling with more to")
    a("// find. It rides all the way out to the Evidence row, so a partial run")
    a("// can never be read as a clean one.")
    a("let INCOMPLETE = false")
    if worktree_nodes:
        a("let WRONG_BASE = false")
        a("const BASE_OBSERVATIONS = []")
    a("function summary(outcome) {")
    a("  const final = " + ("WRONG_BASE ? 'WRONG-BASE' : " if worktree_nodes else "") + "outcome === 'COMPLETE' && INCOMPLETE ? 'INCOMPLETE' : outcome")
    extra = f", compilerVersion: {js_str(version)}, plugin: PLUGIN"
    if worktree_nodes:
        extra += ", worktreeBase: { sha: BASE.sha, root: BASE.root, observations: BASE_OBSERVATIONS }"
    if embedded_args is not None:
        extra += ", argDefaults: " + json.dumps(ir.get('argDefaults') or {}, ensure_ascii=True) + ", rerunPlan: A._rerunPlan || null"
    if modern or replay_state is not None:
        extra += ", replayStateSha256: REPLAY_STATE_SHA256"
    if any((n.get("repeat") or {}).get("classBy") for n in nodes):
        extra += ", recurringClasses: RECURRING_CLASSES"
    if specification:
        extra += ", specification: SPECIFICATION.identity, specificationContext: SPECIFICATION.contextMode || 'inline'"
        if specification.get("path"):
            extra += ", specificationPath: SPECIFICATION.path"
    if any(n.get("irreversible") for n in nodes):
        extra += ", ledger: LEDGER_WRITES"
    if parked:
        extra += ", blocked: [...BLOCKED], waits: WAITS, recommendations: RECOMMENDATIONS"
    if decides_any or imports:
        extra += ", decisions: DECISIONS"
    if any(judge_size(n) for n in nodes):
        extra += ", winners: WINNERS"
    if mem_nodes:
        extra += ", memory: MEMORY, memorySeeded: MEMORY_SEEDED"
    if prove_nodes or cited_nodes:
        extra += ", prove: PROVE, cites: CITES, launch: LAUNCH"
    elif repair_loops(ir):
        extra += ", launch: REPAIR_LAUNCH"
    if repair_loops(ir):
        extra += ", repairAssuranceVersion: 2, fixOrigins: FIX_ORIGINS, repairDiffReviews: REPAIR_DIFF_REVIEWS, repairReadNonce: A._replayLaunchNonce, repairResidualRulings: REPAIR_RESIDUAL_RULINGS, repairFollowups: REPAIR_DIFF_REVIEWS.flatMap(r => r.followups || [])"
    if tree_guard:
        extra += ", tree: TREE"
    if modern:
        extra += ", replayProtocolVersion: 1, resumeMode: CAPTURE ? 'captured-prefix' : 'native', resumeSource: CAPTURE ? CAPTURE.source : null, ledgerReplays: LEDGER_REPLAYS, memoRecords: MEMO_RECORDS, callRecords: CALL_RECORDS, rejudges: REJUDGES"
        if any(n.get('pushes') for n in nodes):
            extra += ", pushAssuranceVersion: 1, pushReadNonce: A._replayLaunchNonce, pushChecks: PUSH_CHECKS"
        if not prove_nodes and not repair_loops(ir):
            extra += ", launch: A._launch"
    if embedded_args is not None:
        extra += ", argsSha256: ARGS_SHA256, evidenceUnpinned: A._evidenceUnpinned || []"
        if not modern and not prove_nodes and not repair_loops(ir):
            extra += ", launch: A._launch || null"
    if no_resume:
        # The declaration rides out in the record, so a later resume is held
        # to what this run was compiled with whatever the graph says by then.
        extra += ", noResume: NO_RESUME"
    reducers = [n["id"] for n in nodes if is_reduce(n)]
    if reducers:
        # Named so a consumer counting produced items can tell a reducer's
        # output (the same items, fewer) from work a node actually produced.
        extra += ", reducers: " + json.dumps(reducers)
    # What the run actually cost, next to what the spec priced. planned is
    # the compile-time worst case; spawned is the calls that really went out;
    # spent is the runtime's own token meter. Without these in the artifact,
    # fan-out efficiency and budget accuracy are vibes, not numbers.
    if (ir.get("budget") or {}).get("maxNodes") is not None:
        extra += ", spawned: SPAWNED, declined: DECLINED, declinedByTokens: DECLINED_BY_TOKENS, estimatedSpend: Math.round(SPENT_ESTIMATE), unpriced: UNPRICED"
    # spent is guarded: it is a newer runtime API than the rest of the
    # budget surface, and a summary that throws on an older runtime loses
    # the entire run record over a nice-to-have number.
    extra += (f", planned: {plan_node_count(ir)}, "
              "spent: (budget && typeof budget.spent === 'function') ? budget.spent() : null, "
              "estimate: ESTIMATE, profile: PROFILE")
    if imports:
        # Which run each imported record came from rides out in the summary,
        # so provenance can tell an imported decision from one this campaign
        # made — record-run.py files only the latter as new Decisions rows.
        extra += ", decisionsImported: DECISIONS_IMPORTED"
    # What the run was asked, minus the launcher's own state (_ledger,
    # _releases, _base, ...): an effort sweep scores a run against the case
    # it was launched for, and the summary is all record-run keeps.
    a("  const inputs = Object.fromEntries(Object.entries(A).filter(([k]) => !k.startsWith('_')))")
    if any(n.get("contract") == "RedTeamV1" for n in nodes):
        a("  const redTeamReviews = { terminals: RED_TEAM_TERMINALS, checks: RED_TEAM_CHECKS, expected: Object.fromEntries(Object.entries(RED_TEAM_EXPECTED).map(([id, items]) => [id, { attackers: items.length, lenses: items.map(x => x.key).filter(x => typeof x === 'string') }])) }")
        extra += ", redTeamReviews, reviewGateEvidence: REVIEW_GATE_EVIDENCE"
    a("  return { campaign, outcome: final, results: RESULTS, provenance: PROVENANCE,")
    a(f"           contracts: CONTRACTS, inputs{extra} }}")
    a("}")
    a("")
    budget_cfg = ir.get("budget") or {}
    floor = budget_cfg.get("verifyFloorTokens", 50000)
    node_floor = budget_cfg.get("nodeFloorTokens", floor)
    a("// --- budget: work nodes get their own floor, not just verification ---")
    a(f"const NODE_FLOOR = {int(node_floor)}")
    max_nodes = budget_cfg.get("maxNodes")
    if max_nodes is not None:
        a("// maxNodes was a compile-time estimate only, and the estimate leans on")
        a("// expectItems, which is a guess. A run that found more than expected")
        a("// could quietly exceed its own declared ceiling, so the ceiling is")
        a("// counted at run time too.")
        a(f"const MAX_NODES = {int(max_nodes)}")
        a("let SPAWNED = 0")
        a("// A declined spawn and a dead agent both come back null, and they are")
        a("// different sentences: one is the campaign hitting its own declared")
        a("// ceiling, the other is a worker failing. Call sites read these to")
        a("// file SKIPPED where record-run doctrine says budget-declined work")
        a("// is neither success nor failure — never DEAD, never a halt reason.")
        a("let DECLINED = 0")
        a("const DECLINED_LABELS = new Set()")
        a("// Which ceiling declined the last call, for the notes that file it.")
        a("let DECLINED_BY = 'node ceiling'")
        a("// budget.maxEstimatedTokens was compared with the plan when the graph")
        a("// compiled and never reached this script, so what a run could spend was")
        a("// MAX_NODES times whatever each call cost. Every call is priced here at")
        a("// the figure the estimate used for that node and that kind of call, and")
        a("// one that would pass the cap is declined like one past the node ceiling.")
        a("// A run that follows its plan is charged exactly its estimate.")
        cap_tokens = budget_cfg.get("maxEstimatedTokens")
        prices, upfront = call_prices(est)
        diff_prices, diff_ids = diff_tier_prices(ir, est)
        a("const MAX_TOKENS = " + (str(int(cap_tokens)) if isinstance(cap_tokens, int) and not isinstance(cap_tokens, bool) else "null"))
        a("const PRICES = " + json.dumps({nid: row for nid, row in prices.items() if nid not in diff_ids}, sort_keys=True))
        a("// The repair diff review is labelled by the slice it reviews, so it has its")
        a("// own table, keyed the way its labels are.")
        a("const DIFF_PRICES = " + json.dumps(diff_prices, sort_keys=True))
        a("const DEAREST = " + json.dumps(dearest_call(est)))
        a("let SPENT_ESTIMATE = " + json.dumps(upfront))
        a("let DECLINED_BY_TOKENS = 0")
        a("// A call the plan did not price is charged at the dearest planned call, and")
        a("// named: charging it there in silence is how a mispriced label hid.")
        a("const UNPRICED = []")
        a("function unpriced(label) {")
        a("  if (!UNPRICED.includes(label)) { UNPRICED.push(label); log(`${label} is not priced by the plan — charged at the dearest planned call (~${Math.round(DEAREST)})`) }")
        a("  return DEAREST")
        a("}")
        a("function priceOf(label) {")
        a("  const diff = /^repair-diff:(.*):r\\d+:(attack|refute):/.exec(label)")
        a("  if (diff) { const price = DIFF_PRICES[diff[2]][diff[1]]; return price === undefined ? unpriced(label) : price }")
        a("  let id = null")
        a("  for (const key of Object.keys(PRICES)) if ((label === key || label.startsWith(key + ':')) && (id === null || key.length > id.length)) id = key")
        a("  if (id === null) return unpriced(label)")
        a("  // The kind of call is read from the label's shape for this node, never from")
        a("  // its last word alone: a list item may be keyed 'advice' or 'refute1'.")
        a("  const row = PRICES[id]")
        a("  const kind = row.advise !== undefined && label === id + ':advice' ? 'advise' : row.refute !== undefined && /:\\d+:refute\\d+$/.test(label) ? 'refute' : 'work'")
        a("  return row[kind] !== undefined ? row[kind] : Math.max(...Object.values(row))")
        a("}")
        a("// Every agent in this graph is spawned through here, so the ceilings")
        a("// count what actually ran.")
        a("async function spawn(prompt, opts) {")
        a("  if (SPAWNED >= MAX_NODES) {")
        a("    log(`budget ceiling: ${opts.label} NOT RUN — ${SPAWNED}/${MAX_NODES} agent call(s) already spawned`)")
        a("    INCOMPLETE = true")
        a("    DECLINED++")
        a("    DECLINED_BY = 'node ceiling'")
        a("    DECLINED_LABELS.add(String(opts.label))")
        a("    return null")
        a("  }")
        a("  const price = priceOf(String(opts.label))")
        a("  if (MAX_TOKENS !== null && SPENT_ESTIMATE + price > MAX_TOKENS + 1e-6) {")
        a("    log(`token ceiling: ${opts.label} NOT RUN — ~${Math.round(SPENT_ESTIMATE)} of ${MAX_TOKENS} estimated tokens are spent and this call is priced at ~${Math.round(price)}`)")
        a("    INCOMPLETE = true")
        a("    DECLINED++")
        a("    DECLINED_BY_TOKENS++")
        a("    DECLINED_BY = 'token ceiling'")
        a("    DECLINED_LABELS.add(String(opts.label))")
        a("    return null")
        a("  }")
        a("  SPAWNED++")
        a("  SPENT_ESTIMATE += price")
        a("  return agent(prompt, opts)")
        a("}")
    a("// True when there is room to spawn work. Anything declined is announced")
    a("// and recorded as SKIPPED — a graph never quietly does less than it says.")
    a("function affordable(label) {")
    a("  if (!budget.total) return true")
    a("  const rem = budget.remaining()" + (" - RESERVED" if modern else ""))
    a("  if (rem < NODE_FLOOR) {")
    a("    log(`budget floor: ${label} NOT RUN — ${Math.round(rem / 1000)}k remaining < ${Math.round(NODE_FLOOR / 1000)}k floor`)")
    a("    INCOMPLETE = true")
    a("    return false")
    a("  }")
    a("  return true")
    a("}")
    a("")
    if modern:
        a("const REPLAY_COMPILER = " + js_str(version))
        metadata = {}
        for node in nodes:
            nid = node['id']
            metadata[nid] = dict(id=nid, after=after_ids(node), replay=node.get('replay'),
                                 contract=node.get('contract'),
                                 fresh=node.get('fresh', False), irreversible=bool(node.get('irreversible')),
                                 redTeam=node.get('contract') == 'RedTeamV1', mutates=bool(node.get('mutates')),
                                 gate=bool(node.get('independent') or prove_gate(node)), verifies=node.get('verifies'),
                                 verifiedBy=[g['id'] for g in nodes if g.get('verifies') == nid and (g.get('independent') or prove_gate(g))],
                                 target=branch_target(node, nodes_by_id))
        a("const REPLAY_NODES = " + json.dumps(metadata, ensure_ascii=False))
        a("if (!A._launch || typeof A._launch.nonce !== 'string') throw new Error('replay/rejudge requires the immutable launch stamp')")
        a("if (typeof A._replayLaunchNonce !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(A._replayLaunchNonce)) throw new Error('graph-run must provide a fresh _replayLaunchNonce')")
        with open(os.path.join(os.path.dirname(__file__), 'graph-replay.js'), encoding='utf-8') as helpers:
            a(helpers.read())
        a("const originalSpawn = spawn")
        a("spawn = (prompt, options) => replaySpawn(prompt, options, originalSpawn)")
        a("")
    if worktree_nodes:
        if max_nodes is None:
            a("async function spawn(prompt, options) { return agent(prompt, options) }")
        a("function baseSchema(schema) { return { ...schema, required: [...new Set([...(schema.required || []), 'baseSeen'])], properties: { ...schema.properties, baseSeen: {type:'string', pattern:'^[0-9a-f]{40}$'} } } }")
        a("function checkedBase(result, options) {")
        a("  if (result === null || result === undefined || !(options.schema.required || []).includes('baseSeen')) return result")
        a("  const accepted = typeof result.baseSeen === 'string' && /^[0-9a-f]{40}$/.test(result.baseSeen) && result.baseSeen === BASE.sha")
        a("  BASE_OBSERVATIONS.push({ label: options.label, expected: BASE.sha, baseSeen: typeof result.baseSeen === 'string' ? result.baseSeen : null, accepted })")
        a("  if (accepted) return result")
        a("  WRONG_BASE = true; INCOMPLETE = true")
        a("  note(String(options.label), 'WRONG-BASE', 'missing, malformed or mismatched baseSeen; result and findings refused', BASE_OBSERVATIONS[BASE_OBSERVATIONS.length - 1])")
        a("  log(`WRONG-BASE at ${options.label}: expected ${BASE.sha}; observed ${String(result.baseSeen)}`)")
        if modern:
            a("  halt('WRONG-BASE')")
        a("  return null")
        a("}")
        a("const uncheckedBaseSpawn = spawn")
        a("spawn = async (prompt, options) => checkedBase(await uncheckedBaseSpawn(prompt, options), options)")
        a("")
    if needs_panel:
        a("// --- verification: refuters attack the claim; majority kills it ---")
        a(f"const VERIFY_FLOOR = {int(floor)}")
        a("async function refute(claimText, label, phase, n, priors, codeReview = false, restated = 0) {")
        a("  if (budget.total && budget.remaining() < VERIFY_FLOOR) {")
        a("    log(`budget floor reached — ${label} left UNVERIFIED (no silent caps)`)")
        a("    return { kills: 0, cast: 0, unverified: true }")
        a("  }")
        a("  const votes = await parallel(Array.from({ length: n }, (_, i) => () =>")
        a("    spawn(")
        if specification:
            a("      specificationPreamble() +")
        if any(node.get("contract") == "RedTeamV1" for node in nodes):
            a("      (codeReview ? gateEvidencePreamble(label) : '') +")
        a("      `Attempt to REFUTE this claim. ${claimText}\\n\\n` + (priors || '') +")
        a("        `Re-read the underlying code or evidence YOURSELF; do not trust the claim's own summary. ` +")
        a("        `Hunt for the reason it is wrong: a guard upstream, a type that forbids the state, a test that pins it. ` +")
        rated = (" + ` If the claim stands, also return severity: your own rating of it, LOW, MEDIUM, HIGH or CRITICAL. "
                 "A final gate may ship a confirmed claim as a follow-up only at the worst rating any wording or refuter gave it.`"
                 if any(node.get("blockAbove") for node in nodes) else "")
        a("        (codeReview ? `Your independent lens is ${['reproduce the minimal case and valid control', 'establish attacker reachability and impact', 'check scope and severity'][i % 3]}. Return refuted=true only with contradictory executable evidence; default refuted=false when uncertain, the fixture breaks or tools are missing.` + (restated ? ` This claim carries ${restated} restatement(s): other reviewers' wordings that the graph keys as the same defect. Return refuted=true only when your evidence contradicts every one of them; if any wording describes a defect that stands, the claim stands.` : '')" + rated + " : `Default to refuted=true when uncertain.`),")
        a("      { label: `${label}:refute${i + 1}`, phase, schema: C.VerdictV1, effort: 'low' }")
        a("    )")
        a("  ))")
        a("  const cast = codeReview ? votes.filter(v => v && typeof v.refuted === 'boolean' && typeof v.reason === 'string' && v.reason.trim()) : votes.filter(Boolean)")
        a("  // Any missing vote — a dead refuter or one declined by the node")
        a("  // ceiling — means this claim was not fully checked, and says so.")
        a("  if (cast.length < n) log(`${label}: only ${cast.length}/${n} votes cast — UNVERIFIED`)")
        a("  return {")
        a("    kills: cast.filter(v => v.refuted).length,")
        a("    cast: cast.length,")
        a("    unverified: cast.length < n,")
        a("    // The arguments that produced the verdict, not just the tally.")
        a("    // Discarding them threw away the most reusable thing a panel")
        a("    // makes: a survivor with its strongest objection recorded is")
        a("    // worth more later than a survivor with a vote count.")
        a("    objections: cast.map(v => v.reason).filter(Boolean).slice(0, 5),")
        a("    ...(codeReview ? { votes: cast.map(v => ({ refuted: v.refuted, reason: v.reason, ...(typeof v.severity === 'string' ? { severity: v.severity } : {}) })) } : {}),")
        a("  }")
        a("}")
        a("")
        a("// Applies a node's declared tier to every item it produced. Used by")
        a("// fan-out and single nodes alike, so a declared tier always runs.")
        a("async function verifyItems(result, field, label, phase, n, need, sink, codeReview = false, sourceIds = [], keyBy = null) {")
        a("  if (!result) return []")
        a("  let produced = result[field] || [], dropped = []")
        if any(n.get("contract") == "RedTeamV1" for n in nodes):
            a("  if (codeReview && sourceIds.length) {")
            a("    // The panel judges what the source lenses claimed, one class per key. This node read the")
            a("    // lenses' output and reviewed nothing itself, so what it returns adds no claim: a reworded")
            a("    // copy used to become a second claim at n refuters out of the node ceiling. Whatever it")
            a("    // returned that no lens wrote is kept in the receipt, unjudged, for a reader to see. That")
            a("    // is decided by the wording: a finding that names a lens claim's place and kind and says")
            a("    // something else about it was read by no refuter either.")
            a("    const classes = new Map(), wordings = new Set()")
            a("    for (const claim of redTeamClaims(sourceIds)) {")
            a("      const k = redTeamClaimKey(claim, keyBy)")
            a("      if (!classes.has(k)) classes.set(k, [])")
            a("      classes.get(k).push(claim)")
            a("      wordings.add(redTeamClaimKey(claim))")
            a("    }")
            a("    dropped = (Array.isArray(result[field]) ? result[field] : []).filter(f => !wordings.has(redTeamClaimKey(f)))")
            a("    if (dropped.length) log(`${label}: ${dropped.length} finding(s) of its own not judged — the panel judges the source lenses' claims, and a collector adds none`)")
            a("    // A class takes the worst severity any reviewer gave it and keeps every other wording, so")
            a("    // the refuters see them all and the record shows what was merged.")
            a("    produced = [...classes.values()].map(group => {")
            a("      const worst = group.reduce((x, y) => (SEVERITY_RANK[y.severity] || 0) > (SEVERITY_RANK[x.severity] || 0) ? y : x)")
            a("      const texts = new Set([redTeamClaimKey(worst)])")
            a("      const restatements = group.filter(c => { const t = redTeamClaimKey(c); if (texts.has(t)) return false; texts.add(t); return true })")
            a("      return restatements.length ? { ...worst, restatements } : worst")
            a("    })")
            a("  }")
        a("  const judged = await parallel(produced.map((it, i) => () =>")
        a("    refute(JSON.stringify(it), `${label}:${i}`, phase, n, undefined, codeReview, Array.isArray(it && it.restatements) ? it.restatements.length : 0).then(v => ({ ...it, ...v }))")
        a("  ))")
        a("  const all = judged.filter(Boolean)")
        if any(n.get("contract") == "RedTeamV1" for n in nodes):
            a("  if (codeReview) RED_TEAM_CHECKS[label] = { ids: sourceIds, requested: n, rows: all, unresolved: redTeamUnresolved(result), ...(sourceIds.length ? { dropped } : {}), ...(sourceIds.length && keyBy ? { keyBy } : {}) }")

        a("  // The sink sees every verdict, including the kills the filter")
        a("  // below drops: what a panel rejected, and why, is the half a")
        a("  // later sweep would otherwise pay to rediscover.")
        a("  if (sink) all.forEach(sink)")
        a("  return all.filter(v => (codeReview && v.unverified) || v.kills < (codeReview ? n : need))")
        a("}")
        a("")

    isolated = measure_nodes or worktree_nodes
    if isolated:
        a("// --- campaign base: what tree the isolated nodes think they are on ---")
        a("// A worktree's base is the runtime's choice, not this script's, and it")
        a("// has been observed cut from the default branch: files the campaign")
        a("// committed are simply ABSENT there, and nothing inside the worktree")
        a("// says so. Every isolated node is told the campaign's base and told to")
        a("// assert it before trusting what it sees.")
        a("const BASE = A._base")
        a("")
    if worktree_nodes:
        a("// Injected ahead of every worktree-isolated node's own prompt. The")
        a("// wrong-base failure is silent from inside — git status is clean and a")
        a("// missing file looks like a missing file — so the assertion has to be")
        a("// the node's first act, with the expected base supplied, not recalled.")
        a("function basePreamble() {")
        a("  return `WORKTREE BASE CHECK — before anything else.\\n` +")
        a("    `You are in an isolated worktree, and the runtime chose its base; it has been observed cut from the default branch rather than the campaign's.\\n` +")
        a("    `The campaign's base is commit ${BASE.sha}` + (BASE.branch ? ` on branch ${BASE.branch}` : '') + `.\\n` +")
        a("    `1. Run: git rev-parse HEAD\\n` +")
        a("    `2. Run: git rev-parse --show-toplevel\\n` +")
        a("    `Compare the printed root with the shared launch checkout ${JSON.stringify(BASE.root)}. If they name the same checkout (normalize separators, trailing slash and Windows drive-path case), stop: never move the shared checkout, even when its HEAD equals the base.\\n` +")
        a("    `3. Run: git status --porcelain\\n` +")
        a("    `If it prints anything, stop without moving HEAD; never discard or carry dirt into the base.\\n` +")
        a("    `4. Run: git symbolic-ref --short HEAD\\n` +")
        a("    `If this fails, stop: keep the runtime's own branch attached. If the HEAD from step 1 already equals ${BASE.sha}, continue without moving it. Otherwise run: git merge --ff-only ${BASE.sha}\\n` +")
        a("    `If the merge fails (including diverged history or a missing object), stop without changing HEAD. Never reset, detach, fetch or redirect the command to another checkout.\\n` +")
        a("    `5. Run: git rev-parse HEAD\\n` +")
        a("    `It must equal ${BASE.sha} exactly. An ahead tree can report Already up to date with exit 0; a different hash still stops the node.\\n` +")
        a("    `Set baseSeen to the full hash read in step 5 BEFORE doing the requested work; keep that base observation even if your later work creates commits. On refusal, return the actual hash observed. Do not report findings from any other base. Run each command plainly in your own directory; read and compare its printed output.\\n\\n`")
        a("}")
        a("")
    if measure_nodes:
        a("// Injected ahead of every measuring node's own prompt. A measurement")
        a("// taken in the shared tree is a function of what every sibling is")
        a("// doing, and the failure is silent: every node exits 0 with a")
        a("// confident number. The snapshot also fixes the base by construction —")
        a("// it is cut from the campaign's own HEAD, not a runtime default.")
        a("function measurePreamble() {")
        a("  return `MEASUREMENT ISOLATION — do this first, exactly.\\n` +")
        a("    `This node runs beside siblings sharing one working tree; measure a frozen snapshot, never the shared tree.\\n` +")
        a("    `1. Run: SNAP=\"$(mktemp -d)\" && git archive HEAD | tar -x -C \"$SNAP\"\\n` +")
        a("    `2. Do ALL work inside $SNAP. Never write to the repository checkout.\\n` +")
        a("    `3. Run: git rev-parse HEAD — expect ${BASE.sha}; anything else means the tree moved under the campaign: report the mismatch instead of a number.\\n` +")
        a("    `If the snapshot cannot be created, say so and stop rather than measuring the shared tree. Name the commit you measured in your result.\\n\\n`")
        a("}")
        a("")
    if tree_guard:
        a("// --- tree integrity: the shared tree must not move under the campaign ---")
        a("// A node that dirties the shared tree invalidates every verdict minted")
        a("// before it: the gate that already passed was judging a tree that no")
        a("// longer exists. Non-mutating nodes run in the shared cwd, mutators run")
        a("// in worktrees and measurers in snapshots, so the shared tree's state")
        a("// must be IDENTICAL at every checkpoint — any drift is an undeclared")
        a("// mutation, and the campaign halts on it rather than advancing.")
        a("// treeGuard: false in the IR turns this off, on the record.")
        a("//")
        a("// The plugin's own writes are not the campaign's and are left out of")
        a("// the comparison: the Stop hook appends its Evidence row to the state")
        a("// file whenever the orchestrator ends a turn, and state, attestations,")
        a("// run records, recompiled scripts and worktrees live in the plugin's")
        a("// own directories under .claude/. Counted, one turn end during a live")
        a("// run discarded every verdict it had minted. Only those directories:")
        a("// tracked project config under .claude/ (settings, agents) still counts.")
        a("// Paths carry the project's prefix inside the repository, because")
        a("// `git status --porcelain` names paths from the repository root.")
        pre = project_prefix or ""
        state_files = [pre + f for f in ("WORK.md", "LOOP.md")]
        if graph_file and pre + graph_file not in state_files:
            state_files.append(pre + graph_file)
        a("const TREE_IGNORE = " + json.dumps({
            "files": state_files,
            "prefixes": [pre + d for d in (".claude/fluxpoint/", ".claude/workflows/",
                                            ".claude/worktrees/")],
            # A wholly untracked .claude/ collapses to one porcelain line.
            "exact": ["?? " + pre + ".claude/"]}))
        a("// git quotes a path with special or non-ASCII bytes and octal-escapes")
        a("// the bytes (core.quotePath); undo that before comparing names.")
        a("function gitUnquote(p) {")
        a("  if (!(p.length >= 2 && p[0] === '\"' && p[p.length - 1] === '\"')) return p")
        a("  const s = p.slice(1, -1)")
        a("  const esc = { n: 10, t: 9, r: 13, a: 7, b: 8, f: 12, v: 11, '\"': 34, '\\\\': 92 }")
        a("  let out = ''")
        a("  for (let i = 0; i < s.length; i++) {")
        a("    // Whole code points: a lone surrogate half makes encodeURIComponent throw.")
        a("    const c = String.fromCodePoint(s.codePointAt(i))")
        a("    if (c !== '\\\\' || i + 1 >= s.length) { try { out += encodeURIComponent(c) } catch (e) { return p } i += c.length - 1; continue }")
        a("    const oct = /^[0-7]{3}/.exec(s.slice(i + 1, i + 4))")
        a("    const byte = oct ? parseInt(oct[0], 8) : (esc[s[i + 1]] !== undefined ? esc[s[i + 1]] : s.charCodeAt(i + 1))")
        a("    out += '%' + (byte < 16 ? '0' : '') + byte.toString(16)")
        a("    i += oct ? 3 : 1")
        a("  }")
        a("  try { return decodeURIComponent(out) } catch (e) { return p }")
        a("}")
        a("function treeIgnored(line) {")
        a("  if (TREE_IGNORE.exact.includes(line)) return true")
        a("  const rest = line.replace(/^\\S{1,2}\\s+/, '')")
        a("  const paths = rest.split(' -> ').map(p => gitUnquote(p.trim()))")
        a("  return paths.every(p => TREE_IGNORE.files.includes(p) ||")
        a("    TREE_IGNORE.prefixes.some(x => p === x.replace(/\\/$/, '') || p.startsWith(x)))")
        a("}")
        a("const treeNorm = s => String(s || '').split('\\n').map(x => x.trim()).filter(Boolean)")
        a("  .filter(x => !treeIgnored(x)).sort().join('\\n')")
        a("function treeRoot(s) {")
        a("  let root = String(s || '').trim().replace(/\\\\/g, '/')")
        a("  const unc = root.startsWith('//')")
        a("  root = root.replace(/\\/+/g, '/')")
        a("  if (unc) root = '/' + root")
        a("  if (root.length > 1) root = root.replace(/\\/+$/, '')")
        a("  return /^[A-Za-z]:/.test(root) ? root.toLowerCase() : root")
        a("}")
        a("const TREE = { baseline: null, launch: null, checks: [], unknown: false }")
        a("async function treeCheck(point, phase" + (", target = null, forceLive = false" if modern else "") + ") {")
        a("  // agent(), not spawn(): a guard rail must not spend the node budget")
        a("  // and must still run after the ceiling is reached.")
        if modern:
            a("  const gateId = point.startsWith('before ') ? point.slice(7) : null")
            a("  target = target || (gateId && REPLAY_NODES[gateId] && REPLAY_NODES[gateId].target) || null")
            a("  const unique = FORKED || forceLive || !!target || !!(gateId && (A.rejudge || {})[gateId]) || !!(gateId && REPLAY_NODES[gateId] && REPLAY_NODES[gateId].fresh)")
            a("  const extra = (unique ? '\\nLIVE TREE READING NONCE: ' + A._replayLaunchNonce + ' point ' + point : '') + (gateId ? rejudgeText(gateId, false) : '')")
            a("  const branchPrompt = target ? '\\nAlso run exactly: git -C ' + JSON.stringify(target.repository) + ' ls-remote origin ' + JSON.stringify('refs/heads/' + target.branch) + '. Return the sole full hexadecimal commit in tip, and the exact declared repository and branch as repository and branch. No matches or multiple matches means tip must be empty. Never use a worker-reported sha.' : ''")
            a("  const treeSchema = target ? { ...C.TreeCheckV1, required: [...new Set([...(C.TreeCheckV1.required || []), 'root','repository','branch','tip'])], properties: { ...C.TreeCheckV1.properties, root: { type: 'string' }, repository: { type: 'string' }, branch: { type: 'string' }, tip: { type: 'string' } } } : C.TreeCheckV1")
        sentinel_base = ("longPreamble() + 'Run exactly three commands in the repository at "
                         "the current working directory and return their output verbatim in the "
                         "schema, nothing else: `git rev-parse --show-toplevel` as root, `git rev-parse HEAD` as head, and `git status "
                         "--porcelain` as porcelain (empty string when clean). Do not fix, clean, or explain anything.'")
        if modern:
            a("  const treeOptions = { label: `tree-check:${point}`, phase, schema: treeSchema, effort: 'low' }")
            a("  let request = " + sentinel_base + " + extra + branchPrompt")
            a("  const canPrefix = !forceLive && !(gateId && ((A.rejudge || {})[gateId] || REPLAY_NODES[gateId].fresh))")
            a("  const stable = canPrefix ? prefixTreePrompt(request, treeOptions) : request")
            a("  const usedPrefixNonce = stable !== request")
            a("  const r = await agent(stable, treeOptions)")
        else:
            a("  const r = await agent(" + sentinel_base + ", { label: `tree-check:${point}`, phase, schema: C['TreeCheckV1'], effort: 'low' })")
        a("  if (!r) {")
        a("    note('tree-check', 'DEAD', `${point}: sentinel died — tree state unknown`)")
        a("    INCOMPLETE = true; TREE.unknown = true")
        a("    return false")
        a("  }")
        a("  const rec = { point, root: typeof r.root === 'string' ? treeRoot(r.root) : null, head: String(r.head || '').trim(), porcelain: treeNorm(r.porcelain) }")
        if modern:
            a("  if (target) {")
            a("    if (r.repository !== target.repository || r.branch !== target.branch || typeof r.tip !== 'string' || !/^(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})$/.test(r.tip.trim())) { TREE.unknown = true; note('tree-check', 'TREE-UNKNOWN', point + ': branch reading missing or mismatched'); return false }")
            a("    Object.assign(rec, { repository: target.repository, branch: target.branch, tip: r.tip.trim().toLowerCase() })")
            a("  } else Object.assign(rec, { repository: rec.root, branch: null, tip: rec.head })")
            a("  const readingId = gateId || (point.startsWith('replay ') ? point.slice(7) : null)")
            a("  if (readingId) { const call = CALL_STATE['tree-check:' + point]; LIVE_READINGS[readingId] = readingValue(rec); LIVE_READING_CALLS[readingId] = CALL_RECORDS.indexOf(call); LIVE_READING_FRESH[readingId] = !usedPrefixNonce && call && call.mode === 'live' }")
        a("  TREE.checks.push(rec)")
        a("  if (!TREE.baseline) { TREE.baseline = rec; return true }")
        a("  if (rec.head === TREE.baseline.head && rec.porcelain === TREE.baseline.porcelain) return true")
        a("  note('tree-check', 'TREE-MOVED', `${point}: HEAD ${TREE.baseline.head} -> ${rec.head}${rec.porcelain ? `; dirt: ${rec.porcelain}` : ''}`)")
        a("  log(`TREE-MOVED at ${point}: the shared tree changed under the campaign — verdicts minted before this describe a tree that no longer exists. ${rec.porcelain || '(clean tree, but HEAD moved)'}`)")
        a("  return false")
        a("}")
        a("")
    first_phase = nodes[0].get("phase", "Run") if nodes else "Run"
    last_phase = nodes[-1].get("phase", "Run") if nodes else "Run"
    if tree_guard:
        a(f"if (!await treeCheck('campaign-start', {js_str(first_phase)})) return summary('TREE-UNKNOWN')")
        a("// The sentinel above is an agent() call, so a resume replays its FIRST")
        a("// reading instead of taking one. The launcher's reading (args._base,")
        a("// taken fresh at every launch) is compared against it here: a resume on")
        a("// a tree that moved since the run it replays would otherwise hand back")
        a("// cached verdicts about a tree that no longer exists.")
        a("if (A._base && A._base.sha) {")
        a("  TREE.launch = { head: String(A._base.sha).trim(),")
        a("    root: typeof A._base.root === 'string' ? treeRoot(A._base.root) : null,")
        a("    porcelain: typeof A._base.porcelain === 'string' ? treeNorm(A._base.porcelain) : null }")
        a("  const b = TREE.baseline")
        a("  if (b && TREE.launch.root && b.root && TREE.launch.root !== b.root) {")
        a("    note('tree-check', 'WRONG-ROOT', `launch: nodes root ${b.root} HEAD ${b.head}; launch root ${TREE.launch.root} HEAD ${TREE.launch.head}`)")
        a("    log(`WRONG-ROOT: nodes run in ${b.root} (HEAD ${b.head}), the session's working directory; the launch reading came from ${TREE.launch.root} (HEAD ${TREE.launch.head}). This identifies different checkouts, not evidence that either tree moved. Move the session there (/cd) and launch fresh. Do not copy the compiled script into another checkout.`)")
        a("    return summary('WRONG-ROOT')")
        a("  }")
        a("  if (b && (TREE.launch.head !== b.head ||")
        a("      (TREE.launch.porcelain !== null && TREE.launch.porcelain !== b.porcelain))) {")
        a("    note('tree-check', 'TREE-MOVED', `launch: HEAD ${b.head} -> ${TREE.launch.head}` +")
        a("      (TREE.launch.porcelain !== null && TREE.launch.porcelain !== b.porcelain")
        a("        ? `; dirt: ${TREE.launch.porcelain || '(none)'} vs ${b.porcelain || '(none)'}` : ''))")
        a("    log(`TREE-MOVED at launch: this launch's tree is not the one the run's first reading described — a resume would replay verdicts about a tree that no longer exists. Launch fresh (no resumeFromRunId), or restore the tree the run started on.`)")
        a("    return summary(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
        a("  }")
        a("} else {")
        a("  log('tree guard: no launch reading in args._base — a resume cannot tell whether the tree moved since the run it replays; /fluxpoint:graph-run passes one')")
        a("}")
        a("")
    if modern:
        a(emit_scheduled(ir, bool(specification)))
        a("if (HALT) return summary(HALT.outcome)")
        a("const unreachedRejudges = Object.keys(A.rejudge || {}).filter(id => !REJUDGE_REACHED.has(id))")
        a("if (unreachedRejudges.length) { note('rejudge', 'REFUSED', 'unreached gates: ' + unreachedRejudges.join(', ')); return summary('REJUDGE-NOT-REACHED') }")
    else:
        consumed = repair_owned(ir)
        for n in nodes:
            if n.get("id") in consumed:
                continue
            if n in repair_loops(ir):
                a(emit_repair(n, ir, bool(specification)))
                continue
            if tree_guard and (prove_gate(n) or n.get("independent")):
                a("// The gate is about to mint a verdict about the tree; assert it is")
                a("// still the tree every earlier verdict described.")
                a(f"if (!await treeCheck({js_str('before ' + n['id'])}, "
                  f"{js_str(n.get('phase', 'Run'))})) return summary(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
            a(emit_node(n, ir, specification=bool(specification)))
            if worktree_nodes:
                a("if (WRONG_BASE) return summary('WRONG-BASE')")
            a("")
    if tree_guard:
        a(f"if (!await treeCheck('campaign-end', {js_str(last_phase)})) return summary(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
    a("return summary('COMPLETE')")
    return "\n".join(L) + "\n"


def execution_stages(ir):
    """Declaration-ordered lane bodies separated by global join barriers."""
    consumed = repair_owned(ir)
    nodes = [n for n in ir['nodes'] if n.get('id') not in consumed]
    by_id = {n['id']: n for n in ir['nodes']}
    stages, batch = [], {}
    batch_ids = set()
    def flush():
        if batch:
            stages.append(('lanes', list(batch.values())))
            batch.clear()
            batch_ids.clear()
    for n in nodes:
        lane = n.get('lane')
        foreign = any(d in batch_ids and by_id[d].get('lane') != lane for d in after_ids(n))
        if not lane or foreign or n.get('irreversible'):
            flush()
            stages.append(('join', n))
        else:
            batch.setdefault(lane, []).append(n)
            batch_ids.add(n['id'])
    flush()
    return stages


def emit_scheduled(ir, specification=False):
    lines = []
    tree_guard = ir.get('treeGuard', True)
    def body(n, join=False):
        # Bind the legacy early-return name lexically. Rewriting generated
        # JavaScript text would also rewrite a user's literal prompt prose.
        out = ['const summary = halt']
        if tree_guard and (join or n.get('independent') or prove_gate(n)):
            point = 'before ' + n['id']
            out.append(f"if (!await treeCheck({js_str(point)}, {js_str(n.get('phase', 'Run'))}, null, {'true' if join else 'false'})) return halt(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
        code = emit_repair(n, ir, specification, replay_runtime=True) if n in repair_loops(ir) else emit_node(n, ir, specification=specification, replay_runtime=True)
        out.append(code)
        return '\n'.join(out)
    fork_seen = False
    fork_number = 0
    for kind, stage in execution_stages(ir):
        if kind == 'join':
            n = stage
            joined = fork_seen or isinstance(n.get('after'), list)
            lines.append(f"await runGraphNode({js_str(n['id'])}, async () => {{\n{body(n, join=joined)}\n}})")
        else:
            fork_seen = True
            fork_number += 1
            lines.append('if (!HALT) {\nFORKED = true')
            if tree_guard:
                phase = stage[0][0].get('phase', 'Run')
                lines.append(f"if (!await treeCheck('fork {fork_number}', {js_str(phase)}, null, true)) halt(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
            lines.append('if (!HALT) await parallel([')
            for lane in stage:
                lines.append('async () => {')
                for n in lane:
                    lines.append(f"await runGraphNode({js_str(n['id'])}, async () => {{\n{body(n)}\n}})")
                lines.append('},')
            lines.append('])\n}')
    return '\n'.join(lines)


def emit_parked(n, specification=False, safe_args=False):
    """A node no agent can run: released from a file, or reported blocked.

    Emits no spawn at all. The campaign continues past it rather than
    halting, because the branches that do not depend on this node are still
    workable — and it is marked INCOMPLETE, so a run carrying a blocked node
    can never be read as a finished one.
    """
    nid = n["id"]
    var = "n_" + nid.replace("-", "_")
    rel = n.get("release") or {}
    actor = n.get("actor")
    instructions = str(rel.get("instructions", ""))
    # Both interpolated strings are scanned, so a {{prev.<field>}} the
    # validator blessed in the release instructions binds here too rather
    # than emitting against a variable that does not exist.
    mapping = subst_mapping(n, texts=[str(n["prompt"]), instructions])
    L = []
    a = L.append
    a(f"const rel_{var} = RELEASES[{js_str(nid)}] || null")
    a(f"let {var} = null")
    a(f"if (rel_{var}) {{")
    a(f"  {var} = rel_{var}.proof")
    a(f"  note({js_str(nid)}, 'RELEASED', `released by ${{rel_{var}.by || 'operator'}}`)")
    # A park is measured in hours or days; no prompt-cache TTL survives it.
    # Said here so the resume is understood as a cold start rather than hoped
    # to be warm — the estimate priced it cold for the same reason.
    a(f"  log(`{nid}: released — the {actor} step is done; resuming past a park is "
      f"a cold start for the prompt cache, and was priced as one`)")
    a("} else {")
    # Handing someone a block with no recommendation is a punt. The advisor
    # runs before the block is reported, is contracted to DecisionV1 so a
    # bare "ask the operator" cannot satisfy it, and is asked first whether
    # the block is real — most steps that feel human-only are not.
    a(f"  const advice_{var} = affordable({js_str('advice for ' + nid)})")
    a(f"    ? await spawn(")
    a("        longPreamble() +")
    if specification:
        a("        specificationPreamble() +")
    a(f"        `A campaign step cannot be run by an agent and is about to be "
      f"handed to a person. Do not simply agree.\\n\\n` +")
    a(f"        `The step: ` + {js_template(str(n['prompt']), mapping, safe_args)} + `\\n` +")
    a(f"        `What the human is being asked to do: ` + {js_template(instructions, mapping, safe_args)} + `\\n` +")
    a(f"        `The stated reason no agent can do it: ` + "
      f"{js_str(str(rel.get('whyNotAgent', 'unstated')))} + `\\n\\n` +")
    a("        `FIRST, challenge that reason. Could this actually be done "
      "without a person — a CLI, an API, a headless browser, a read-only "
      "query, a generated file the human only has to sign? If yes, your "
      "recommendation is that concrete agent-executable path, and say what "
      "tooling it needs. Only genuine blockers survive: key material an "
      "agent must not hold, legal authority, physical possession, or "
      "another party's own action.` +")
    a("        `\\n\\nTHEN recommend the single best course of action for the "
      "human, with the alternatives you rejected and the strongest objection "
      "to each — including to the one you are recommending. Ground it in "
      "this repo: read what you need to. A recommendation with no reasoning "
      "is worth less than no recommendation, because it will be followed.`,")
    a(f"        {{ label: {js_str(nid + ':advice')}, phase: {js_str(n.get('phase', 'Run'))}, "
      f"schema: C.DecisionV1, effort: 'medium' }}")
    a("      )")
    a("    : null")
    a(f"  if (advice_{var}) {{")
    a(f"    RECOMMENDATIONS[{js_str(nid)}] = advice_{var}")
    a(f"    log(`{nid}: recommended — ${{advice_{var}.chosen}}`)")
    a("  } else {")
    a(f"    log(`{nid}: BLOCKED with no recommendation — the advisory call was "
      f"declined by the budget floor. This is a worse hand-off, not a cheaper one.`)")
    a("  }")
    a(f"  note({js_str(nid)}, 'BLOCKED', {js_template(instructions, mapping)}"
      f" + (advice_{var} ? ` | RECOMMENDED: ${{advice_{var}.chosen}} — "
      f"${{advice_{var}.rationale}}` : ''))")
    a(f"  log(`BLOCKED at {nid} ({actor}): ` + {js_template(instructions, mapping)})")
    a(f"  BLOCKED.add({js_str(nid)})")
    a("  INCOMPLETE = true")
    w = n.get("wake")
    if w:
        fields = [f"node: {js_str(nid)}", f"check: {js_str(w['check'])}",
                  f"everyMinutes: {int(w['everyMinutes'])}"]
        if w.get("deadline"):
            fields.append(f"deadline: {js_str(str(w['deadline']))}")
        a(f"  WAITS.push({{ {', '.join(fields)} }})")
    a("}")
    return "\n".join(L)


def emit_reduce(n, ir):
    """Deterministic reduction between agents: dedupe, rank, cut — in code.

    No spawn, no tokens, no model. The ops run in a fixed order (dedupe,
    then sort, then topK) so the same IR always cuts the same items, and a
    topK cut names how many it dropped — a reducer that silently truncates
    reads as coverage it did not deliver. Field access is bracket-notation
    through js_str: a field name can never become code.
    """
    nid = n["id"]
    var = "n_" + nid.replace("-", "_")
    red = n["reduce"]
    src_id = red["from"]
    nodes_by_id = {x.get("id"): x for x in ir["nodes"]}
    shape = result_shape(nodes_by_id[src_id])
    over = red.get("over")
    L = []
    a = L.append
    a(f"const src_{var} = RESULTS[{js_str(src_id)}]")
    if shape == "object":
        a(f"let {var} = ((src_{var} && src_{var}[{js_str(over)}]) || []).slice()")
    elif shape == "objects":
        a(f"let {var} = (src_{var} || []).filter(Boolean)"
          f".flatMap(r => r[{js_str(over)}] || [])")
    else:
        a(f"let {var} = (src_{var} || []).slice()")
    a(f"const before_{var} = {var}.length")
    if red.get("dedupeBy"):
        keyexpr = " + '|' + ".join(
            f"String(it[{js_str(k)}])" for k in red["dedupeBy"])
        # A field the contract declares can still be absent from an item.
        # Keyed as String(undefined), every such item would collapse into
        # one and the note would file the loss as deduplication, so an item
        # missing any key field is kept as its own.
        present = " && ".join(
            f"it[{js_str(k)}] !== undefined && it[{js_str(k)}] !== null" for k in red["dedupeBy"])
        a("{")
        a("  const seen = new Set()")
        a(f"  {var} = {var}.filter(it => {{ if (!(it && {present})) return true; const k = {keyexpr}; "
          f"if (seen.has(k)) return false; seen.add(k); return true }})")
        a("}")
    if red.get("sortBy"):
        sb = js_str(red["sortBy"])
        sign = "-1" if red.get("order") == "desc" else "1"
        a(f"{var}.sort((x, y) => {{ const xv = x[{sb}], yv = y[{sb}]; "
          f"return (xv < yv ? -1 : xv > yv ? 1 : 0) * {sign} }})")
    if red.get("topK") is not None:
        k = int(red["topK"])
        a(f"const cut_{var} = Math.max(0, {var}.length - {k})")
        a(f"if (cut_{var}) log(`{nid}: topK dropped ${{cut_{var}}} item(s) "
          f"beyond the top {k} — no silent caps`)")
        a(f"{var} = {var}.slice(0, {k})")
    a(f"note({js_str(nid)}, 'OK', `reduced ${{before_{var}}} -> "
      f"${{{var}.length}} item(s)`, {{ before: before_{var}, after: {var}.length }})")
    a(f"log(`{nid}: reduced ${{before_{var}}} -> ${{{var}.length}} item(s) in "
      f"code — deterministic, zero spawns`)")
    return "\n".join(L)


def emit_node(n, ir, specification=False, replay_runtime=False):
    nid = n["id"]
    var = "n_" + nid.replace("-", "_")
    phase = n.get("phase", "Run")
    tier = str(n.get("verify", "schema-only"))
    m = TIER.match(tier)
    panel = int(m.group(2) or m.group(3) or 0) if m else 0
    is_panel = m and m.group(3)
    over = n.get("verifyOver")
    mapping = subst_mapping(n, var)
    # Isolated nodes carry their preamble as a runtime concatenation, so the
    # campaign base (known only at launch, via args._base) reaches the prompt
    # without the compiler pretending to know a sha it cannot.
    pre = ""
    if n.get("isolation") == "measure":
        pre = "measurePreamble() + "
    elif n.get("isolation") in (True, "worktree") or n.get("mutates"):
        pre = "basePreamble() + "
    if ir.get("authorizedBy") and (n.get("mutates") or n.get("irreversible")):
        pre = "authorizationPreamble() + " + pre
    if n.get("contract") == "RedTeamV1":
        pre += f"gateEvidencePreamble({js_str(nid)}) + "
    if n.get("contract") == "RedTeamV1" and n.get("haltWhen") and red_team_sources(n, ir):
        pre += f"redTeamPreamble({json.dumps(red_team_sources(n, ir))}) + "
        if n.get("blockAbove"):
            pre += js_str(red_team_followup_preamble(n["blockAbove"])) + " + "
    if n.get('contract') == 'NativeReadingsV1':
        pre = js_str('Fluxpoint-Native-Seat: ' + nid + '\n') + ' + ' + pre
        pre += js_str('FIXED NATIVE READINGS. Use only Bash for the exact prescribed commands, including compiler base checks, once each in chronological order, then one StructuredOutput. No Read, other tools, background calls or extra inspection commands. Run from this isolated worktree. Return commands and one reading {exit,output} per command with complete literal runtime output; never condense it. A hook refusal with no readable exit uses null. For long output use an artifact {path,sha256} relative to this worktree, and have that exact command print only the sha256sum-style marker SHA256 followed by two spaces, path, and newline. The recorder independently reads the runtime journal, tool ids, cwd, output and artifact bytes; returned text is unbound until then.\n\n') + ' + '
    if n.get('cites'):
        pre += f"citesPreamble({json.dumps(n['cites'])}) + "
    if prove_gate(n):
        pre += f"provePreamble({js_str(prove_gate(n))}) + "
    else:
        pre += "longPreamble() + "
    if specification:
        pre += "specificationPreamble() + "
    prompt = (pre + js_template(n["prompt"], mapping, replay_runtime or replay_features(ir))) if not is_reduce(n) else None
    L = []
    a = L.append
    kind = "reduce" if is_reduce(n) else tier
    a(f"// ===== node {nid} ({kind}{', mutates' if n.get('mutates') else ''}"
      f"{', independent' if n.get('independent') else ''}) =====")
    a(f"phase({js_str(phase)})")

    # Blocked is inherited down the `after` chain — and down a reduce's
    # `from`, which is the same edge wearing different clothes. Handing a
    # dependent the literal null of a node nobody ran would report a
    # failure where there is only a wait, and the campaign would argue
    # with itself about why.
    has_parked = any(o.get("actor", "agent") != "agent" for o in ir["nodes"])
    dep = n.get("after") or (n.get("reduce") or {}).get("from")
    guard = has_parked and dep
    if guard:
        check = (f"{json.dumps(dep)}.some(id => BLOCKED.has(id))" if isinstance(dep, list) else f"BLOCKED.has({js_str(dep)})")
        a(f"if ({check}) {{")
        # A join names every parent it waits on. Pasting the list into the
        # string emitted a quote inside a quoted string, which did not parse.
        waits_on = ", ".join(dep) if isinstance(dep, list) else dep
        a(f"  note({js_str(nid)}, 'BLOCKED', {js_str('blocked on ' + waits_on)})")
        a(f"  log({js_str('BLOCKED at ' + nid + ': inherited from ' + waits_on)})")
        a(f"  BLOCKED.add({js_str(nid)})")
        a("  INCOMPLETE = true")
        a(f"  RESULTS[{js_str(nid)}] = null")
        a("} else {")

    if n.get("actor", "agent") != "agent":
        a(emit_parked(n, specification, replay_runtime or replay_features(ir)))
    elif is_reduce(n):
        a(emit_reduce(n, ir))
    elif judge_size(n):
        a(emit_judges(n, ir, prompt, phase))
    elif n.get("repeat"):
        a(emit_repeat(n, ir, prompt, phase, panel, over))
    elif n.get("foreach"):
        lst = list_var(n["foreach"])
        label = f"`{nid}:${{item.key || i}}`"
        # Fan-out defaults to drop+log — partial coverage, said out loud —
        # because that was always its behavior. Declaring halt makes a dead
        # worker end the campaign; before v1.4 the field was accepted on a
        # fan-out and silently did nothing, which read as a policy and
        # enforced none. A spawn the node ceiling declined is NOT a death:
        # it files SKIPPED, and under halt it ends the run BUDGET-EXHAUSTED
        # rather than pinning exhaustion on workers that never ran.
        on_red = n.get("onRed", "drop+log")
        has_ceiling = (ir.get("budget") or {}).get("maxNodes") is not None
        a(f"let {var} = []")
        if n.get('contract') == 'SliceV1':
            a(f"let packetConflict_{var} = null")
        a(f"let dead_{var} = 0")
        if has_ceiling:
            a(f"let skipped_{var} = 0")
        a(f"if (!affordable({js_str('node ' + nid)})) {{")
        a(f"  note({js_str(nid)}, 'SKIPPED', 'budget floor reached before fan-out')")
        a("} else {")
        if panel and over:
            if has_ceiling:
                dead_branch = (
                    f"      if (!prev) {{\n"
                    f"        if (DECLINED_LABELS.has(`{nid}:${{item.key || i}}`)) {{\n"
                    f"          skipped_{var}++; note({js_str(nid)}, 'SKIPPED', "
                    f"`${{item.key || i}} declined by the ${{DECLINED_BY}}`)\n"
                    f"        }} else {{\n"
                    f"          dead_{var}++; note({js_str(nid)}, 'DEAD', `${{item.key || i}} produced nothing`)\n"
                    f"          log(`node {nid} died for ${{item.key || i}} — dropped`)\n"
                    f"        }}\n"
                    f"        return []\n"
                    f"      }}")
            else:
                dead_branch = (
                    f"      if (!prev) {{ dead_{var}++; note({js_str(nid)}, 'DEAD', "
                    f"`${{item.key || i}} produced nothing`); "
                    f"log(`node {nid} died for ${{item.key || i}} — dropped`); return [] }}")
            a(f"  {var} = (await pipeline(")
            a(f"    {lst},")
            a(f"    (item, _o, i) => spawn({prompt}, {opts(n, ir, phase, label)}),")
            a("    async (prev, item, i) => {")
            a(dead_branch)
            if n.get('contract') == 'SliceV1':
                a(f"      if (Object.prototype.hasOwnProperty.call(prev, 'packetConflict')) {{ packetConflict_{var} = prev; return [] }}")
            a(f"      const produced = prev[{js_str(over)}] || []")
            a(f"      note({js_str(nid)}, 'OK', `${{item.key || i}}: ${{produced.length}} item(s)`, "
              f"{{ produced: produced.length }})")
            need = math.ceil(panel / 2)
            a(f"      const judged = await verifyItems(prev, {js_str(over)}, "
              f"`{nid}:${{item.key || i}}`, {js_str(phase)}, {panel}, {need}"
              + (", undefined, true" if n.get("contract") == "RedTeamV1" else "") + ")")
            a("      return judged.map(v => ({ ...v, source: item.key || String(i) }))")
            a("    }")
            a("  )).filter(Boolean).flat()")
            a(f"  log(`{nid}: ${{{var}.length}} item(s) survived {tier}`)")
        else:
            if has_ceiling:
                a(f"  const d0_{var} = DECLINED")
            a(f"  {var} = (await parallel({lst}.map((item, i) => () =>")
            a(f"    spawn({prompt}, {opts(n, ir, phase, label)})")
            a(f"  ))).map((result, i) => result ? ({{ ...result, key: {lst}[i] && typeof {lst}[i] === 'object' && {lst}[i].key !== undefined ? {lst}[i].key : String(i) }}) : null).filter(Boolean)")
            if has_ceiling:
                a(f"  skipped_{var} = DECLINED - d0_{var}")
            a(f"  dead_{var} = {lst}.length - {var}.length"
              + (f" - skipped_{var}" if has_ceiling else ""))
            a(f"  note({js_str(nid)}, {var}.length ? 'OK' : (dead_{var} ? 'DEAD' : 'SKIPPED'), "
              f"`${{{var}.length}}/${{{lst}.length}} returned`, "
              f"{{ returned: {var}.length, of: {lst}.length, died: dead_{var}"
              + (f", declined: skipped_{var}" if has_ceiling else "") + " })")
            if on_red != "halt":
                a(f"  if (dead_{var}) log(`{nid}: "
                  f"${{dead_{var}}} node(s) died — see provenance`)")
        if has_ceiling:
            a(f"  if (skipped_{var}) note({js_str(nid)}, 'SKIPPED', "
              f"`${{skipped_{var}}} spawn(s) declined by the ${{DECLINED_BY}} — "
              f"coverage incomplete, not worker death`)")
        if on_red == "halt":
            a(f"  if (dead_{var}) {{")
            a(f"    log(`node {nid}: ${{dead_{var}}} worker(s) died — halting per onRed=halt`)")
            a(f"    RESULTS[{js_str(nid)}] = {var}")
            a("    return summary('NODE-DEAD')")
            a("  }")
            if has_ceiling:
                a(f"  if (skipped_{var}) {{")
                a(f"    log(`node {nid}: ${{skipped_{var}}} spawn(s) declined by the node "
                  f"ceiling — halting as exhausted, not as dead`)")
                a(f"    RESULTS[{js_str(nid)}] = {var}")
                a("    return summary('BUDGET-EXHAUSTED')")
                a("  }")
        a("}")
        if n.get('contract') == 'SliceV1':
            a(f"if (packetConflict_{var} || {var}.some(r => r && Object.prototype.hasOwnProperty.call(r, 'packetConflict'))) {{ RESULTS[{js_str(nid)}] = packetConflict_{var} || {var}; note({js_str(nid)}, 'PACKET-CONFLICT', 'locked-check conflict requires a recorded operator ruling'); return summary('HALTED') }}")
        if red_team_checked(n):
            a(emit_red_team_check(n, var, many=True))
        if n.get("haltWhen"):
            # One item tripping the condition halts the campaign: a fan-out
            # gate that only fired when every branch failed would not be a gate.
            a(emit_halt_any(n, var))
    else:
        label = f"{js_str(nid)}"
        verified = bool(panel and over)
        raw = f"{var}_raw" if verified else var
        on_red = n.get("onRed", "halt")
        has_ceiling = (ir.get("budget") or {}).get("maxNodes") is not None
        if has_ceiling:
            a(f"const d0_{var} = DECLINED")
        # The floor verdict is taken once: calling affordable() twice logged
        # the decline twice, and a floor-declined node must not fall through
        # into the death branch below — declined and dead are different
        # sentences.
        a(f"let ok_{var} = true")
        if n.get("irreversible"):
            key = f"k_{var}"
            a(f"const prompt_{var} = {prompt}")
            prompt = f"prompt_{var}"
            a(f"const {key} = ledgerKey({js_str(nid)}, {prompt})")
            # A replayed node must not also be filed 'OK'. Reporting a
            # ceremony that did not happen the same way as one that did is
            # the whole failure this is here to prevent.
            a(f"const old_{key} = legacyLedgerKey({js_str(nid)}, {prompt})")
            a(f"const hit_{key} = {key} in LEDGER ? {key} : old_{key} in LEDGER ? old_{key} : null")
            a(f"const conflict_{key} = Object.entries(LEDGER).some(([savedKey, row]) => savedKey !== {key} && savedKey !== old_{key} && (savedKey.startsWith(campaign + '|' + {js_str(nid)} + '|') || row && row.campaign === campaign && row.node === {js_str(nid)}))")
            a(f"if (conflict_{key}) {{ note({js_str(nid)}, 'LEDGER-CONFLICT', 'prior effect for this campaign/node has a different prompt key; use a new campaign/node identity for new intent'); return summary('LEDGER-CONFLICT') }}")
            if replay_runtime:
                a(f"const sources_{key} = A._ledgerCalls || {{}}")
                a(f"const source_{key} = sources_{key}[{key}] || sources_{key}[old_{key}]")
                a(f"if (Object.entries(sources_{key}).some(([savedKey, row]) => row.node === {js_str(nid)} && savedKey !== {key} && savedKey !== old_{key}) || source_{key} && (!hit_{key} || source_{key}.resultSha256 !== sha256(canonical(LEDGER[hit_{key}].result)))) {{ note({js_str(nid)}, 'LEDGER-CONFLICT', 'known effect history is missing, changed or has a different prompt key'); return summary('LEDGER-CONFLICT') }}")
            a(f"const replayed_{var} = hit_{key} !== null")
            a(f"let {raw}")
            a(f"if (replayed_{var}) {{")
            a(f"  log(`REPLAYED-FROM-LEDGER at {nid}: already recorded against this "
              f"campaign — the effect is not performed again`)")
            a(f"  note({js_str(nid)}, 'REPLAYED', 'once-only ledger hit; effect not repeated')")
            a(f"  {raw} = LEDGER[hit_{key}].result")
            if replay_runtime:
                a(f"  {raw} = ledgerReplay({js_str(nid)}, {prompt}, {opts(n, ir, phase, label)}, {raw}, hit_{key})")
            if worktree_base_node(n):
                a(f"  {raw} = checkedBase({raw}, {opts(n, ir, phase, label)})")
            a("} else {")
            a(f"  if (!confirmed({js_str(nid)})) {{")
            a(f"    note({js_str(nid)}, 'REFUSED', 'irreversible node not named in confirm')")
            a(f"    log(`REFUSED at {nid}: irreversible, and confirm does not name it. "
              f"Re-launch with confirm listing {nid} once a human has authorized "
              f"this specific effect.`)")
            a("    return summary('CONFIRM-REQUIRED')")
            a("  }")
            a(f"  ok_{var} = affordable({js_str('node ' + nid)})")
            a(f"  if (!ok_{var}) {{")
            a(f"    note({js_str(nid)}, 'SKIPPED', 'budget floor reached')")
            if on_red == "halt":
                a("    return summary('BUDGET-EXHAUSTED')")
            a("  }")
            a(f"  {raw} = ok_{var} ? await spawn({prompt}, {opts(n, ir, phase, label)}) : null")
            # Recorded the moment it returns, so the row exists even if a later
            # node halts the campaign.
            a(f"  if ({raw}) LEDGER_WRITES.push({{ key: {key}, node: {js_str(nid)}, "
              f"campaign, result: {raw} }})")
            a("}")
        else:
            a(f"ok_{var} = affordable({js_str('node ' + nid)})")
            a(f"if (!ok_{var}) {{")
            a(f"  note({js_str(nid)}, 'SKIPPED', 'budget floor reached')")
            if on_red == "halt":
                a("  return summary('BUDGET-EXHAUSTED')")
            a("}")
            a(f"const {raw} = ok_{var} ? await spawn({prompt}, {opts(n, ir, phase, label)}) : null")
        if n.get('contract') == 'SliceV1':
            a(f"if ({raw} && Object.prototype.hasOwnProperty.call({raw}, 'packetConflict')) {{ RESULTS[{js_str(nid)}] = {raw}; note({js_str(nid)}, 'PACKET-CONFLICT', 'locked-check conflict requires a recorded operator ruling'); return summary('HALTED') }}")
        # A node restored from the ledger already carries its provenance.
        if n.get("irreversible"):
            a(f"if (!replayed_{var}) {{")
        # A null from a ceiling-declined spawn is exhaustion, not death:
        # it files SKIPPED (record-run doctrine: budget-declined work is
        # neither success nor failure) and a halt policy ends the run
        # BUDGET-EXHAUSTED, never NODE-DEAD. A floor-declined node was
        # already filed SKIPPED above and must not be re-filed dead.
        a(f"if (!{raw} && !ok_{var}) {{")
        a("  // declined by the token floor above — nothing died")
        if has_ceiling:
            a(f"}} else if (!{raw} && DECLINED > d0_{var}) {{")
            a(f"  note({js_str(nid)}, 'SKIPPED', `spawn declined by the ${{DECLINED_BY}}`)")
            if on_red == "halt":
                a(f"  log(`node {nid} not run — ${{DECLINED_BY}} reached; halting as exhausted, not as dead`)")
                a("  return summary('BUDGET-EXHAUSTED')")
            a(f"}} else if (!{raw}) {{")
        else:
            a(f"}} else if (!{raw}) {{")
        a(f"  note({js_str(nid)}, 'DEAD', 'node returned nothing')")
        if on_red == "halt":
            a(f"  log(`node {nid} died — halting; an unverified gate never passes by default`)")
            a("  return summary('NODE-DEAD')")
        else:
            a(f"  log(`node {nid} died — continuing per onRed={on_red}`)")
        a("} else {")
        a(f"  note({js_str(nid)}, 'OK', '')")
        a("}")
        if n.get("irreversible"):
            a("}")
        if red_team_checked(n) or (n.get("contract") == "RedTeamV1" and verified):
            a(emit_red_team_check(n, raw))
        source_ids = red_team_sources(n, ir) if n.get("contract") == "RedTeamV1" and n.get("haltWhen") else []
        if source_ids:
            threshold = f", {js_str(n['blockAbove'])}" if n.get("blockAbove") else ""
            a(f"const sourceProblem_{var} = redTeamSourceProblem({json.dumps(source_ids)}, {raw}, RESULTS[{js_str(n.get('after'))}]{threshold})")
            a(f"if (sourceProblem_{var}) {{ RESULTS[{js_str(nid)}] = {raw}; note({js_str(nid)}, 'HALTED', sourceProblem_{var}); return summary('HALTED') }}")
        if n.get("haltWhen"):
            # Halt on the raw contract: the gate reads the node's own fields.
            a(emit_halt(n, raw))
        if verified:
            # A declared tier always runs, fan-out or not.
            need = math.ceil(panel / 2)
            sink = (", " + lesson_sink(n, need)
                    if (n.get("memory") or {}).get("emit") else "")
            if n.get("contract") == "RedTeamV1":
                sink = ((sink or ", undefined") + ", true, " + json.dumps(red_team_sources(n, ir))
                        + ", " + json.dumps(red_team_key(n, ir)))
            a(f"const {var} = await verifyItems({raw}, {js_str(over)}, "
              f"{js_str(nid)}, {js_str(phase)}, {panel}, {need}{sink})")
            a(f"log(`{nid}: ${{{var}.length}} item(s) survived {tier}`)")

    if n.get('cites'):
        a(f"const steps_{var} = stepCitations({js_str(nid)}, {var})")
        a(f"if (steps_{var}) {{ note({js_str(nid)}, 'UNPROVEN', steps_{var}); INCOMPLETE = true; RESULTS[{js_str(nid)}] = {var}; return summary('UNPROVEN') }}")
    pg = prove_gate(n)
    if pg:
        a(f"const cite_{var} = citation({js_str(nid)}, {js_str(pg)}, {var})")
        a(f"if (cite_{var}) {{")
        a(f"  log(`UNPROVEN ${{cite_{var}}}`)")
        a(f"  note({js_str(nid)}, 'UNPROVEN', cite_{var})")
        a("  INCOMPLETE = true")
        a("}")
    if n.get("sameShaAs"):
        # Each gate resolves its commit when it runs. Two gates that are
        # meant to certify one head are compared here, in code, because a
        # branch that moves between them is otherwise recorded COMPLETE
        # with a verdict about one commit and a gate pass about another.
        a(f"const same_{var} = sameSha({js_str(nid)}, {var}, {js_str(n['sameShaAs'])})")
        a(f"if (same_{var}) {{")
        a(f"  log(`HALT at {nid}: ${{same_{var}}}`)")
        a(f"  note({js_str(nid)}, 'HALTED', same_{var})")
        a(f"  RESULTS[{js_str(nid)}] = {var}")
        a("  return summary('HALTED')")
        a("}")
    a(f"RESULTS[{js_str(nid)}] = {var}")
    if n.get("decides"):
        a(f"DECISIONS[{js_str(n['decides'])}] = {var}")
        a(f"if ({var} && {var}.overturned_prior) log("
          f"`DECISION {n['decides']}: overturned the prior — ${{{var}.chosen}}`)")
    if guard:
        a("}")
    return "\n".join(L)


def emit_judges(n, ir, prompt, phase):
    """Elect a surviving candidate by exact key and a strict majority of seats."""
    nid = n["id"]
    var = "n_" + nid.replace("-", "_")
    seats = judge_size(n)
    need = seats // 2 + 1
    L = []; a = L.append
    a(f"const candidates_{var} = RESULTS[{js_str(n['after'])}]")
    a(f"if (!Array.isArray(candidates_{var}) || !candidates_{var}.length) {{")
    a(f"  note({js_str(nid)}, 'NO-CANDIDATES', 'no surviving design seat returned a candidate')")
    a("  return summary('NO-CANDIDATES')")
    a("}")
    a(f"const keys_{var} = candidates_{var}.map(c => c && c.key)")
    a(f"if (keys_{var}.some(k => typeof k !== 'string' || !/^[a-z][a-z0-9-]*$/.test(k) || k === 'none') || new Set(keys_{var}).size !== keys_{var}.length) {{")
    a(f"  note({js_str(nid)}, 'INVALID-CANDIDATES', 'surviving candidates lack unique authoritative keys')")
    a("  return summary('INVALID-CANDIDATES')")
    a("}")
    a(f"const choices_{var} = [...keys_{var}, 'none']")
    a(f"const schema_{var} = {{ ...C.JudgmentV1, properties: {{ ...C.JudgmentV1.properties,")
    a(f"  winner: {{ ...C.JudgmentV1.properties.winner, enum: choices_{var} }},")
    a(f"  ranking: {{ type: 'array', minItems: choices_{var}.length, maxItems: choices_{var}.length, uniqueItems: true, items: {{ type: 'string', enum: choices_{var} }} }},")
    a(f"  strongest_objection: {{ type: 'object', required: choices_{var}, additionalProperties: false, properties: Object.fromEntries(choices_{var}.map(k => [k, {{ type: 'string', minLength: 20 }}])) }}")
    a("} }")
    a(f"if (!affordable({js_str('council ' + nid)})) {{ note({js_str(nid)}, 'SKIPPED', 'budget floor reached before judging'); return summary('BUDGET-EXHAUSTED') }}")
    a(f"const d0_{var} = DECLINED")
    label = f"`{nid}:judge${{i + 1}}`"
    a(f"const votes_{var} = await parallel(Array.from({{ length: {seats} }}, (_, i) => () =>")
    a(f"  spawn({prompt} + '\\n\\nCOUNCIL BALLOT: choose one exact key from ' + JSON.stringify(choices_{var}) + '. Return JudgmentV1. Rank every key, including none, exactly once with winner first. strongest_objection maps EVERY key to its strongest substantive objection, including your winner. No prose aliases, inferred ids or fallback candidates. Judge independently; you do not see other votes.', {opts(n, ir, phase, label, 'schema_' + var)})")
    a("))")
    a(f"if (DECLINED > d0_{var}) {{ note({js_str(nid)}, 'SKIPPED', `judge seat declined by ${{DECLINED_BY}}`); return summary('BUDGET-EXHAUSTED') }}")
    a(f"const valid_{var} = vote => !!vote && typeof vote === 'object' && !Array.isArray(vote) &&")
    a("  Object.keys(vote).every(k => " + json.dumps(['winner', 'ranking', 'rationale', 'strongest_objection'] + (['baseSeen'] if worktree_base_node(n) else [])) + ".includes(k)) &&")
    a(f"  choices_{var}.includes(vote.winner) && Array.isArray(vote.ranking) && vote.ranking.length === choices_{var}.length &&")
    a(f"  new Set(vote.ranking).size === choices_{var}.length && vote.ranking.every(k => choices_{var}.includes(k)) && vote.ranking[0] === vote.winner &&")
    a("  typeof vote.rationale === 'string' && [...vote.rationale.trim()].length >= 40 &&")
    a("  !!vote.strongest_objection && typeof vote.strongest_objection === 'object' && !Array.isArray(vote.strongest_objection) &&")
    a(f"  Object.keys(vote.strongest_objection).length === choices_{var}.length && choices_{var}.every(k => Object.prototype.hasOwnProperty.call(vote.strongest_objection, k) && typeof vote.strongest_objection[k] === 'string' && [...vote.strongest_objection[k].trim()].length >= 20)")
    a(f"const liveVotes_{var} = votes_{var}.map((vote, i) => ({{ vote, seat: i + 1 }})).filter(v => valid_{var}(v.vote))")
    a(f"const tally_{var} = Object.fromEntries(choices_{var}.map(k => [k, 0]))")
    a(f"liveVotes_{var}.forEach(v => {{ tally_{var}[v.vote.winner]++ }})")
    a(f"const elected_{var} = keys_{var}.find(k => tally_{var}[k] >= {need})")
    a(f"const council_{var} = {{ kind: 'judges', seats: {seats}, needed: {need}, tally: tally_{var}, valid: liveVotes_{var}.length, dead: votes_{var}.filter(v => v == null).length, invalid: votes_{var}.filter(v => v != null && !valid_{var}(v)).length }}")
    a(f"log('council {nid}: ' + JSON.stringify(council_{var}))")
    a(f"if (!elected_{var}) {{")
    a(f"  note({js_str(nid)}, 'NO-MAJORITY', 'no candidate received a strict majority of all judge seats; no fallback', council_{var})")
    a("  return summary('NO-MAJORITY')")
    a("}")
    a(f"const {var} = {{")
    a(f"  question: {js_str('Which surviving candidate should determine ' + n['decides'] + '?')},")
    a(f"  options: choices_{var}.map(k => ({{ option: k, argued_by: k === 'none' ? 'council abstention' : {js_str(n['after'])} + ':' + k, strongest_objection: liveVotes_{var}.map(v => 'Judge ' + v.seat + ': ' + v.vote.strongest_objection[k]).join('\\n') }})),")
    a(f"  chosen: elected_{var}, rationale: liveVotes_{var}.filter(v => v.vote.winner === elected_{var}).map(v => 'Judge ' + v.seat + ': ' + v.vote.rationale).join('\\n'),")
    a("  overturned_prior: false, frozen_by: 'none', reversible: true,")
    a(f"  evidence: liveVotes_{var}.map(v => 'Judge ' + v.seat + ' chose ' + v.vote.winner + '; ranking ' + JSON.stringify(v.vote.ranking)),")
    a(f"  council: {{ ...council_{var}, candidateSource: {js_str(n['after'])}, judgments: liveVotes_{var} }}")
    a("}")
    a(f"if (!{var}.options.some(o => o.option === {var}.chosen)) throw new Error('council decision chosen is not among options')")
    a(f"WINNERS[{js_str(nid)}] = candidates_{var}.find(c => c.key === {var}.chosen)")
    a(f"note({js_str(nid)}, 'OK', 'strict-majority candidate ' + {var}.chosen, council_{var})")
    return "\n".join(L)


def emit_repair(n, ir, specification=False, replay_runtime=False):
    """Paired fix/check rounds with per-item dropout and cumulative integration."""
    nid = n["id"]
    var = "n_" + nid.replace("-", "_")
    by_id = {x["id"]: x for x in ir["nodes"]}
    fixer = by_id[n["verifies"]]
    rep = n["repeat"]
    field, op, lit = halt_parts({"haltWhen": rep["until"]})
    phase_name = n.get("phase", "Repair")
    L = []; a = L.append

    def prompt(work, prev=None):
        mapping = subst_mapping(work)
        if prev is not None:
            mapping["prev"] = f"tokenText({prev})"
            for token in SUBST.findall(work["prompt"]):
                if token.startswith("prev."):
                    mapping[token] = f"tokenText(({prev} || {{}})[{js_str(token.split('.', 1)[1])}] ?? null)"
        mapping.update(roundDir="roundDir", lastCheck="tokenText(repairFeedback(lastCheck))")
        checker_snapshot = work.get("contract") == "FixCheckV1" and work.get("isolation") == "measure"
        pre = "" if checker_snapshot else "measurePreamble() + " if work.get("isolation") == "measure" else "basePreamble() + " if work.get("mutates") or work.get("isolation") else ""
        if ir.get("authorizedBy") and (work.get("mutates") or work.get("irreversible")):
            pre = "authorizationPreamble() + " + pre
        pre += "longPreamble() + "
        if specification:
            pre += "specificationPreamble() + "
        return pre + js_template(work["prompt"], mapping, replay_runtime or replay_features(ir))

    a(f"// ===== repair loop {nid}: fixer + fresh-tree checker =====")
    a(f"phase({js_str(phase_name)})")
    origin_checks = [n] + [by_id[k] for k in repair_integrations(n)]
    if any(x.get("contract") == "FixCheckV1" for x in origin_checks):
        a(f"if ({list_var(n['foreach'])}.some(item => !item || !repairTargets(item.targetClasses))) {{ note({js_str(nid)}, 'INVALID-TARGET-CLASSES', 'repair slices require explicit pinned targetClasses arrays'); return summary('INCOMPLETE') }}")
    a(f"let pending_{var} = {list_var(n['foreach'])}.map((item, i) => ({{ item, i, lastCheck: null, targetClasses: Array.isArray(item.targetClasses) ? [...item.targetClasses] : [], operationalBounds: item.operationalBounds || null }}))")
    a(f"let passed_{var} = [], round_{var} = 0, integrationLast_{var} = null, integrationStreaks_{var} = [], integrationRecurring_{var} = []")
    a(f"const {var} = []")
    a(f"const validReframe_{var} = (r, classes, independent = false) => !!r && (!independent || r.validated === true) && Array.isArray(r.classes) && classes.every(c => r.classes.includes(c)) && ['adopt', 'refute', 'remove'].includes(r.disposition) && ['invariant', 'classRewire'].every(k => typeof r[k] === 'string' && r[k].trim()) && r.measurement && ['command', 'result'].every(k => typeof r.measurement[k] === 'string' && r.measurement[k].trim())")
    a(f"while (pending_{var}.length && round_{var} < {int(rep['maxRounds'])}) {{")
    a(f"  round_{var}++")
    a(f"  let abort_{var} = null")
    if ir.get("treeGuard", True):
        a(f"  if (!await treeCheck(`repair {nid} round ${{round_{var}}}`, {js_str(phase_name)})) return summary(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
    a(f"  const batch_{var} = await parallel(pending_{var}.map(state => async () => {{")
    a("    const { item, i, lastCheck } = state")
    a("    const requiredClasses = state.recurring || []")
    a(f"    const feedbackIssue = repairContextIssue(repairFeedback(lastCheck))")
    a(f"    if (feedbackIssue) {{ abort_{var} = 'INCOMPLETE'; note({js_str(nid)}, 'CONTEXT-LIMIT', feedbackIssue); return state }}")
    a("    const reframeBrief = requiredClasses.length ? 'REFRAME REQUIRED: two or more consecutive checks failed on ' + JSON.stringify(requiredClasses) + '. State the authoritative system-of-record invariant. Adopt or refute a class-level rewire with a command and observed measurement, or remove the mechanism. Return structured reframe {classes,invariant,classRewire,disposition:adopt|refute|remove,measurement:{command,result}}. Another narrow patch is refused.\\n' : ''")
    a(f"    const roundDir = repairRoundDir(item.key, round_{var})")
    a(f"    if (!affordable(`{fixer['id']}:${{item.key}}`)) {{ abort_{var} = 'BUDGET-EXHAUSTED'; return {{ ...state, roundDir }} }}")
    a(f"    const fixed = await spawn(reframeBrief + {prompt(fixer)}, {opts(fixer, ir, fixer.get('phase', phase_name), '`' + fixer['id'] + ':${item.key}:r${round_' + var + '}`')})")
    a(f"    if (!fixed) {{ abort_{var} = DECLINED ? 'BUDGET-EXHAUSTED' : 'NODE-DEAD'; return {{ ...state, roundDir }} }}")
    if fixer.get("contract") == "SliceV1":
        a(f"    if (Object.prototype.hasOwnProperty.call(fixed, 'packetConflict')) {{ abort_{var} = 'HALTED'; note({js_str(fixer['id'])}, 'PACKET-CONFLICT', 'Locked-check conflict requires a recorded operator ruling'); return {{ ...state, fixed, roundDir }} }}")
        a(f"    const resourceIssue = repairResourcesIssue(fixed)")
        a(f"    if (resourceIssue) {{ abort_{var} = 'HALTED'; note({js_str(nid)}, 'INVALID-SHARED-RESOURCES', resourceIssue, {{ item: item.key, round: round_{var} }}); return {{ ...state, fixed, roundDir }} }}")
    a("    const contextIssue = repairContextIssue(fixed)")
    a(f"    if (contextIssue) {{ abort_{var} = 'INCOMPLETE'; note({js_str(nid)}, 'CONTEXT-LIMIT', contextIssue); return {{ ...state, fixed, roundDir }} }}")
    a(f"    const patches = [...(state.patches || []), {{ item: item.key, round: round_{var}, patch: roundDir + 'patch.diff', patchSha256: fixed.patchSha256 }}]")
    a(f"    const originContext = {{ base: BASE.sha, item: item.key, round: round_{var}, patches, current: patches[patches.length - 1], targetClasses: [...state.targetClasses], operationalBounds: state.operationalBounds, severityFloor: {js_str(rep.get('severityFloor', 'MEDIUM'))} }}")
    a("    const originBrief = 'ORIGIN REPLAY CONTEXT: ' + JSON.stringify(originContext) + '\\nReplay the reproduction and its valid control on the bare launch base and EACH listed complete patch in a fresh base archive, not cumulatively. Use repair-replay.py to obtain originEvidence. New code location or identifier age is not origin evidence. Missing replay/control means INCOMPLETE. Attack every sharedResources writer and reader supplied by the fixer, including existing writers reached by a new reader.\\n'")

    a(f"    if (requiredClasses.length && !validReframe_{var}(fixed.reframe, requiredClasses)) {{ abort_{var} = 'REFRAME-REQUIRED'; note({js_str(nid)}, 'REFRAME-REQUIRED', `${{item.key}}: third narrow patch refused`, {{ classes: requiredClasses }}); return {{ ...state, fixed, roundDir }} }}")
    a(f"    if (!affordable(`{nid}:${{item.key}}`)) {{ abort_{var} = 'BUDGET-EXHAUSTED'; return {{ ...state, fixed, roundDir }} }}")
    if n.get("contract") == "FixCheckV1":
        a("    const patchManifest = await repairReadPatch(originContext)")
        a(f"    if (patchManifest.issue) {{ abort_{var} = 'INCOMPLETE'; note({js_str(nid)}, 'DIFF-UNPROVEN', patchManifest.issue); return {{ ...state, fixed, roundDir, patches }} }}")
        proof_brief = "repairProofBrief(patchManifest, originContext, fixed) + "
    else:
        proof_brief = ""
    checker_spawn = "repairCheckedSpawn(originContext, patchManifest, " if n.get("contract") == "FixCheckV1" else "spawn("
    a(f"    let checked = await {checker_spawn}originBrief + {proof_brief}reframeBrief + 'Independently validate any supplied reframe against its authoritative invariant and rerun its measurement yourself; return reframe.validated true only with your own measurement.\\n' + {prompt(n, 'fixed')}, {opts(n, ir, phase_name, '`' + nid + ':${item.key}:r${round_' + var + '}`')})")
    a(f"    if (!checked) {{ abort_{var} = DECLINED ? 'BUDGET-EXHAUSTED' : 'NODE-DEAD'; return {{ ...state, fixed, roundDir }} }}")
    if n.get("contract") == "RedTeamV1":
        a(f"    if (redTeamIncoherent(checked)) {{ abort_{var} = 'HALTED'; return {{ ...state, fixed, roundDir, lastCheck: checked }} }}")
    if n.get("contract") == "FixCheckV1":
        a(f"    if (checked.verdict === 'PASS' && ((checked.findings || []).length || (checked.blockers || []).length)) {{ abort_{var} = 'HALTED'; return {{ ...state, fixed, roundDir, lastCheck: checked }} }}")
        a("    let diffAttack = null")
        a("    if (checked.verdict === 'PASS') {")
        a("      const coherent = repairCheckOrigins(checked, originContext)")
        a(f"      if (coherent.issue) {{ abort_{var} = 'INCOMPLETE'; note({js_str(nid)}, 'ORIGIN-UNPROVEN', coherent.issue); return {{ ...state, fixed, roundDir, lastCheck: checked, patches }} }}")
        a("      const proofIssue = repairSiblingIssue(checked, originContext, fixed) || repairCoverageIssue(checked, patchManifest, fixed, originContext) || repairCheckerEvidenceIssue(checked, originContext, patchManifest)")
        a(f"      if (proofIssue) {{ abort_{var} = 'INCOMPLETE'; note({js_str(nid)}, proofIssue.split(':')[0], proofIssue); return {{ ...state, fixed, roundDir, lastCheck: checked, patches }} }}")
        a(f"      const review = await repairDiffAttack(originContext, patchManifest, {js_str(phase_name)})")
        a("      diffAttack = review.receipt")
        a(f"      if (review.issue) {{ abort_{var} = 'INCOMPLETE'; note({js_str(nid)}, 'DIFF-ATTACK-UNPROVEN', review.issue); return {{ ...state, fixed, roundDir, lastCheck: checked, patches }} }}")
        a("      if (review.findings.length) checked = { ...checked, verdict: 'FAIL', findings: review.findings, blockers: [], evidence: [...checked.evidence, 'Harness diff attack kept '+review.findings.length+' claim(s) open'], diffAttack }")
        a("      else checked = { ...checked, diffAttack }")
        a("    }")
        a("    const attribution = repairCheckOrigins(checked, originContext)")
        a(f"    if (attribution.issue) {{ abort_{var} = 'INCOMPLETE'; note({js_str(nid)}, 'ORIGIN-UNPROVEN', attribution.issue, {{ item: item.key, round: round_{var} }}); return {{ ...state, fixed, roundDir, lastCheck: checked, patches }} }}")


    a(f"    const complete = checked[{js_str(field)}] {op} {lit}")
    a(f"    if (complete && requiredClasses.length && !validReframe_{var}(checked.reframe, requiredClasses, true)) {{ abort_{var} = 'REFRAME-REQUIRED'; note({js_str(nid)}, 'REFRAME-REQUIRED', `${{item.key}}: checker did not validate the class reframe`); return {{ ...state, fixed, roundDir, lastCheck: checked }} }}")
    if n.get("contract") == "FixCheckV1":
        a(f"    FIX_ORIGINS.push({{ node: {js_str(nid)}, item: item.key, round: round_{var}, origins: attribution.origins, verdict: checked.verdict, context: originContext, findings: checked.findings, blockers: checked.blockers, evidence: checked.evidence, check: checked, commits: checked.verdict === 'PASS' ? (checked.commits || []) : [], sharedResources: fixed.sharedResources || [], fixerSiblings: fixed.siblings || [], diffAttack }})")
    class_fields = rep.get("classBy") or ["defectClass"]
    a(f"    const classFields = {json.dumps(class_fields)}")
    a(f"    const findings = Array.isArray(checked[{js_str(n.get('verifyOver') or 'findings')}]) ? checked[{js_str(n.get('verifyOver') or 'findings')}] : []")
    a("    const classes = [...new Set(findings.map(f => classFields.every(k => typeof f[k] === 'string' && f[k].trim()) ? classFields.map(k => f[k]).join('|') : '__unclassified__'))]")
    a("    if (!complete && !classes.length) classes.push('__unclassified__')")
    a("    const previous = new Map((state.streaks || []).map(x => [x.class, x.rounds]))")
    a(f"    const streaks = complete ? [] : classes.map(c => ({{ class: c, rounds: [...(previous.get(c) || []), round_{var}] }}))")
    a(f"    const recurring = streaks.filter(x => x.rounds.length >= {rep.get('reframeAfter', 2)})")
    a(f"    if (recurring.length) note({js_str(nid)}, 'RECURRING-CLASS', `${{item.key}}: next round must reframe`, {{ item: item.key, classes: recurring }})")
    if rep.get("classBy"):
        a(f"    RECURRING_CLASSES.push(...recurring.map(x => ({{ ...x, node: {js_str(nid)}, item: item.key, keys: [] }})))")
    origin_data = ", origins: attribution.origins" if n.get("contract") == "FixCheckV1" else ""
    a(f"    note({js_str(nid)}, complete ? 'OK' : 'REPAIR', `${{item.key}} round ${{round_{var}}}`, {{ item: item.key, round: round_{var}, roundDir, complete{origin_data} }})")
    a("    return { ...state, fixed, roundDir, lastCheck: checked, complete, streaks, recurring: recurring.map(x => x.class), patches }")
    a("  }))")
    a(f"  passed_{var}.push(...batch_{var}.filter(x => x.complete))")
    a(f"  pending_{var} = batch_{var}.filter(x => !x.complete)")
    a(f"  RESULTS[{js_str(fixer['id'])}] = [...passed_{var}, ...pending_{var}].map(x => x.fixed).filter(Boolean)")
    a(f"  RESULTS[{js_str(nid)}] = [...passed_{var}, ...pending_{var}].map(x => x.lastCheck).filter(Boolean)")
    if ir.get("treeGuard", True):
        a(f"  if (!await treeCheck(`after repair {nid} round ${{round_{var}}}`, {js_str(phase_name)})) return summary(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
    a(f"  if (abort_{var}) {{ INCOMPLETE = true; note({js_str(nid)}, 'INCOMPLETE', abort_{var}); return summary(abort_{var}) }}")
    integration = rep.get("integrate") or []
    if integration:
        merge, review = (by_id[k] for k in integration)
        mfield, mop, mlit = halt_parts(review)
        a(f"  if (passed_{var}.length && (!pending_{var}.length || round_{var} < {int(rep['maxRounds'])})) {{")
        a(f"    const roundDir = repairRoundDir('_integration', round_{var})")
        a(f"    const lastCheck = integrationLast_{var}")
        a(f"    const requiredClasses = integrationRecurring_{var}")
        a("    const reframeBrief = requiredClasses.length ? 'REFRAME REQUIRED for merged-tree classes ' + JSON.stringify(requiredClasses) + ': state the authoritative invariant and adopt/refute the class rewire with a command and measured result, or remove the mechanism. Return structured reframe evidence; the independent review must validate it.\\n' : ''")
        a(f"    if (!affordable({js_str(merge['id'])})) {{ INCOMPLETE = true; return summary('BUDGET-EXHAUSTED') }}")
        a(f"    const integrationInputs = passed_{var}.map(s => ({{ item: s.item.key, patches: s.patches, packetEdits: s.fixed.packetEdits || [], siblings: s.fixed.siblings || [], sharedResources: s.fixed.sharedResources || [] }}))")
        a("    const inputIssue = repairContextIssue(integrationInputs, repairFeedback(lastCheck))")
        a(f"    if (inputIssue) {{ INCOMPLETE = true; note({js_str(merge['id'])}, 'CONTEXT-LIMIT', inputIssue); return summary('INCOMPLETE') }}")
        a(f"    const merged = await spawn(reframeBrief + {prompt(merge, 'integrationInputs')}, {opts(merge, ir, merge.get('phase', phase_name), '`' + merge['id'] + ':r${round_' + var + '}`')})")
        a(f"    RESULTS[{js_str(merge['id'])}] = merged")
        a("    if (!merged) { INCOMPLETE = true; return summary(DECLINED ? 'BUDGET-EXHAUSTED' : 'NODE-DEAD') }")
        if merge.get("contract") == "SliceV1":
            a(f"    if (Object.prototype.hasOwnProperty.call(merged, 'packetConflict')) {{ INCOMPLETE = true; note({js_str(merge['id'])}, 'PACKET-CONFLICT', 'Locked-check conflict requires a recorded operator ruling'); return summary('HALTED') }}")
            a("    const resourceIssue = repairResourcesIssue(merged)")
            a(f"    if (resourceIssue) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'INVALID-SHARED-RESOURCES', resourceIssue, {{ item: '_integration', round: round_{var} }}); return summary('HALTED') }}")
        a("    const mergedIssue = repairContextIssue(merged)")
        a(f"    if (mergedIssue) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'CONTEXT-LIMIT', mergedIssue); return summary('INCOMPLETE') }}")
        a(f"    const originContext = {{ base: BASE.sha, item: '_integration', round: round_{var}, patches: passed_{var}.flatMap(state => state.patches || []), integrated: {{ item: '_integration', round: round_{var}, patch: roundDir + 'patch.diff', patchSha256: merged.patchSha256 }}, targetClasses: [...new Set(passed_{var}.flatMap(state => state.targetClasses || []))], operationalBounds: repairCombineBounds(passed_{var}.map(state => state.operationalBounds)), severityFloor: {js_str(rep.get('severityFloor', 'MEDIUM'))} }}")
        if 'subsetAttempts' in rep:
            a(f"    originContext.subsetAttempts = {int(rep['subsetAttempts'])}")
        a("    const originBrief = 'ORIGIN REPLAY CONTEXT: ' + JSON.stringify(originContext) + '\\nReplay bare base and EVERY component patch separately on fresh base archives, then the complete integrated patch. Only a harm absent from base and all component patches but reproduced on the integrated patch is cross-slice. Attack the complete sharedResources writer/reader list from the integration result.\\n'")

        if 'subsetAttempts' in rep:
            a("    const subsetBrief = 'For every reproduced runtime integration finding, run repair-replay.py with this exact context, control and command. Preserve its originEvidence.subsetDiagnosis in the finding. The subset receipts guide diagnosis only.\\n'")
        a(f"    if (requiredClasses.length && !validReframe_{var}(merged.reframe, requiredClasses)) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'REFRAME-REQUIRED', 'third narrow integration patch refused'); return summary('REFRAME-REQUIRED') }}")
        if ir.get("treeGuard", True):
            a(f"    if (!await treeCheck(`integration {nid} round ${{round_{var}}}`, {js_str(phase_name)})) return summary(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
        a(f"    if (!affordable({js_str(review['id'])})) {{ INCOMPLETE = true; return summary('BUDGET-EXHAUSTED') }}")
        if review.get("contract") == "FixCheckV1":
            a("    const patchManifest = await repairReadPatch(originContext)")
            a(f"    if (patchManifest.issue) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'DIFF-UNPROVEN', patchManifest.issue); return summary('INCOMPLETE') }}")
            proof_brief = "repairProofBrief(patchManifest, originContext, merged) + "
        else:
            proof_brief = ""
        checker_spawn = "repairCheckedSpawn(originContext, patchManifest, " if review.get("contract") == "FixCheckV1" else "spawn("
        subset_brief = "subsetBrief + " if 'subsetAttempts' in rep else ""
        a(f"    let integrated = await {checker_spawn}originBrief + {subset_brief}{proof_brief}reframeBrief + {prompt(review, 'merged')}, {opts(review, ir, review.get('phase', phase_name), '`' + review['id'] + ':r${round_' + var + '}`')})")
        a(f"    RESULTS[{js_str(review['id'])}] = integrated")
        a("    if (!integrated) { INCOMPLETE = true; return summary(DECLINED ? 'BUDGET-EXHAUSTED' : 'NODE-DEAD') }")
        if review.get("contract") == "RedTeamV1":
            a("    if (redTeamIncoherent(integrated)) { INCOMPLETE = true; return summary('HALTED') }")
        if ir.get("treeGuard", True):
            a(f"    if (!await treeCheck(`after integration {nid} round ${{round_{var}}}`, {js_str(phase_name)})) return summary(TREE.unknown ? 'TREE-UNKNOWN' : 'TREE-MOVED')")
        if review.get("contract") == "FixCheckV1":
            a("    if (integrated.verdict === 'PASS' && ((integrated.findings || []).length || (integrated.blockers || []).length)) { INCOMPLETE = true; return summary('HALTED') }")
            a("    let diffAttack = null")
            a("    if (integrated.verdict === 'PASS') {")
            a("      const coherent = repairCheckOrigins(integrated, originContext)")
            a(f"      if (coherent.issue) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'ORIGIN-UNPROVEN', coherent.issue); return summary('INCOMPLETE') }}")
            a("      const proofIssue = repairSiblingIssue(integrated, originContext, merged) || repairCoverageIssue(integrated, patchManifest, merged, originContext) || repairCheckerEvidenceIssue(integrated, originContext, patchManifest)")
            a(f"      if (proofIssue) {{ INCOMPLETE = true; note({js_str(review['id'])}, proofIssue.split(':')[0], proofIssue); return summary('INCOMPLETE') }}")
            a(f"      const review = await repairDiffAttack(originContext, patchManifest, {js_str(review.get('phase', phase_name))})")
            a("      diffAttack = review.receipt")
            a(f"      if (review.issue) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'DIFF-ATTACK-UNPROVEN', review.issue); return summary('INCOMPLETE') }}")
            a("      if (review.findings.length) integrated = { ...integrated, verdict: 'FAIL', findings: review.findings, blockers: [], evidence: [...integrated.evidence, 'Harness integration diff attack kept claims open'], diffAttack }")
            a("      else integrated = { ...integrated, diffAttack }")
            a(f"      RESULTS[{js_str(review['id'])}] = integrated")
            a("    }")
            a("    const attribution = repairCheckOrigins(integrated, originContext)")
            a(f"    if (attribution.issue) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'ORIGIN-UNPROVEN', attribution.issue, {{ item: '_integration', round: round_{var} }}); return summary('INCOMPLETE') }}")

            if 'subsetAttempts' in rep:
                a("    if (integrated.verdict !== 'PASS') integrated = repairReviewedSubsets(integrated, originContext)")
                a(f"    RESULTS[{js_str(review['id'])}] = integrated")
            a(f"    note({js_str(review['id'])}, 'ORIGIN-TALLY', 'merged-tree origin replay completed', {{ item: '_integration', round: round_{var}, origins: attribution.origins }})")

        a(f"    const integrationFailed = integrated[{js_str(mfield)}] {mop} {mlit}")
        a(f"    if (!integrationFailed && requiredClasses.length && !validReframe_{var}(integrated.reframe, requiredClasses, true)) {{ INCOMPLETE = true; note({js_str(review['id'])}, 'REFRAME-REQUIRED', 'independent integration review did not validate the class reframe'); return summary('REFRAME-REQUIRED') }}")
        if review.get("contract") == "FixCheckV1":
            a(f"    FIX_ORIGINS.push({{ node: {js_str(review['id'])}, item: '_integration', integration: true, round: round_{var}, origins: attribution.origins, verdict: integrated.verdict, context: originContext, findings: integrated.findings, blockers: integrated.blockers, evidence: integrated.evidence, check: integrated, commits: integrated.verdict === 'PASS' ? (integrated.commits || []) : [], sharedResources: merged.sharedResources || [], fixerSiblings: merged.siblings || [], diffAttack }})")
        a(f"    integrationLast_{var} = integrated")
        a("    if (integrationFailed) {")
        a(f"      const classFields = {json.dumps(class_fields)}")
        a("      const classes = [...new Set((integrated.findings || []).map(f => classFields.every(k => typeof f[k] === 'string' && f[k].trim()) ? classFields.map(k => f[k]).join('|') : '__unclassified__'))]")
        a("      if (!classes.length) classes.push('__unclassified__')")
        a(f"      const previous = new Map(integrationStreaks_{var}.map(x => [x.class, x.rounds]))")
        a(f"      integrationStreaks_{var} = classes.map(c => ({{ class: c, rounds: [...(previous.get(c) || []), round_{var}] }}))")
        a(f"      const recurring = integrationStreaks_{var}.filter(x => x.rounds.length >= {rep.get('reframeAfter', 2)})")
        a(f"      integrationRecurring_{var} = recurring.map(x => x.class)")
        a(f"      if (recurring.length) note({js_str(review['id'])}, 'RECURRING-CLASS', 'next integration must reframe', {{ classes: recurring }})")
        if rep.get("classBy"):
            a(f"      RECURRING_CLASSES.push(...recurring.map(x => ({{ ...x, node: {js_str(review['id'])}, keys: [] }})))")
        a(f"      note({js_str(review['id'])}, 'REPAIR', 'merged-tree review failed; reopen passing slices with its findings', {{ round: round_{var} }})")
        a(f"      pending_{var}.push(...passed_{var}.map(x => ({{ ...x, complete: false, lastCheck: integrated, streaks: integrationStreaks_{var}, recurring: integrationRecurring_{var} }})))")
        a(f"      passed_{var} = []")
        a("    } else {")
        a(f"      integrationStreaks_{var} = []; integrationRecurring_{var} = []")
        a(f"      note({js_str(review['id'])}, 'OK', 'merged-tree review passed', {{ round: round_{var} }})")
        a("    }")
        a("  }")
    a("}")
    a(f"{var}.push(...[...passed_{var}, ...pending_{var}].map(x => x.lastCheck).filter(Boolean))")
    a(f"RESULTS[{js_str(nid)}] = {var}")
    a(f"if (pending_{var}.length) {{")
    a("  INCOMPLETE = true")
    a(f"  note({js_str(nid)}, 'INCOMPLETE', 'repair round cap reached', {{ rounds: round_{var}, pending: pending_{var}.map(x => x.item.key) }})")
    a("  return summary('INCOMPLETE')")
    a("}")
    body = "\n".join(L)
    # A loop waits on a park like any other node. Without this its fixer was
    # handed the null of a step nobody had taken, and everything after the
    # loop ran in the run that parked.
    members = [nid, fixer["id"], *repair_integrations(n)]
    upstream = [d for d in dict.fromkeys(d for m in members for d in after_ids(by_id.get(m) or {})) if d not in members]
    if not upstream or not any(o.get("actor", "agent") != "agent" for o in ir["nodes"]):
        return body
    waits_on = ", ".join(upstream)
    return "\n".join([
        f"if ({json.dumps(upstream)}.some(id => BLOCKED.has(id))) {{",
        f"  note({js_str(nid)}, 'BLOCKED', {js_str('blocked on ' + waits_on)})",
        f"  log({js_str('BLOCKED at ' + nid + ': inherited from ' + waits_on)})",
        f"  for (const id of {json.dumps(members)}) {{ BLOCKED.add(id); RESULTS[id] = null }}",
        "  INCOMPLETE = true",
        "} else {", body, "}"])


def emit_repeat(n, ir, prompt, phase, panel, over):
    """Loop-until-dry discovery: re-run the finder until K consecutive rounds
    surface nothing new, bounded by maxRounds and the budget floor.

    The dedup set holds everything SEEN, not everything confirmed — dedup
    against survivors instead and every judge-rejected item reappears next
    round, so the loop never converges.
    """
    nid = n["id"]
    var = "n_" + nid.replace("-", "_")
    rep = n["repeat"]
    keys = rep["dedupeBy"]
    dry_target = int(rep["untilDryRounds"])
    max_rounds = int(rep["maxRounds"])
    need = math.ceil(panel / 2) if panel else 0
    lst = list_var(n["foreach"]) if n.get("foreach") else None
    label = f"`{nid}:${{item.key || i}}`" if lst else js_str(nid)

    L = []
    a = L.append
    mem = n.get("memory") or {}
    a(f"const {var} = []")
    a(f"const seen_{var} = new Set()")
    classes = rep.get("classBy")
    if classes:
        a(f"const classes_{var} = new Map()")
    if mem.get("seed"):
        # Prior keys land in the advisory list only. seen_ stays empty on
        # purpose: it decides what this run discards, and a run must never
        # discard a finding because an earlier run knew about it.
        a(f"const seenList_{var} = "
          f"((_seedSrc[{js_str(mem['seed'])}] || {{}}).keys || []).slice()")
    else:
        a(f"const seenList_{var} = []")
    a(f"let dry_{var} = 0, round_{var} = 0")
    keyexpr = " + '|' + ".join(f"String(it[{js_str(k)}])" for k in keys)
    a(f"const key_{var} = it => {keyexpr}")
    a(f"while (dry_{var} < {dry_target} && round_{var} < {max_rounds}) {{")
    a(f"  round_{var}++")
    a(f"  if (!affordable(`{nid} round ${{round_{var}}}`)) {{")
    a(f"    note({js_str(nid)}, 'SKIPPED', `stopped at round ${{round_{var}}} on budget floor; "
      f"discovery INCOMPLETE`)")
    a("    break")
    a("  }")
    # Round 1 of the fan-out, unverified — dedup happens before verification
    # so the panel never re-judges an item a previous round already saw.
    # The unfiltered array is kept so per-worker attribution survives a
    # death: filtering first shifted survivors into dead workers' slots.
    on_red = n.get("onRed", "drop+log")
    has_ceiling = (ir.get("budget") or {}).get("maxNodes") is not None
    if has_ceiling:
        a(f"  const d0r_{var} = DECLINED")
    if lst:
        a(f"  const rawAll_{var} = await parallel({lst}.map((item, i) => () =>")
        a(f"    spawn({prompt}, {opts(n, ir, phase, label)})")
        a("  ))")
        expected = f"{lst}.length"
    else:
        a(f"  const one_{var} = await spawn({prompt}, {opts(n, ir, phase, label)})")
        a(f"  const rawAll_{var} = [one_{var}]")
        expected = "1"
    a(f"  const raw_{var} = rawAll_{var}.filter(Boolean)")
    # A spawn the node ceiling declined is exhaustion, not death: every
    # later round would be declined too, so the sweep ends here — SKIPPED
    # under drop+log, BUDGET-EXHAUSTED under halt, never NODE-DEAD.
    if has_ceiling:
        a(f"  const declined_{var} = DECLINED - d0r_{var}")
        a(f"  if (declined_{var}) {{")
        a(f"    note({js_str(nid)}, 'SKIPPED', `round ${{round_{var}}}: "
          f"${{declined_{var}}} spawn(s) declined by the ${{DECLINED_BY}} — "
          f"discovery INCOMPLETE`, {{ round: round_{var}, declined: declined_{var} }})")
        if on_red == "halt":
            a(f"    log(`node {nid}: ${{DECLINED_BY}} reached in round ${{round_{var}}} — "
              f"halting as exhausted, not as dead`)")
            a(f"    RESULTS[{js_str(nid)}] = {var}")
            a("    return summary('BUDGET-EXHAUSTED')")
        else:
            a("    break")
        a("  }")
    # A round that lost a worker proves nothing about that worker's ground,
    # so it must never count toward the dry rule — count it and a finder
    # that keeps crashing ends the sweep looking converged, which is silent
    # incompleteness with a good alibi. onRed decides whether a death ends
    # the campaign or the round carries on with the workers that returned.
    a(f"  const deadRound_{var} = raw_{var}.length < {expected}")
    a(f"  if (deadRound_{var}) {{")
    a(f"    note({js_str(nid)}, 'DEAD', `round ${{round_{var}}}: only "
      f"${{raw_{var}.length}}/${{{expected}}} worker(s) returned`, "
      f"{{ round: round_{var}, returned: raw_{var}.length, of: {expected} }})")
    if on_red == "halt":
        a(f"    log(`node {nid}: worker died in round ${{round_{var}}} — "
          f"halting per onRed=halt`)")
        a(f"    RESULTS[{js_str(nid)}] = {var}")
        a("    return summary('NODE-DEAD')")
    else:
        a(f"    log(`{nid} round ${{round_{var}}}: "
          f"${{{expected} - raw_{var}.length}} worker(s) died — continuing "
          f"per onRed=drop+log; a dead round is never a dry round`)")
        a(f"    if (!raw_{var}.length) continue")
    a("  }")
    # Per-worker unique-new counts, attributed first-seen in worker order
    # and KEYED by the worker's list identity — a positional array over the
    # survivors would shift counts into dead workers' slots. A dead worker
    # reads null, distinct from a live worker that found nothing (0):
    # fan-out efficiency (which parallel worker still surfaces new ground)
    # is unmeasurable once the round's results are merged.
    wk = (f"String(({lst}[wi] || {{}}).key || wi)" if lst else "String(wi)")
    a(f"  let found_{var} = 0")
    a(f"  const fresh_{var} = []")
    a(f"  const perWorker_{var} = {{}}")
    a(f"  rawAll_{var}.forEach((r, wi) => {{")
    a(f"    const wk = {wk}")
    a(f"    if (!r) {{ perWorker_{var}[wk] = null; return }}")
    a("    let c = 0")
    a(f"    for (const it of (r[{js_str(over)}] || [])) {{")
    a(f"      found_{var}++")
    a(f"      if (!seen_{var}.has(key_{var}(it))) {{")
    a(f"        seen_{var}.add(key_{var}(it))")
    a(f"        seenList_{var}.push(key_{var}(it))")
    a(f"        fresh_{var}.push(it)")
    a("        c++")
    a("      }")
    a("    }")
    a(f"    perWorker_{var}[wk] = c")
    a("  })")
    a(f"  log(`{nid} round ${{round_{var}}}: ${{found_{var}}} found, "
      f"${{fresh_{var}.length}} new`)")
    a(f"  if (!fresh_{var}.length) {{")
    a(f"    if (deadRound_{var}) {{")
    a(f"      note({js_str(nid)}, 'OK', `round ${{round_{var}}}: nothing new "
      f"from survivors — NOT counted dry; a round with dead workers proves "
      f"nothing about their ground`, {{ round: round_{var}, "
      f"found: found_{var}, fresh: 0, kept: 0, perWorker: perWorker_{var} }})")
    a("    } else {")
    a(f"      dry_{var}++")
    a(f"      note({js_str(nid)}, 'OK', `round ${{round_{var}}} dry "
      f"(${{dry_{var}}}/{dry_target})`, {{ round: round_{var}, "
      f"found: found_{var}, fresh: 0, kept: 0, perWorker: perWorker_{var} }})")
    a("    }")
    a("    continue")
    a("  }")
    a(f"  dry_{var} = 0")
    if panel and over:
        # Priors reach the refuters, not the finder: the finder's job is to
        # look everywhere, the panel's job is to not re-derive an argument a
        # recorded objection already makes.
        pri_arg = (f", PRIORS[{js_str(mem['seed'])}]"
                   if mem.get("priors") and mem.get("seed") else "")
        a(f"  const judged_{var} = await parallel(fresh_{var}.map((it, i) => () =>")
        a(f"    refute(JSON.stringify(it), `{nid}:r${{round_{var}}}:${{i}}`, "
          f"{js_str(phase)}, {panel}{pri_arg}).then(v => ({{ ...it, ...v }}))")
        a("  ))")
        if mem.get("emit"):
            a(f"  judged_{var}.filter(Boolean).forEach({lesson_sink(n, need)})")
        a(f"  const kept_{var} = judged_{var}.filter(Boolean)"
          f".filter(v => v.kills < {need})")
        a(f"  const unchecked_{var} = judged_{var}.filter(v => v && v.unverified)")
        a(f"  if (unchecked_{var}.length) {{")
        a("    INCOMPLETE = true")
        a(f"    note({js_str(nid)}, 'INCOMPLETE', `round ${{round_{var}}}: ${{unchecked_{var}.length}} claim(s) left UNVERIFIED by missing refuters`, {{ round: round_{var}, unverified: unchecked_{var}.length }})")
        a("  }")
    else:
        a(f"  const kept_{var} = fresh_{var}")
    a(f"  {var}.push(...kept_{var})")
    if classes:
        fields = json.dumps(classes)
        a(f"  const currentClasses_{var} = new Map()")
        a(f"  for (const it of kept_{var}) {{")
        a("    // An unanswered refutation is unresolved, not a surviving defect class.")
        a("    if (it.unverified) continue")
        a(f"    const values = {fields}.map(k => it[k])")
        a("    if (values.some(v => v === undefined || v === null || String(v).trim() === '')) {")
        a(f"      note({js_str(nid)}, 'INCOMPLETE', 'surviving item omitted its declared defect class')")
        a("      INCOMPLETE = true")
        a(f"      RESULTS[{js_str(nid)}] = {var}")
        a("      return summary('MISSING-DEFECT-CLASS')")
        a("    }")
        a("    const cls = JSON.stringify(values)")
        a(f"    if (!currentClasses_{var}.has(cls)) currentClasses_{var}.set(cls, {{ class: values.join('|'), keys: [] }})")
        a(f"    currentClasses_{var}.get(cls).keys.push(key_{var}(it))")
        a("  }")
        a(f"  const recurring_{var} = []")
        a(f"  for (const [cls, found] of currentClasses_{var}) {{")
        a(f"    const previous = classes_{var}.get(cls)")
        a(f"    const consecutive = previous && previous.lastRound === round_{var} - 1")
        a(f"    const entry = {{ class: found.class, lastRound: round_{var}, rounds: [...(consecutive ? previous.rounds : []), round_{var}], keys: [...(consecutive ? previous.keys : []), ...found.keys] }}")
        a(f"    classes_{var}.set(cls, entry)")
        a(f"    if (entry.rounds.length >= {rep.get('reframeAfter', 2)}) recurring_{var}.push({{ class: entry.class, rounds: entry.rounds, keys: entry.keys }})")
        a("  }")
        a(f"  if (recurring_{var}.length) {{")
        a(f"    RECURRING_CLASSES.push(...recurring_{var})")
        a(f"    note({js_str(nid)}, 'RECURRING-CLASS', 'reframe the class before another repair', {{ recurringClasses: recurring_{var} }})")
        a("    INCOMPLETE = true")
        a(f"    RESULTS[{js_str(nid)}] = {var}")
        if on_red == "halt":
            a("    return summary('RECURRING-CLASS')")
        else:
            a("    break")
        a("  }")
    a(f"  note({js_str(nid)}, 'OK', `round ${{round_{var}}}: ${{kept_{var}.length}} kept "
      f"of ${{fresh_{var}.length}} new`, {{ round: round_{var}, found: found_{var}, "
      f"fresh: fresh_{var}.length, kept: kept_{var}.length, "
      f"perWorker: perWorker_{var} }})")
    a("}")
    a(f"if (round_{var} >= {max_rounds} && dry_{var} < {dry_target}) {{")
    a(f"  log(`{nid}: hit maxRounds {max_rounds} before the dry rule fired — "
      f"new items still arriving, or rounds kept losing workers; "
      f"discovery INCOMPLETE, not exhausted`)")
    a(f"  note({js_str(nid)}, 'INCOMPLETE', `ended on the {max_rounds}-round ceiling "
      f"before the dry rule fired; the sweep is not exhaustive`)")
    a("  INCOMPLETE = true")
    a("}")
    a(f"log(`{nid}: ${{{var}.length}} item(s) kept across ${{round_{var}}} round(s)`)")
    return "\n".join(L)


# ---------------------------------------------------------------------- main
PROBE_GRAMMAR = re.compile(r"^// -+ probe grammar --$.*?(?=^// -+ inputs --$)", re.S | re.M)


def probe_findings(ir, embedded_args=None):
    """--check: run graph-audit.js's own probe grammar over every probed node.

    The audit's grammar is the only implementation, so --check judges a
    declaration as the Probe phase does, given the same arguments. Here an
    {{A.x}} with no value reads as the word A.x, so the two agree only once
    the audit re-checks with the real binding. A command holding an untyped
    later-bound token ({{item...}}, {{prev}}) is left to the audit.
    """
    import subprocess
    nodes = [n for n in ir.get("nodes") or [] if audit_probed(n)]
    if not nodes:
        return []
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "workflows", "graph-audit.js")
    with open(script, encoding="utf-8") as fh:
        grammar = PROBE_GRAMMAR.search(fh.read())
    if not grammar:
        return [f"probe declarations: no probe grammar section in {script}"]
    bindings = dict(ir.get("argDefaults") or {}, **(embedded_args or {}))
    program = (grammar.group(0) + "\nprocess.stdout.write(JSON.stringify(" + json.dumps(nodes)
               + ".map(n => [n.id, probeCoverage(n, " + json.dumps(bindings) + ", true).blockers])))\n")
    try:
        run = subprocess.run(["node", "-"], input=program, capture_output=True, text=True,
                             encoding="utf-8", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"probe declarations need Node.js: --check runs the probe grammar of {script} "
                f"over every isolated or mutating node ({exc})"]
    if run.returncode:
        return [f"probe declarations: the probe grammar failed under node: {run.stderr.strip()[-400:]}"]
    return [f"node '{nid}': probe: {blocker}" for nid, blockers in json.loads(run.stdout) for blocker in blockers]


def prose_pin_findings(text, ir):
    """Compare only an argDefault explicitly restated beside its own name."""
    # Preserve line positions while ignoring examples and historical Evidence.
    lines, fence = [], None
    for line in text.splitlines():
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if fence is not None:
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence) and not marker.group(2).strip():
                fence = None
            lines.append('')
        elif marker:
            fence = marker.group(1)
            lines.append('')
        else:
            lines.append(line)
    defaults = ir.get('argDefaults') or {}
    if not isinstance(defaults, dict):
        return ['argDefaults must be an object before prose pins can be compared']
    pins = {key: value for key, value in defaults.items()
            if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{7,40}', value)}
    patterns = {}
    for key in pins:
        words = re.sub(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])', ' ', key)
        alternatives = {re.escape(key), r'[ \t]+'.join(map(re.escape, words.split()))}
        name = '(?:' + '|'.join(sorted(alternatives)) + ')'
        patterns[key] = re.compile(r'(?<![\w])`?' + name + r'`?(?![\w])[ \t]*'
                                   r'(?:(?:is|at)\b|=|:)?[ \t]*`?([0-9a-f]{7,40})(?![0-9a-f])`?', re.I)
    findings, evidence_level = [], None
    for number, line in enumerate(lines, 1):
        heading = re.match(r'^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$', line)
        if heading:
            level, title = len(heading.group(1)), heading.group(2)
            if evidence_level is not None and level <= evidence_level:
                evidence_level = None
            if title.strip().lower() == 'evidence':
                evidence_level = level
        if evidence_level is not None:
            continue
        for key, pattern in patterns.items():
            for match in pattern.finditer(line):
                literal, expected = match.group(1).lower(), pins[key]
                if not (literal.startswith(expected) or expected.startswith(literal)):
                    findings.append(f'prose line {number}: {key} pin {literal} differs from argDefault {expected}')
    return findings


# record-run.py flags that are a fallback for a summary carrying no such
# verdict, with the contracts whose results the recorder reads it from.
SHELL_VALUE = r"\$\?|\$\{?\w+\}?"       # $?, $rc, ${VERDICT}: a value the step computed
RECORDER_FLAGS = (
    ("--red-team", r"SHIP|BLOCK|" + SHELL_VALUE, ("RedTeamV1",), "red-team verdict"),
    ("--harness", r"-?\d+|<[^>\s]+>|" + SHELL_VALUE, ("HarnessCheckV1", "FixCheckV1"), "harness exit"),
    ("--proof-audit", r"SOUND|WEAKENED|UNPROVEN|NOT-APPLICABLE|" + SHELL_VALUE, ("ProofV1",), "proof-audit verdict"),
)
# A line that tells the reader not to use the flag is not a step that uses it.
# The negation has to govern the using: "never pass", "do not record with".
# A negation about something else is still an instruction: "if the checks do
# not pass, record ...", "do not forget to record ...". So the negation is
# looked for in the flag's own clause, which begins after the last comma,
# colon, semicolon or full stop, or after a word that opens a new clause:
# "if the checks do not pass then record ...". Inside that clause a negated
# verb that another verb follows before the flag gives the instruction to the
# second one: "do not file the run as shippable - record ...". Four things
# that look like a second verb give no instruction: a noun after a determiner
# ("never record the run with ..."), a verb joined to the negated one ("do
# not add or pass ..."), part of a hyphenated name ("don't use record-run's
# ...") and a word inside a quotation.
INSTRUCTION_VERB = r"(?<![\w-])(?:pass|use|record|add|give|supply|set|run|call|write|file|put|rely\s+on)(?![\w-])"
# A full stop inside a file name ends no clause, and "and then" carries on with the same one.
CLAUSE_END = re.compile(r"[;:,]|\.(?!\w)|(?<![\w-])(?:(?<!\band )(?<!\bor )then|so|but|otherwise|instead|else)(?![\w-])", re.I)
NEGATED_VERB = re.compile(
    r"\b(?:never|do not|don't|must not|should not|shouldn't|cannot|can't)\s+" + INSTRUCTION_VERB, re.I)
DETERMINER = re.compile(r"(?:\b(?:the|a|an|this|that|its|your|each|every|any|one|same|or|nor)\s+|[\"'])$", re.I)
JOINED_VERBS = re.compile(r"(?:\s+(?:or|nor|and)\s+" + INSTRUCTION_VERB + r")+", re.I)


def says_not_to_use(prefix):
    """Whether the text before a flag tells the reader not to use it."""
    clause = CLAUSE_END.split(prefix)[-1]
    match = NEGATED_VERB.search(clause)
    if not match:
        return False
    tail = clause[match.end():]
    joined = JOINED_VERBS.match(tail)
    if joined:
        tail = tail[joined.end():]
    return all(DETERMINER.search(tail[:verb.start()]) for verb in re.finditer(INSTRUCTION_VERB, tail, re.I))


def recorder_flag_warnings(text, ir):
    """Prose that records a verdict with a flag the recorder will ignore.

    record-run.py takes the harness exit, the red-team verdict and the
    proof-audit verdict from the run summary whenever a node returned one,
    and reads its flags only when none did. A graph file whose prose tells
    the operator to record a post-run check with one of those flags
    therefore describes a step that changes nothing. Command blocks and
    tables of steps count as prose. The IR block does not, and neither does
    anything under an Evidence or Decisions heading or in a table whose
    first column is "When (UTC)": those are what was filed, whatever the
    section is called. --harness is a common flag name, so it counts only
    where record-run is named before it: on its line, on an earlier line
    of the same command in a block (one that ends in a backslash), or
    earlier in the same paragraph of prose. A shell variable assigned a
    value that names record-run stands for it.
    """
    lines, fenced, fence, in_ir, filed, table = [], [], None, False, None, None
    for line in text.splitlines():
        marker = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        fenced.append(fence is not None)
        if fence is not None:
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence) and not marker.group(2).strip():
                fence, in_ir = None, False
                lines.append('')
            else:
                lines.append('' if in_ir else line)
            continue
        if marker:
            fence, in_ir = marker.group(1), bool(re.match(r'json\s+graph-ir\s*$', marker.group(2).strip()))
            lines.append('')
            continue
        heading = re.match(r'^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$', line)
        if heading:
            level, title = len(heading.group(1)), heading.group(2).strip().lower()
            if filed is not None and level <= filed:
                filed = None
            if title in ('evidence', 'decisions'):
                filed = level
        if line.lstrip().startswith('|'):
            if table is None:
                table = bool(re.match(r'^\s*\|\s*When \(UTC\)\s*\|', line))
        else:
            table = None
        lines.append('' if filed is not None or table else line)
    # What precedes each line inside its own command or paragraph. A row of a
    # table and an item of a list stand alone: the one above is another step.
    before = []
    for index, line in enumerate(lines):
        earlier = lines[index - 1] if index else ''
        if (not earlier.strip() or line.lstrip().startswith('|')
                or (not fenced[index] and re.match(r'\s*(?:[-*+]|\d+[.)])\s', line))):
            before.append('')
        elif fenced[index]:
            before.append(before[index - 1] + earlier + ' ' if earlier.rstrip().endswith('\\') else '')
        else:
            before.append(before[index - 1] + earlier + ' ')
    holders = set(re.findall(r'(?m)^[ \t]*(?:export[ \t]+)?([A-Za-z_]\w*)=.*record-run', '\n'.join(lines)))

    def names_recorder(fragment, prose):
        if prose:
            # The sentence the flag stands in: what follows the last full stop
            # that ends one. The stop in record-run.py is followed by a letter,
            # and the one in "e.g." or "i.e." is followed by the rest of its sentence.
            fragment = re.split(r'(?<!\be\.g)(?<!\bi\.e)[.!?](?:\s+|$)', fragment, flags=re.I)[-1]
        return 'record-run' in fragment or any(
            re.search(r'\$\{?' + re.escape(name) + r'(?!\w)', fragment) for name in holders)

    found = []
    for flag, values, contracts, what in RECORDER_FLAGS:
        nodes = [n.get("id") for n in ir.get("nodes") or [] if isinstance(n, dict) and n.get("contract") in contracts]
        if not nodes:
            continue
        pattern = re.compile(r'(?<![\w-])' + re.escape(flag) + r'(?:[ \t]+|=)["\']?(?:' + values + r')["\']?(?![\w-])')
        hits = [(number, match.group(0)) for number, line in enumerate(lines, 1) for match in pattern.finditer(line)
                if not says_not_to_use(line[:match.start()])
                and (flag != "--harness"
                     or names_recorder(before[number - 1] + line[:match.start()], not fenced[number - 1]))]
        if not hits:
            continue
        numbers = sorted({number for number, _ in hits})
        way_out = ("Make the check a prove: node after the verdict, or record its refusal with "
                   "--veto <reason> --veto-evidence <file>." if flag == "--red-team"
                   else "Make the check a prove: node in the graph.")
        found.append(
            f"prose line{'s' if len(numbers) > 1 else ''} {', '.join(map(str, numbers))}: `{hits[0][1]}` is named as a "
            f"way to record the {what}. Node{'s' if len(nodes) > 1 else ''} {', '.join(repr(n) for n in nodes)} "
            f"return{'' if len(nodes) > 1 else 's'} it in the run summary, and record-run.py takes the summary's and "
            f"ignores the flag, so a check that runs after the run cannot change the record this way. {way_out}")
    return found


def archive_compiled(root, args, source):
    """Keep the exact executed source recoverable after the output is replaced."""
    import hashlib
    packed = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    args_sha = hashlib.sha256(packed.encode("utf-8")).hexdigest()
    raw = source.encode("utf-8")
    source_sha = hashlib.sha256(raw).hexdigest()
    folder = os.path.join(root, ".claude", "fluxpoint", "compiled")
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, args_sha + "-" + source_sha + ".graph.js")
    try:
        with open(target, "xb") as handle:
            handle.write(raw)
    except FileExistsError:
        with open(target, "rb") as handle:
            if handle.read() != raw:
                raise ValueError("immutable source archive changed: " + target)
    return target


def rerun_plan(ir, contracts, public_args, root, run_id, specification=None, projects=None, imports_resolved=None, artifact_sha256=None, graph=None):
    """Render with verified prior results, but never contact a model or forge.

    Branch readings are hypothetical matches. That is why a memo row is
    conditional rather than presented as a promised replay before the launch.
    """
    import subprocess
    helper = _sibling('replay_memo')
    source_artifact, source_sha = _sibling('run_artifacts').read(root, run_id, artifact_sha256=artifact_sha256)
    source = source_artifact['summary']
    reach = resume_reach(ir, source, run_id, projects, root, graph)
    launch = source.get('launch')
    if not isinstance(launch, dict):
        raise ValueError('resume source has no immutable launch stamp')
    replay = helper.build_memo(root, run_id, launch, compiler_version(), projects=projects, artifact_sha256=source_sha)
    def git(*argv):
        return subprocess.check_output(['git', '-C', root, *argv], text=True, encoding='utf-8', stderr=subprocess.PIPE).strip()
    base = dict(root=git('rev-parse', '--show-toplevel'), sha=git('rev-parse', 'HEAD'),
                branch=git('branch', '--show-current'), porcelain=subprocess.check_output(['git', '-C', root, 'status', '--porcelain'], text=True, encoding='utf-8'))
    runtime_args = dict(replay, _base=base, _launch=launch, _replayLaunchNonce='plan-hypothetical-live-reading',
                        _resumeFromRunId=run_id, _resumeArtifactSha256=source_sha, _priorResults=source.get('results') or {}, _ledger={}, _releases={})
    if reach is not None:
        runtime_args['_resumeReach'] = reach
    if source.get('ledger'):
        runtime_args['_ledger'] = {r['key']: r for r in source['ledger'] if isinstance(r, dict) and 'key' in r}
    if any(n.get('irreversible') for n in ir['nodes']):
        runtime_args['_ledger'] = {r['key']: r for r in _sibling('ledger').read(root) if r.get('campaign') == ir['campaign'] and r.get('key')}
    readings = [r.get('verifiedReading') for r in replay.get('_memo', {}).values()]
    readings += [r.get('tree', (r.get('payload') or {}).get('tree')) for r in replay.get('_memo', {}).values()]
    readings += [r for r in (source.get('tree') or {}).get('checks', []) if isinstance(r, dict) and r.get('tip')]
    readings = [r for r in readings if isinstance(r, dict)]
    for key in ('_memo', '_prefix', '_capture', '_ledgerCalls'):
        runtime_args.pop(key, None)
    def render(shape, inputs, state):
        compiled = emit(shape, contracts, imports_resolved, specification=specification, embedded_args=inputs, replay_state=state)
        try:
            result = subprocess.run(['node', os.path.join(os.path.dirname(__file__), 'graph-plan.js')],
                                    input=json.dumps(dict(source=compiled, args=runtime_args, results=source.get('results') or {}, readings=readings), ensure_ascii=False),
                                    capture_output=True, text=True, encoding='utf-8', timeout=30)
        except FileNotFoundError as exc:
            raise ValueError('--plan needs Node.js to render the exact generated program locally; it never spawns an agent') from exc
        if result.returncode:
            raise ValueError('plan rendering refused: ' + result.stderr.strip())
        return json.loads(result.stdout)
    rendered_output = render(ir, public_args, replay)
    rendered = rendered_output['summary']
    requested = set(public_args.get('rejudge') or {})
    reached = {r.get('gate') for r in rendered.get('rejudges', [])}
    if requested - reached:
        raise ValueError('rejudge gates are not reached: ' + ', '.join(sorted(requested - reached)))
    records = {r['node']: r for r in rendered.get('memoRecords', [])}
    old_inputs = source.get('inputs') or {}
    effective = dict(ir.get('argDefaults') or {}, **public_args)
    legacy_modes = {}
    if not replay_features(ir, public_args):
        import hashlib
        prefix = replay.get('_prefix', [])
        calls = rendered_output.get('calls') or []
        if not prefix:
            try:
                prior_calls = helper._journal_calls(run_id, projects)
                prefix = [dict(promptSha256=hashlib.sha256(helper.utf8_bytes(c['prompt'])).hexdigest(),
                               optsSha256=helper.memo_key(c['start'].get('opts', c['start'].get('options'))),
                               label=c['start'].get('label', (c['start'].get('opts') or {}).get('label')))
                          for c in prior_calls if c.get('prompt') is not None and (c.get('done') or {}).get('type') == 'result']
            except helper.ReplayError:
                prefix = []
        open_prefix, first_changed = True, None
        for index, call in enumerate(calls):
            prior = prefix[index] if index < len(prefix) else None
            match = bool(open_prefix and prior and prior['promptSha256'] == hashlib.sha256(helper.utf8_bytes(call['prompt'])).hexdigest()
                         and prior['optsSha256'] == helper.memo_key(call['opts']))
            label = call['opts'].get('label')
            if not match:
                open_prefix = False
                first_changed = first_changed or label
            legacy_modes.setdefault(label, ('prefix', 'unchanged runtime call prefix') if match else ('live', 'after first changed call ' + str(first_changed)))
    rows = []
    for n in ir['nodes']:
        nid = n['id']
        record = records.get(nid)
        if nid in legacy_modes:
            status, cause = legacy_modes[nid]
            if status == 'live':
                changed = [t.split('.')[1] for t in SUBST.findall(str(n.get('prompt', ''))) if t.startswith('A.') and effective.get(t.split('.')[1]) != old_inputs.get(t.split('.')[1])]
                if changed:
                    cause = 'arg changed: ' + ', '.join(sorted(set(changed)))
        elif record and record['mode'] == 'prefix':
            status, cause = 'prefix', 'unchanged runtime call prefix'
        elif record and record['mode'] == 'memo':
            status, cause = 'memo if the live read matches', 'same inputs and replayed ancestors; branch reading still required'
        elif record and record['mode'] == 'ledger':
            status, cause = 'ledger', 'once-only result restored; effect will not execute'
        else:
            status = 'live'
            if nid in (public_args.get('rejudge') or {}):
                cause = 'rejudge'
            elif n.get('fresh'):
                cause = 'fresh'
            elif not record:
                cause = 'not reached in the prior-result render (' + str(rendered.get('outcome')) + ')' if nid not in rendered.get('results', {}) else 'node has no scalar replay declaration'
            else:
                live = [d for d in after_ids(n) if d in records and records[d]['mode'] == 'live']
                changed = []
                for tok in SUBST.findall(str(n.get('prompt', ''))):
                    if tok == 'A':
                        changed.extend(k for k in set(effective) | set(old_inputs) if effective.get(k) != old_inputs.get(k))
                    elif tok.startswith('A.'):
                        key = tok.split('.')[1]
                        if effective.get(key) != old_inputs.get(key):
                            changed.append(key)
                cause = ('live ancestor ' + ', '.join(live) if live else 'arg changed: ' + ', '.join(sorted(set(changed))) if changed else 'no matching verified memo/prefix entry')
        entries = [e for e in replay.get('_prefix', []) if e.get('label') == nid or str(e.get('label', '')).startswith(nid + ':')]
        if not entries:
            entries = [e for e in replay.get('_memo', {}).values() if e.get('node', e.get('payload', {}).get('id')) == nid]
        cost = {}
        for metric in ('minutes', 'tokens'):
            values = [(e.get('cost') or {}).get(metric) for e in entries]
            cost[metric] = sum(values) if values and all(isinstance(value, (int, float)) for value in values) else None
        rows.append(dict(node=nid, status=status, cause=cause, minutes=cost.get('minutes'), tokens=cost.get('tokens')))
    opt_ins = {'lane', 'pushes', 'repository', 'branch', 'replay', 'fresh'}
    if rows and any(opt_ins.intersection(node) for node in ir['nodes']):
        import copy
        serial = copy.deepcopy(ir)
        for node in serial['nodes']:
            for key in opt_ins:
                node.pop(key, None)
        prior = copy.deepcopy(serial)
        if 'argDefaults' in source:
            prior['argDefaults'] = source['argDefaults']
        old_calls = render(prior, old_inputs, {})['calls']
        new_calls = render(serial, public_args, {})['calls']
        prefix_open, serial_modes = True, {}
        for index, call in enumerate(new_calls):
            same = prefix_open and index < len(old_calls) and call == old_calls[index]
            prefix_open = bool(same)
            label = call['opts'].get('label', '')
            owners = [n['id'] for n in ir['nodes'] if label == n['id'] or label.startswith(n['id'] + ':')]
            if owners:
                nid = max(owners, key=len)
                serial_modes[nid] = 'live' if not same or serial_modes.get(nid) == 'live' else 'prefix'
        for row in rows:
            row['serialStatus'] = serial_modes.get(row['node'], 'not reached')
        reached_actual = {n['id'] for n in ir['nodes'] if any(call['opts'].get('label') == n['id'] or call['opts'].get('label', '').startswith(n['id'] + ':')
                                                            for call in rendered_output.get('calls', []))}
        live = [row for row in rows if row['status'] == 'live' and row['node'] in reached_actual]
        serial_live = [row for row in rows if row['serialStatus'] == 'live']
        def totals(selected):
            return dict(nodes=len(selected), knownMinutes=round(sum(row['minutes'] for row in selected if isinstance(row['minutes'], (int, float))), 6),
                        unknownMinutes=sum(row['minutes'] is None for row in selected))
        actual, without = totals(live), totals(serial_live)
        rows[0]['comparison'] = dict(optIns=actual, serial=without,
                                     assumption='same current graph, recorded prior inputs and fixed recorded node outputs, with lane/push/replay/fresh/branch opt-ins removed in both renders')
        if actual['nodes'] > without['nodes'] or actual['knownMinutes'] > without['knownMinutes']:
            rows[0]['warning'] = (f"opt-ins re-run more work than the serial counterfactual: {actual['nodes']} vs {without['nodes']} live nodes; "
                                  f"{actual['knownMinutes']} vs {without['knownMinutes']} known recorded-node minutes "
                                  f"({actual['unknownMinutes']} vs {without['unknownMinutes']} nodes have unknown minutes). "
                                  'Memo predictions still require fresh branch matches; this comparison assumes the same current graph with recorded prior inputs.')
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("graph", nargs="?", default="WORK.md", help="path to WORK.md (or any file with a graph-ir block)")
    ap.add_argument("-o", "--out", help="path to write the compiled .graph.js")
    ap.add_argument('--replay-state', help='embed harness-verified _memo/_prefix JSON into immutable compiled source')
    ap.add_argument("--args", help="embed non-underscore args from JSON; none explicitly removes embedded args")
    ap.add_argument("--check", action="store_true", help="validate and measure the compiled script")
    ap.add_argument('--plan', action='store_true', help='render a deterministic rerun plan using verified prior results, without agents')
    ap.add_argument('--resume', help='source Workflow run id for --plan')
    ap.add_argument('--resume-artifact-sha256', help='exact immutable source attempt for --plan (Workflow resumes retain their run id)')
    ap.add_argument('--projects', help='runtime projects directory for journal/transcript provenance')
    ap.add_argument('--packet-edits', help='with --check, measure anchored packet edit proposals from a JSON array without writing files')
    ap.add_argument("--max-script-bytes", type=int, default=WORKFLOW_SCRIPT_LIMIT,
                    help="Workflow launch limit in UTF-8 bytes (default: 524288)")
    ap.add_argument("--script-headroom-bytes", type=int, default=SCRIPT_HEADROOM_MARGIN,
                    help="warn below this much script headroom (default: 16384)")
    ap.add_argument("--check-script", help="also measure the exact compiled file about to launch")
    ap.add_argument("--contracts", help="contracts directory")
    ap.add_argument("--runs-dir", default=RUNS_DIR,
                    help="recorded-runs directory imports resolve against")
    ap.add_argument("--decisions", default=os.path.join(".claude", "fluxpoint", "decisions.jsonl"),
                    help="decision.py's store, which imports also resolve against")
    ap.add_argument("--gates-root", default=".",
                    help=f"directory holding {GATES}, which prove: tiers resolve against")
    args = ap.parse_args()
    if args.plan and (not args.resume or args.out or args.check or args.args in (None, 'none')):
        ap.error('--plan requires --resume RUN and --args FILE, and cannot emit a script')
    if args.max_script_bytes < 1 or args.script_headroom_bytes < 0:
        ap.error("script limit must be positive and headroom margin nonnegative")
    if args.packet_edits and (not args.check or args.out or args.check_script):
        ap.error('--packet-edits requires --check and cannot emit or certify a launch script')

    here = os.path.dirname(os.path.abspath(__file__))
    shipped_dir = os.path.join(os.path.dirname(here), "contracts")
    sys.path.insert(0, here)
    import specification as spec_mod

    projection = None
    embedded_args = None
    replay_state = None
    try:
        if args.replay_state:
            with open(args.replay_state, encoding='utf-8') as fh:
                replay_state = json.load(fh, object_pairs_hook=spec_mod.unique_keys)
            if not isinstance(replay_state, dict) or set(replay_state) - {'_memo', '_prefix', '_capture', '_ledgerCalls'}:
                raise ValueError('--replay-state must contain only harness replay fields')
            _sibling('replay_memo').verify_capture_state(args.gates_root, replay_state, compiler_version(), args.projects)
        if args.args and args.args != "none":
            with open(args.args, encoding="utf-8") as fh:
                embedded_args = json.load(fh, object_pairs_hook=spec_mod.unique_keys)
            if not isinstance(embedded_args, dict) or any(key.startswith("_") for key in embedded_args):
                raise ValueError("--args must be an object with only non-underscore keys")
            # Reject NaN/Infinity, which JSON.parse/Workflow cannot represent.
            json.dumps(embedded_args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if args.out and os.path.isfile(args.out) and args.args is None:
            with open(args.out, encoding="utf-8") as fh:
                if re.search(r"^const ARGS = ", fh.read(), re.MULTILINE):
                    raise ValueError("embedded args would be dropped: pass --args FILE, or --args none for an explicit fresh launch")
        with open(args.graph, encoding="utf-8") as fh:
            text = fh.read()
        # The graph file's own header says which packet and which contracts
        # it was written against. Ignoring it compiled a repo-local contract
        # set as a page of false findings, and bound one campaign's nodes to
        # whichever packet another campaign had locked last.
        header = spec_mod.headers(text)
        if args.packet_edits:
            with open(args.packet_edits, encoding='utf-8') as fh:
                edits = json.load(fh, object_pairs_hook=spec_mod.unique_keys)
            graph_rel = os.path.relpath(os.path.abspath(args.graph), os.path.abspath(args.gates_root)).replace(os.sep, '/')
            projection = spec_mod.project(args.gates_root, edits, spec=header.get('SPEC'), graph=graph_rel)
            text = spec_mod.file_snapshot(args.gates_root, args.graph, projection[2]).decode('utf-8')
            projected_header = spec_mod.headers(text)
            if (spec_mod.packet_paths(args.gates_root, projected_header.get('SPEC'))[0].resolve()
                    != spec_mod.packet_paths(args.gates_root, header.get('SPEC'))[0].resolve()):
                raise ValueError('packetEdits cannot redirect the graph to a different SPEC packet')
            header = projected_header
        ir = extract_ir(text)
        contracts, contracts_desc = resolve_contracts(
            shipped_dir, header.get("CONTRACTS"), args.contracts, args.gates_root,
            snapshots=projection[2] if projection else None)
    except (OSError, GraphError, ValueError, TypeError) as e:
        print(f"graph-compile: {e}", file=sys.stderr)
        return 1

    if not contracts:
        print(f"graph-compile: no contracts found in {args.contracts or shipped_dir}",
              file=sys.stderr)
        return 1

    if embedded_args is not None:
        for key, value in (ir.get('argDefaults') or {}).items():
            if key in embedded_args and embedded_args[key] != value:
                print(f"graph-compile: warning — argDefault {key} differs from embedded value; embedded value controls this launch", file=sys.stderr)
        embedded_args = dict({key: value for key, value in (ir.get('argDefaults') or {}).items() if not key.startswith('_')}, **embedded_args)
    agents = load_agents(args.gates_root)
    gates = load_gates(args.gates_root)
    findings = validate(ir, contracts, gates, agents, embedded_args=embedded_args, repository_root=args.gates_root)
    if not findings:
        findings.extend(prose_pin_findings(text, ir))
    if not findings:
        findings.extend(probe_findings(ir, embedded_args))
    specification = None
    spec_path = header.get("SPEC")
    if not findings and (spec_path or spec_mod.required(args.gates_root)
                         or any(n.get("mutates") or n.get("irreversible") for n in ir["nodes"])):
        try:
            packet_file, _ = spec_mod.packet_paths(args.gates_root, spec_path)
            if projection is None:
                packet, identity = spec_mod.load(args.gates_root, spec=spec_path)
            else:
                packet, identity = projection[:2]
            specification = {"packet": packet, "identity": identity,
                             "path": os.path.relpath(packet_file, args.gates_root).replace(os.sep, "/")}
            if ir.get('specificationContext') == 'reference':
                specification['projectRoot'] = git_prefix(args.gates_root).rstrip('/') or '.'
            findings = validate(ir, contracts, gates, agents, specification, embedded_args, repository_root=args.gates_root)
        except (OSError, ValueError, TypeError) as e:
            print(f"graph-compile: spec required before implementation: {e}", file=sys.stderr)
            return 1

    if findings:
        print(f"graph-compile: IR rejected (contracts: {contracts_desc})\n", file=sys.stderr)
        for f in findings:
            print(f"  - {f}", file=sys.stderr)
        return 1

    if projection is not None:
        import hashlib
        identity_sha = hashlib.sha256(json.dumps(projection[1], sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
        print(f"graph-compile: projection only — current packet {projection[3]['sha256']}; "
              f"projected packet {projection[1]['sha256']}; projected identity {identity_sha}; no packet or lock written")
        contract_edits = sorted(rel for rel in projection[2] if rel.endswith('.schema.json'))
        if contract_edits:
            print('graph-compile: projected contracts: ' + ', '.join(contract_edits))
        try:
            spec_mod.load(args.gates_root, spec=spec_path)
        except (OSError, ValueError, TypeError) as exc:
            print(f'graph-compile: projection source is unlocked or stale: {exc}; this measurement cannot launch', file=sys.stderr)

    planned = plan_node_count(ir)
    # Warnings inform, never block: these shapes are legal and occasionally
    # deliberate, but they will usually disappoint whoever reads the result.
    if args.check and any(worktree_base_node(n) for n in ir.get('nodes', [])):
        worktree_settings = _sibling('worktree_settings')
        print('graph-compile: ' + worktree_settings.describe(worktree_settings.report(args.gates_root)))
    for w in warnings(ir, agents, specification, gates) + recorder_flag_warnings(text, ir):
        print(f"graph-compile: warning — {w}", file=sys.stderr)
    if _sibling("evidence_table").locate(text)[0] is None:
        print("graph-compile: warning — graph has no recognized Evidence table with a separator; "
              "record-run will retain the artifact but exit 3 unless --evidence names a file "
              "with | When (UTC) | Source | Outcome | Claim | Proof | and a separator",
              file=sys.stderr)

    # Resolved for --check too: a missing decision should fail preflight,
    # not the emission the preflight was supposed to clear.
    resolved, rfindings = resolve_imports(ir, contracts, args.runs_dir, args.decisions)
    if rfindings:
        print("graph-compile: imports unresolved\n", file=sys.stderr)
        for f in rfindings:
            print(f"  - {f}", file=sys.stderr)
        return 1

    if args.plan:
        try:
            rows = rerun_plan(ir, contracts, embedded_args, args.gates_root, args.resume,
                              specification, args.projects, resolved, args.resume_artifact_sha256,
                              graph=args.graph)
        except (OSError, ValueError, TypeError) as exc:
            print('graph-compile: resume plan refused: ' + str(exc), file=sys.stderr)
            return 1
        print('Rerun plan (no agents; branch memo hits remain conditional on a fresh live reading):')
        for row in rows:
            if row.get('warning'):
                print('Plan warning: ' + row['warning'])
            minutes = 'unknown' if row['minutes'] is None else str(row['minutes'])
            tokens = 'unknown' if row['tokens'] is None else str(row['tokens'])
            serial_note = '; serial counterfactual=' + row['serialStatus'] if 'serialStatus' in row else ''
            print(f"{row['node']}: {row['status']} — {row['cause']}; recorded minutes={minutes}, tokens={tokens}{serial_note}")
        if rows and rows[0].get('comparison'):
            comparison = rows[0]['comparison']
            print('Serial comparison (known recorded-node minutes; unknown costs remain unknown): ' + json.dumps(comparison, sort_keys=True))
        return 0

    est = estimate_tokens(ir, contracts, specification, embedded_args)
    cap = (ir.get("budget") or {}).get("maxEstimatedTokens")
    context_line = ("; packet context " + ir.get("specificationContext", "inline") + " " + str(est["assumptions"]["specificationInputTokens"]) + " estimated input tokens/call") if specification else ""
    blind = unpriced_note(est)
    cost_line = (f"~{est['total']:,} estimated tokens"
                 + (f" of {cap:,} allowed" if cap is not None else "")
                 + f" ({est['cold']} cold prefill(s) of {est['calls']} call(s), "
                 f"prompt-cache TTL {est['ttl']}" + context_line
                 + (f"; {blind}" if blind else "") + ")")
    # maxNodes bounds calls and the cap bounds their price. Priced at the
    # dearest planned call, the node ceiling is what the run could spend
    # with nothing else to stop it, and until the compiled script enforced
    # the cap nothing else did.
    node_ceiling = (ir.get("budget") or {}).get("maxNodes")
    if isinstance(node_ceiling, int) and not isinstance(node_ceiling, bool):
        dearest = dearest_call(est)
        allowed = int(round(node_ceiling * dearest))
        if cap is None:
            cost_line += (f"; node ceiling: {node_ceiling} call(s) at the dearest planned call (~{int(round(dearest)):,}) "
                          f"allow ~{allowed:,} estimated tokens, and no budget.maxEstimatedTokens bounds them")
        elif allowed > cap:
            cost_line += (f"; node ceiling: {node_ceiling} call(s) at the dearest planned call (~{int(round(dearest)):,}) "
                          f"would allow ~{allowed:,} estimated tokens, so the run stops at the cap, which the compiled script enforces")
    # --check measures exactly the script compilation would write.
    try:
        graph_rel = os.path.relpath(os.path.abspath(args.graph),
                                    os.path.abspath(args.gates_root)).replace(os.sep, "/")
    except ValueError:  # another drive on Windows: not a file of this project
        graph_rel = "../"
    js = emit(ir, contracts, resolved, specification,
              graph_file=None if graph_rel.startswith("../") else graph_rel,
              project_prefix=git_prefix(args.gates_root), embedded_args=embedded_args, replay_state=replay_state)
    script_bytes = len(js.encode("utf-8"))
    headroom = args.max_script_bytes - script_bytes
    size_line = ("projected " if projection is not None else "") + f"script {script_bytes:,} bytes, headroom {headroom:,} of {args.max_script_bytes:,} bytes"
    if headroom < 0:
        print(f"graph-compile: script rejected — {size_line}; compact the packet/graph or raise --max-script-bytes only for a launcher that supports it", file=sys.stderr)
        return 1
    if headroom < args.script_headroom_bytes:
        print(f"graph-compile: warning — {size_line}; below {args.script_headroom_bytes:,}-byte margin", file=sys.stderr)
    if args.check_script:
        try:
            _sibling("plugin_identity").from_script(args.check_script)
            actual = os.path.getsize(args.check_script)
        except (OSError, ValueError) as e:
            print(f"graph-compile: launch script: {e}", file=sys.stderr)
            return 1
        if actual > args.max_script_bytes:
            print(f"graph-compile: launch script rejected — {args.check_script}: {actual:,} bytes exceeds {args.max_script_bytes:,}", file=sys.stderr)
            return 1
        print(f"graph-compile: launch script {actual:,} bytes, headroom {args.max_script_bytes - actual:,}")
    if args.check:
        imported = (f", {len(resolved)} imported decision(s) resolved"
                    if resolved else "")
        # Which inputs the verdict was reached against, said on the line
        # itself: findings against the wrong contract set used to read as
        # defects in the IR, with nothing naming the directory used.
        packet_note = (f"packet {specification['path']} "
                       f"{specification['identity']['sha256'][:12]}"
                       if specification else "no packet")
        print(f"graph-compile: IR valid — {len(ir['nodes'])} node(s), "
              f"{planned} planned agent call(s), budget.maxNodes="
              f"{(ir.get('budget') or {}).get('maxNodes')}, {cost_line}{imported}; "
              f"contracts: {contracts_desc}; {packet_note}; {size_line}; {launch_requirements_note(ir)}")
        return 0

    if args.out:
        if embedded_args is not None:
            try:
                archive_compiled(args.gates_root, embedded_args, js)
            except (OSError, ValueError) as exc:
                print(f"graph-compile: source archive refused: {exc}", file=sys.stderr)
                return 1
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(js)
        print(f"graph-compile: wrote {args.out} — {len(ir['nodes'])} node(s), "
              f"{planned} planned agent call(s), {cost_line}; {size_line}; {launch_requirements_note(ir)}")
    else:
        # Pin the newline on this path too. `--out` above opens with
        # newline="\n"; stdout is a TextIOWrapper with newline=None, which
        # translates every \n to os.linesep on write -- so on Windows the same
        # compiler emitted LF through one path and CRLF through the other.
        # PYTHONIOENCODING, which py.sh already exports, pins the ENCODING and
        # says nothing about line endings; they are separate translations.
        # The Workflow tool refuses a script carrying CR ("contains control
        # characters that would be hidden in the approval dialog"), naming
        # neither CRLF nor the compiler, so the failure lands far from here.
        try:
            sys.stdout.reconfigure(newline="\n")
            sys.stdout.write(js)
        except (AttributeError, ValueError):
            # Detached or replaced stdout: write the bytes we mean instead.
            sys.stdout.flush()
            sys.stdout.buffer.write(js.encode("utf-8"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
