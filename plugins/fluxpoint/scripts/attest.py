#!/usr/bin/env python3
"""Execution attestation: exit codes minted by a hook, not typed by an agent.

The compiler's flagship ordering invariant — an independent node re-derives
the verdict, and its `haltWhen` guards the irreversible effect ordered after
it — is sound in structure and hollow in fidelity. The gate node *runs*
`scripts/harness.sh` and then *writes* `{"exit": 0}` into HarnessCheckV1 by
hand. The integer that stands between a campaign and an unrepeatable chain
write is a transcription, and `record-run.py` treats it as derived truth.

So the exit code gets recorded where it actually happens. A PostToolUse hook
on the Bash tool sees the command and the runtime's own `tool_response`, and
when the command is one this repo declared a gate, appends a row here. The
agent never touches the number.

  attest.py --record          append a row from a hook payload on stdin
  attest.py --list            what has been attested, for humans
  attest.py --verify          cross-check a run summary on stdin against the log
  attest.py --run GATE        run a declared gate and attest its exit itself
  attest.py --await TOKEN     wait, in bounded slices, for a --run to finish
  attest.py --cancel TOKEN    terminate a run and its command process tree
  attest.py --ci --pr N       attest the forge's own commit statuses on PR N's head
                              (or --ref BRANCH; --sha names a commit the caller chose)
  attest.py --stamp           a launch stamp ({since, nonce}) for args._launch

Three witnesses mint rows, and each row names its own: `hook` (the Bash
PostToolUse payload), `wrapper` (--run, which executes the command the
manifest declares for a gate name — the agent names a gate, never a
command — so a gate longer than one tool call can be started in the
background and awaited under the 600 s cap, and a red exit the hook never
sees is recorded too), and `forge` (--ci, which asks the forge for the
statuses on a commit, the least forgeable evidence a merge rests on,
because the agent produces none of it).

A wrapper gate starts under bash. On Windows that is Git Bash: FPL_BASH,
which py.sh exports, then CLAUDE_CODE_GIT_BASH_PATH, a bash.exe in a PATH
directory, the prefix `git --exec-path` reports, and the usual install
directories. WSL's launcher in System32 is never used, nothing is found by
a relative path, and with no Git Bash --run refuses with NO-GIT-BASH before
the gate starts. Before the declared command is handed over, the wrapper
has the shell print one word. A shell that cannot is a shell fault: the
declared command is not started, and the row carries `fault: shell` and a
null exit. Such a row is no verdict and no red, and `--rerun-fault` on it
runs the gate again. Inside a fault rerun pair a leg whose shell cannot is
a leg that did not pass, and the pair is filed red. A gate that did start
is judged by its exit, 127 from a missing program included.

Dormant by design: a repo with no `.fluxpoint-gates.json` attests nothing
and says nothing, exactly like the DoD gate in a repo with no harness.

Three limits, stated rather than papered over. The hook only sees executions
that go through the Bash tool, so a gate run some other way produces no row
— which is why an unattested claim is reported UNATTESTED and never as a
failure; treating absence as guilt would make this a false-red generator on
the first executor that does not route through the hook. And the log records
what a command exited with, not whether the command was worth running: a
declared gate that is itself weakened is `fpl_harness_modified`'s problem
and the proof-guard ratchet's, not this file's.

Claude Code uses PostToolUseFailure for a failed Bash call; hooks.json routes
that event to this reader too. Its error field reports "Command failed with
exit code N". Codex supplies a completed-shell header for either outcome.
An UNATTESTED claim carries no information about whether the gate passed.
Unreadable exits remain unattested. Compiled prove nodes use the managed
wrapper so every pending, failed and completed execution is retained.

What this is not: a boundary against an agent that sets out to forge. The
log is a file in the working tree, and an agent with a shell can append a
row to it as easily as run a gate. The witness binds an honest execution to
the exit the runtime reported, and makes a transcribed, stale, borrowed or
laundered exit visible — the shapes a lazy or mistaken executor produces.
The command matcher below is therefore strict and fails closed (a command
it cannot place is UNATTESTED, never a pass), but it does not model every
corner of bash. Evidence that must hold against a deliberate forger is the
forge's own: prove:ci.
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import math
import ntpath
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import background as bg
import forge_evidence as forge
import fault_policy
import plugin_identity
PRODUCER = plugin_identity.current()
import process_tree

GATES = ".fluxpoint-gates.json"
ATTEST = os.path.join(".claude", "fluxpoint", "attest.jsonl")
BACKGROUND = os.path.join(".claude", "fluxpoint", "attest-bg")
GATE_MANIFEST_FIELDS = {"version", "gates", "ci", "deployed", "reference", "faults"}
CI_FIELDS = {"forge", "repository", "contexts", "witness", "covers", "packetSha"}
CI_FORGES = {"github"}
IDENT = re.compile(r"^[a-z][a-z0-9-]*$")
# One foreground tool call is killed at 600 s; --await returns before that
# with a verdict or a "still running", never mid-kill.
AWAIT_DEFAULT = bg.AWAIT_DEFAULT


def path_for(root):
    return os.path.join(root, ATTEST)


def gates_path(root):
    return os.path.join(root, GATES)


def _api():
    # importlib-based test loaders need not install the module in sys.modules.
    import types
    return sys.modules.get(__name__) or types.SimpleNamespace(**globals())


# `FPL_ATTEST_NONCE=<token> <gate>`: how a graph node names the run it is
# executing for. One assignment, at the front (after an optional `cd`), and
# a token of plain characters, so it cannot smuggle a second command in.
NONCE_RE = re.compile(r"FPL_ATTEST_NONCE=([A-Za-z0-9_-]{1,64})[ \t]+(?=\S)")
# ONE leading `cd <dir> &&` (or `;`); the directory is captured for the
# provenance of which tree the gate ran in.
# The operand is a plain path: quoted without expansion characters, or bare
# with no shell metacharacter at all. `cd . # && gate` runs only the cd —
# bash reads the rest as a comment — and a looser operand matched it as the
# gate, exit 0 and all.
# Inside double quotes a backslash is literal before an ordinary character
# (a Windows path) but escapes `"`, `$`, a backtick or itself; those are
# refused, so the quote this pattern sees closing is the one bash closes.
CD_RE = re.compile(r"""cd[ \t]+('[^']*'|"(?:[^"$`\\]|\\[^"$`\\])*"|[^\s;&|<>#$`'"()\\]+)[ \t]*(?:&&|;)[ \t]*(?=\S)""")
# Whitespace bash does not split on (NBSP, VT, FF, \x1c-\x1f, U+2003, ...) or
# that ends a command (a line break). str.split() splits on all of it, so
# `FPL_ATTEST_NONCE=n1<NBSP>gate` — to bash one assignment that runs nothing
# and exits 0 — read as the nonce and then the gate.
FOREIGN_SPACE = re.compile(r"[^\S \t]")


def _collapse(cmd):
    """Runs of spaces and tabs become one space — but only in a command of
    plain words, where that is exactly bash's word splitting. A command
    carrying any quoting or expansion is kept as written (ends trimmed):
    collapsing inside quotes let `--test-name-pattern="slow  test"` (two
    spaces, a filter matching nothing) equal the declared `"slow test"`, and
    `$(...)`, `${...}` and backticks nest quotes a simple scanner misreads."""
    raw = str(cmd or "")
    if re.search(r"[\"'`$\\]", raw):
        return raw.strip(" \t")
    s, out, q, gap, i = raw, [], None, False, 0
    while i < len(s):
        c = s[i]
        if q is None and c in " \t":
            gap, i = True, i + 1
            continue
        if gap and out:
            out.append(" ")
        gap = False
        if c == "\\" and q != "'" and i + 1 < len(s):
            out.append(s[i:i + 2])
            i += 2
            continue
        if q is None and c in "'\"":
            q = c
        elif c == q:
            q = None
        out.append(c)
        i += 1
    return "".join(out)


def _front(cmd):
    """(nonce, cd_dir, rest) of a command line's permitted prefix.

    The nonce may sit before or after the one leading `cd`: the compiled
    preamble tells a node to prefix the declared command, and a declared
    command may itself start with `cd backend &&` — the instructed form is
    then `FPL_ATTEST_NONCE=n cd backend && gate`, which used to keep its cd
    and match nothing. One nonce and one cd, never a chain of either.
    """
    # The prefix patterns take any run of spaces and tabs between their own
    # tokens; only the gate that follows is collapsed, so a quoted cd
    # operand does not keep the rest of the line from its plain-word form.
    s = str(cmd or "").strip(" \t")
    nonce = cd = ""
    m = NONCE_RE.match(s)
    if m:
        nonce, s = m.group(1), s[m.end():]
    m = CD_RE.match(s)
    if m:
        cd, s = m.group(1), s[m.end():]
    if not nonce:
        m = NONCE_RE.match(s)
        if m:
            nonce, s = m.group(1), s[m.end():]
    return nonce, cd, _collapse(s)


def nonce_of(cmd):
    """The run nonce a command line carries, or ''."""
    return _front(cmd)[0]


def normalize(cmd):
    """Canonical form of a command line, for comparison against a manifest.

    Whitespace between plain words is collapsed and a leading `./` is
    dropped (gate_for() also takes `bash <script>` for a declared bare
    `<script>`), so
    `bash scripts/harness.sh  --full` and `./scripts/harness.sh --full` are
    the same declared gate.

    A single leading `cd <dir> &&` or `cd <dir>;` is also dropped. That one is
    safe for the same reason the others are not: `cd` runs FIRST and the gate
    runs LAST, so the status the shell reports is still the gate's. Refusing it
    was not strictness, it was a hole — a green run went unwitnessed while
    looking witnessed, which is the precise failure this module exists to
    prevent, and it cost four real runs before anyone noticed. Only one `cd`,
    and only at the front: `cd a && cd b && gate` is a shape nobody needs and
    every extra allowance is somewhere for an exit code to hide.

    Nothing else is stripped, and that is the load-bearing part. A pipeline,
    a redirect, a trailing `|| true`, or ANY command after the gate changes the
    exit code the runtime reports, so none of them may borrow a gate's name:
    they simply do not match, and an unmatched command is attested as nothing
    at all.
    """
    # ONE prefix, never a chain: the match is non-greedy and applied once, so
    # `cd a && cd b && gate` still fails to match — the remainder is not the
    # declared command. An explicit multi-cd check would be dead weight AND
    # wrong, refusing a gate that legitimately starts with `cd` itself.
    # The run's nonce rides in as an environment assignment, which changes
    # nothing about the exit the shell reports. It is read by nonce_of(),
    # never matched as part of the gate.
    s = _front(cmd)[2]
    if s.startswith("./"):
        s = s[2:]
    if s.startswith("bash ./"):  # the same file either way, under the same bash
        s = "bash " + s[len("bash ./"):]
    return s


def _unbash(n):
    """A normalized command run as `bash <script>`, without the interpreter,
    or None. See gate_for() for the one direction this is allowed in."""
    if not n.startswith("bash "):
        return None
    s = n[len("bash "):].lstrip(" \t")
    return s[2:] if s.startswith("./") else s


EXIT_RE = re.compile(r"\A\s*(?:Error: Exit code|Command failed with exit code) (-?\d+)")
# Codex hands every completed Bash call to the hook as one string: a header
# of `Wall time: …` and `Process exited with code N` (the classic shell tool
# writes `Exit code: N`), then `Output:` and the output itself.
CODEX_EXIT_RE = re.compile(r"^(?:Process exited with code|Exit code:) (-?\d+)\s*$", re.M)


def exit_of(resp):
    """The exit status a PostToolUse Bash payload reports, or None.

    `tool_response` has no `exit_code` field. Claude Code reports the status
    in the SHAPE of the value: a success arrives as an object carrying
    `stdout`/`stderr`/`interrupted`, and a failure arrives as a plain string
    beginning `Error: Exit code N`. Codex reports it in a header line of the
    one string it always sends, `Process exited with code N`, for passes and
    failures alike. Reading only for `exit_code` meant every
    gate run since gates shipped was recorded as unreadable, and the tests
    did not catch it because their fixtures invent the field.

    None means "not readable", never "passed". An interrupted command and an
    unrecognized error string (a denied permission, a blocked path) must stay
    UNATTESTED rather than be recorded as a pass — an attestation that
    guesses is worse than an absent one, because record-run.py trusts it.
    """
    if isinstance(resp, str):
        m = EXIT_RE.match(resp)
        if m:
            return int(m.group(1))
        # Codex's shape. Only the header is read — the lines before
        # `Output:`, and never more than a few — so a command that PRINTS a
        # line shaped like the header cannot mint its own exit.
        head = "\n".join(resp.split("\nOutput:", 1)[0].splitlines()[:6])
        m = CODEX_EXIT_RE.search(head)
        return int(m.group(1)) if m else None
    if not isinstance(resp, dict):
        return None
    # Honored first, so the fix survives the field actually arriving one day.
    if isinstance(resp.get("exit_code"), int):
        return resp["exit_code"]
    if resp.get("interrupted"):
        return None
    return 0 if "stdout" in resp else None


def sha(text):
    return hashlib.sha256(str(text).encode("utf-8", "replace")).hexdigest()


def load_gates(root):
    """Return (gates, findings). Missing manifest is dormant, not an error.

    A malformed manifest is a finding rather than an empty gate set: a
    manifest that silently parses to nothing disarms attestation while
    looking configured, which is the failure mode this whole plugin exists
    to refuse.
    """
    p = gates_path(root)
    if not os.path.exists(p):
        return {}, []
    try:
        with open(p, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        return {}, [f"{GATES} is not readable JSON ({e}) — attestation is DISARMED"]
    if not isinstance(doc, dict):
        return {}, [f"{GATES} must be an object"]
    f = [f"{GATES}: unknown field '{k}' — not part of the manifest"
         for k in sorted(set(doc) - GATE_MANIFEST_FIELDS)]
    if doc.get("version") != 1:
        f.append(f"{GATES}: version must be 1")
    f += _ci_problems(doc)
    gates = doc.get("gates")
    # A manifest whose only witness is the forge is a natural shape: an empty
    # `gates` beside a `ci` section declares exactly that.
    if not isinstance(gates, dict) or (not gates and not isinstance(doc.get("ci"), dict)):
        f.append(f"{GATES}: 'gates' must be a non-empty object of name -> command"
                 f" (or empty beside a top-level 'ci' section)")
        return {}, f
    out = Gates()
    out.dirs, out.cds = {}, {}
    for name, cmd in gates.items():
        if not IDENT.match(str(name)):
            f.append(f"{GATES}: gate name '{name}' must be lowercase kebab-case")
            continue
        if name == "ci":
            f.append(f"{GATES}: gate name 'ci' is reserved for the forge's commit "
                     f"statuses (prove:ci, attest.py --ci) since fluxpoint 1.43 — "
                     f"rename this gate (e.g. 'ci-local') and cite it as "
                     f"prove:ci-local; declare the forge under a top-level 'ci' section")
            continue
        if isinstance(cmd, str) and FOREIGN_SPACE.search(cmd):
            f.append(f"{GATES}.{name}: a gate is one command line of spaces and tabs — "
                     f"a line break ends a command and other whitespace is not a "
                     f"separator to bash, so the hook cannot witness it; use `&&`")
            continue
        if not isinstance(cmd, str) or not cmd.strip():
            f.append(f"{GATES}.{name}: command must be a non-empty string")
            continue
        out[name] = normalize(cmd)
        out.dirs[name] = _dir_parts(_front(cmd)[1])
        out.cds[name] = _front(cmd)[1]
    deployed, problems = _deployed(root, doc, out)
    out.deployed = deployed
    f += problems
    out.reference, out.faults, problems = fault_policy.policy(doc, out)
    f += [f"{GATES}: {problem}" for problem in problems]
    if out.faults and not _git(root, 'ls-files', '--error-unmatch', GATES):
        f.append(f'{GATES}: crash signatures must live in a tracked manifest')
    return ({} if f else out), f


def _deployed(root, doc, gates):
    """Validate explicit pip lanes; the suite must use the checked interpreter."""
    lanes = doc.get("deployed", {})
    if not isinstance(lanes, dict):
        return {}, [f"{GATES}: deployed must be an object"]
    findings = []
    for name, lane in lanes.items():
        label = f"{GATES}: deployed.{name}"
        if not isinstance(lane, dict) or set(lane) != {"pins", "python", "gate"} or not all(
                isinstance(v, str) and v.strip() for v in lane.values()):
            findings.append(f"{label}: needs exactly nonempty pins, python and gate strings")
            continue
        pins = os.path.realpath(os.path.join(root, lane["pins"]))
        if (os.path.isabs(lane["pins"]) or os.path.commonpath([os.path.realpath(root), pins])
                != os.path.realpath(root) or not os.path.isfile(pins)):
            findings.append(f"{label}: pins must name an existing file inside the repository")
        interpreter = os.path.abspath(os.path.join(root, lane["python"]))
        if not os.path.isfile(interpreter):
            findings.append(f"{label}: python interpreter does not exist: {lane['python']}")
        if lane["gate"] not in gates:
            findings.append(f"{label}: gate '{lane['gate']}' is not declared")
            continue
        try:
            command, _, _ = deployed_invocation(root, gates, lane['gate'])
            actual = command[0]
            if actual != interpreter:
                findings.append(f"{label}: gate must invoke the declared python directly; "
                                "otherwise the checked resolution would not be the tested one")
        except (ValueError, IndexError) as exc:
            findings.append(f"{label}: cannot parse direct Python invocation: {exc}")
    return lanes, findings


def load_deployed(root):
    gates, findings = load_gates(root)
    return {} if findings else getattr(gates, "deployed", {})


def deployed_invocation(tree, gates, gate):
    """One literal Python argv and its startup flags, shared by probe and suite."""
    import shlex
    lexer = shlex.shlex(gates[gate], posix=True, punctuation_chars=';&|<>()')
    lexer.whitespace_split = True
    lexer.commenters = ''
    argv = list(lexer)
    if not argv or any(re.fullmatch(r'[;&|<>()]+', token) or '$' in token or '`' in token
                       for token in argv):
        raise ValueError('deployed gates accept one command without shell operators or expansions')
    cwd = os.path.abspath(_resolve(tree, getattr(gates, 'cds', {}).get(gate, '')))
    argv[0] = os.path.abspath(os.path.join(cwd, argv[0]))
    flags, i = [], 1
    while i < len(argv) and argv[i].startswith('-') and argv[i] not in ('-', '-m', '-c'):
        token = argv[i]
        if token.startswith(('-m', '-c')) or token in ('-h', '-V', '--help', '--version'):
            raise ValueError('use a separate -m/-c operand or a script, not an interpreter information flag')
        flags.append(token)
        if token in ('-W', '-X', '--check-hash-based-pycs'):
            i += 1
            if i >= len(argv):
                raise ValueError(f'{token} needs an argument')
            flags.append(argv[i])
        i += 1
    if i >= len(argv) or argv[i] == '-':
        raise ValueError('deployed gates require a module, script or -c suite')
    if argv[i] in ('-m', '-c') and i + 1 >= len(argv):
        raise ValueError(f'{argv[i]} needs an argument')
    return argv, cwd, flags


def deployed_lane_sha(gates, gate):
    lanes = {name: lane for name, lane in getattr(gates, 'deployed', {}).items()
             if lane['gate'] == gate}
    return sha(json.dumps(lanes, sort_keys=True, separators=(',', ':')))


def deployed_resolution(root, tree, gate, gates=None):
    """Compare exact pins under the lane's interpreter before executing its suite."""
    import subprocess
    if gates is None:
        gates, problems = load_gates(root)
        if problems:
            return {}, {}, problems
    lanes = {name: lane for name, lane in getattr(gates, 'deployed', {}).items() if lane["gate"] == gate}
    hashes, versions, findings = {}, {}, []
    for name, lane in lanes.items():
        path = os.path.join(tree, lane["pins"])
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
            hashes[name] = hashlib.sha256(raw).hexdigest()
            pins = {}
            for line in raw.decode("utf-8").splitlines():
                line = re.split(r"\s+#", line, maxsplit=1)[0].strip()
                if not line or line.startswith("#"):
                    continue
                match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9_.-]*)(?:\[[A-Za-z0-9_,.-]+\])?==([^\s;*]+)", line)
                if not match:
                    raise ValueError(f"unsupported pin {line!r}; deployed lanes require exact package==version lines")
                package, version = match.groups()
                key = re.sub(r"[-_.]+", "-", package).lower()
                if key in pins and pins[key] != version:
                    raise ValueError(f"conflicting pins for {package}")
                pins[key] = version
            if not pins:
                raise ValueError("pins file contains no exact package==version lines")
            probe = ("import importlib.metadata as m,json,sys\n"
                     "v={}\n"
                     "for p in json.loads(sys.argv[1]):\n"
                     " try: v[p]=m.version(p)\n"
                     " except m.PackageNotFoundError: v[p]=None\n"
                     "print(json.dumps(v))\n")
            interpreter = os.path.abspath(os.path.join(tree, lane["python"]))
            command, cwd, flags = deployed_invocation(tree, gates, gate)
            if command[0] != interpreter:
                raise ValueError('suite interpreter differs from the declared deployed interpreter in this tree')
            result = subprocess.run([interpreter, *flags, "-c", probe, json.dumps(list(pins))],
                                    cwd=cwd, capture_output=True, text=True, timeout=60)
            if result.returncode:
                raise ValueError(f"interpreter probe exited {result.returncode}: {result.stderr[-500:]}")
            versions[name] = actual = json.loads(result.stdout)
            for package, expected in pins.items():
                if actual.get(package) != expected:
                    findings.append(f"{name}: {package} {actual.get(package) or 'not installed'} != {expected}")
        except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as exc:
            findings.append(f"{name}: cannot verify deployed resolution: {exc}")
    return hashes, versions, findings


def _ci_problems(doc):
    """The guarded manifest is the only source of CI policy."""
    ci = doc.get("ci")
    return [] if ci is None else [GATES + ": " + p for p in forge.problems(ci, doc.get("gates"))]


def load_ci(root):
    """The manifest's `ci` section, or None. Findings are load_gates' job."""
    try:
        with open(gates_path(root), encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None
    ci = doc.get("ci") if isinstance(doc, dict) else None
    return ci if isinstance(ci, dict) and not _ci_problems(doc) else None


def declared_command(root, gate):
    """The command a gate name declares, exactly as the manifest writes it."""
    with open(gates_path(root), encoding="utf-8") as fh:
        return (json.load(fh).get("gates") or {}).get(gate)


def _dir_parts(d):
    """A `cd` target as path components, quotes and `.` dropped."""
    d = str(d or "").strip().strip("'\"").replace("\\", "/")
    return [x for x in d.split("/") if x not in ("", ".")]


class Gates(dict):
    """{name: normalized command}, with each gate's declared leading `cd`
    directory as components in `.dirs` and as written in `.cds`."""
    dirs = {}
    cds = {}


def _resolve(base, cd):
    """The directory a `cd` operand names, as bash reads it, from `base`.

    A quoted operand is taken literally — bash expands no `~` inside quotes,
    and expanding one here validated the real directory while bash ran in a
    literal `~` beside it. A bare `~` is the home directory. On Windows, Git
    Bash's `/c/...` is `c:/...`.
    """
    raw = str(cd or "").strip()
    if raw[:1] in ("'", '"') and len(raw) >= 2 and raw[-1] == raw[0]:
        target = raw[1:-1]
    else:
        target = os.path.expanduser(raw) if raw.startswith("~") else raw
    if os.name == "nt":
        m = re.match(r"^/([A-Za-z])(/.*)?$", target)
        if m:
            target = f"{m.group(1)}:{m.group(2) or '/'}"
    return target if os.path.isabs(target) else os.path.join(base, target)


def _place(d):
    """(repository, path inside it) for a directory, or None."""
    if not os.path.isdir(d):
        return None
    com = _common_dir(d)
    if not com:
        return None
    return (os.path.normcase(os.path.realpath(com)),
            _dir_parts(_git(d, "rev-parse", "--show-prefix") or ""))


def _is_place(target, expected, root):
    """`target` is the declared directory, or its twin in a linked worktree —
    and both are in the project's own repository. An exact path match used
    to pass before the repository was checked, so a gate declared as `cd
    /tmp/foreign/backend && ...` was attested against this project's HEAD."""
    pt, pe, pr = _place(target), _place(expected), _place(root)
    if not (pt and pe and pr) or pt[0] != pr[0] or pe[0] != pr[0]:
        return False
    return _same(target, expected) or pt == pe


def cd_in_project(root, command, cwd=None, declared_cd=""):
    """Whether bash ran the command where the gate is declared to run.

    gate_for() compares text, and text is not a place. The place the gate
    runs is the project root plus the declared `cd`; the place bash ran is
    the shell's directory (the payload's `cwd`) plus the invoked `cd`. They
    must be the same directory, or its twin in a linked worktree of this
    repository: `cd /tmp/foreign/backend`, and a relative `cd backend` from
    another checkout, are not the project's gate, whatever HEAD the project
    is at. A gate with no `cd` runs in the shell's directory, which must be
    the project's.

    A runtime may report the shell's directory after the command rather
    than before it. For a plain relative `cd` (no `..`) whose pre-command
    reading names no directory at all, the reported directory itself is
    where the cd landed, and is judged instead.
    """
    cd = _front(command)[1]
    raw = cd.strip()
    bare = raw[:1] not in ("'", '"')
    # Bash's other tilde forms (~+ is $PWD, ~- $OLDPWD, ~N the dir stack,
    # ~user another home) are not modeled: refused rather than guessed.
    if bare and raw.startswith("~") and not (raw == "~" or raw.startswith("~/")):
        return False
    # With CDPATH set, bash resolves a relative operand that does not start
    # with `.` or `/` through it, even over ./<dir>. Not modeled: refused.
    relative = raw and not (raw.lstrip("'\"").startswith(("/", ".", "~"))
                            or re.match(r"^['\"]?[A-Za-z]:[\\/]", raw))
    if relative and os.environ.get("CDPATH"):
        return False
    expected = _resolve(root, declared_cd) if declared_cd else root
    # A reported directory that no longer exists is not the project root:
    # judging it as one passed a gate run in a directory deleted since.
    if cwd and not os.path.isdir(cwd):
        return False
    base = cwd or root
    if not cd:
        # No cd: bash ran in the shell's directory, which must be the
        # project's own (or its twin in a linked worktree). `pytest -q` from
        # a subdirectory collects only that subtree, and another checkout
        # shares no commit with the project; --run's tree_for() holds the
        # wrapper to the same place.
        return _is_place(base, root, root)
    pre = _resolve(base, cd)
    if _is_place(pre, expected, root):
        return True
    parts = _dir_parts(cd)
    tail = _dir_parts(os.path.realpath(base).replace(os.sep, "/"))
    if (not os.path.isabs(_resolve("", cd)) and ".." not in parts and parts
            and not os.path.exists(pre) and tail[len(tail) - len(parts):] == parts):
        return _is_place(base, expected, root)
    return False


BASH_SHEBANG = re.compile(r"^#![ \t]*\S*/(?:env[ \t]+(?:-\S+[ \t]+)*)?bash(?:[ \t]|$)")


def _bash_script(root, cd, script):
    """Whether `script` (a declared gate's first word) is demonstrably a bash
    script: its shebang names bash. Running a /bin/sh script under bash is
    another interpreter, which can give another verdict."""
    base = _resolve(root, cd) if cd else root
    try:
        with open(os.path.join(base, script), "rb") as fh:
            first = fh.readline(200).decode("utf-8", "replace")
    except OSError:
        return False
    return bool(BASH_SHEBANG.match(first))


def gate_for(gates, command, root=None):
    """The declared gate this exact command is, or None.

    normalize() drops one leading `cd`, so `cd /abs/project && gate` still
    matches. But a gate whose DECLARATION starts with `cd backend &&` is
    identified by that directory too: `cd frontend && npm test` normalizes
    to the same `npm test`, runs against another component of the same
    commit, and must not be attested as the backend's gate. The invoked
    directory has to end with the declared one (`backend`, `./backend`,
    `/abs/checkout/backend` and a worktree's `wt/backend` all do).
    """
    # A line break ends a command: `cd .\nexit 0 && gate` exits 0 before
    # the gate runs, and collapsing whitespace used to read it as one
    # `cd` and then the gate.
    if FOREIGN_SPACE.search(str(command or "")):
        return None
    n = normalize(command)
    # `bash scripts/x.sh` is the declared `scripts/x.sh` run another way —
    # when the script is a bash script (its shebang names bash; `root`
    # locates it), and only in that direction. A gate DECLARED with `bash ` needs bash
    # (its shebang may say /bin/sh, dash here, where `[[` is "not found" and
    # the script can exit 0), so running the script bare is not that gate;
    # nor is `sh scripts/x.sh` any gate but one declared exactly so.
    alt = _unbash(n)
    for name, declared in gates.items():
        if declared != n and (alt is None or declared != alt
                              or declared.startswith(("bash ", "sh ", "zsh "))
                              or root is None
                              or not _bash_script(root, (getattr(gates, "cds", None) or {})
                                                  .get(name, ""), declared.split(" ", 1)[0])):
            continue
        want = (getattr(gates, "dirs", None) or {}).get(name) or []
        if want:
            got = _dir_parts(_front(command)[1])
            if len(got) < len(want) or got[len(got) - len(want):] != want:
                continue
        return name
    return None


def read(root):
    """Every attested execution, oldest first. A malformed line is fatal.

    Same discipline as the once-only ledger, for the same reason: skipping
    an unparseable row would silently shrink the set of executions known to
    have happened, and this file's whole job is to be the thing that cannot
    quietly lose one.
    """
    p = path_for(root)
    if not os.path.exists(p):
        return []
    out = []
    with open(p, encoding="utf-8") as fh:
        for i, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise SystemExit(f"attest: {p}:{i} is not valid JSON: {e}")
    return out


def head_sha(root):
    """Best-effort HEAD, so a row says which tree the gate judged."""
    try:
        import subprocess
        r = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001 - provenance detail, never worth failing over
        return ""


def content_oid(root, commit="HEAD"):
    if commit != "HEAD" and (not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        return ""
    return _git(root, "rev-parse", commit + "^{tree}")


def dirty_paths(root, harness=True):
    """Classify observed dirt, retaining the paths at execution time."""
    import subprocess
    import evidence_table
    try:
        p = subprocess.run(['git', '-C', root, 'status', '--porcelain=v1', '-z',
                            '--untracked-files=all', '--ignore-submodules=none'],
                           capture_output=True, timeout=10)
        top = subprocess.run(['git', '-C', root, 'rev-parse', '--show-toplevel'],
                             capture_output=True, text=True, timeout=10)
        if p.returncode or top.returncode:
            raise OSError('git status unavailable')
        result, entries, index = [], p.stdout.split(b'\0'), 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if not entry:
                continue
            state, raw_path = entry[:2], entry[3:]
            path = os.fsdecode(raw_path)
            kind = 'content'
            if state == b'??' and (path.startswith('.claude/workflows/') or
                    (path.startswith('.claude/fluxpoint/') and path.split('/')[2] in ('attest.jsonl', 'attest-bg'))):
                kind = 'harness'
            elif harness and not any(ch in state for ch in b'RCD?'):
                baseline = subprocess.run(['git', '-C', root, 'show', 'HEAD:' + path], capture_output=True, timeout=10)
                current_path = os.path.join(top.stdout.strip(), path)
                try:
                    before = baseline.stdout.decode('utf-8')
                    with open(current_path, encoding='utf-8', newline='') as handle:
                        after = handle.read()
                    graph = (os.path.basename(path) in ('WORK.md', 'LOOP.md') or
                             bool(re.search(r'^ {0,3}```(?:json\s+graph-ir|graph-ir)', before, re.M)))
                    in_root = os.path.commonpath([os.path.realpath(root), os.path.realpath(current_path)]) == os.path.realpath(root)
                    if baseline.returncode == 0 and in_root and graph and evidence_table.harness_only_change(before, after):
                        kind = 'harness'
                except (OSError, UnicodeError):
                    pass
            result.append({'path': path, 'kind': kind, 'root': os.path.realpath(root)})
            # Porcelain -z adds the original name after a rename/copy. Both
            # paths are content, never separately interpreted as metadata.
            if any(ch in state for ch in b'RC') and index < len(entries):
                result.append({'path': os.fsdecode(entries[index]), 'kind': 'content', 'root': os.path.realpath(root)})
                index += 1
        return result
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return [{'path': '<git status unavailable>', 'kind': 'content', 'root': os.path.realpath(root)}]


def dirty(root):
    return any(item['kind'] == 'content' for item in dirty_paths(root))


def _execution_dirt(root, tree, reference=False):
    # The manifest is independently bound by its byte hash. Unrelated edits
    # in the coordinator checkout do not change a linked gate's execution.
    return dirty_paths(tree, harness=os.path.realpath(tree) == os.path.realpath(root))


def _merge_dirt(*snapshots):
    found = {}
    for item in (p for snapshot in snapshots for p in snapshot):
        key = item['root'], item['path']
        if key not in found or item['kind'] == 'content':
            found[key] = item
    return list(found.values())


def _hook_tree(root, payload, command):
    cd = _front(command)[1].strip().strip("'\"")
    base = str(payload.get("cwd") or root)
    return os.path.join(base, os.path.expanduser(cd)) if cd else base


def _tree_sha(root, payload, command):
    """HEAD of the tree a hook-witnessed gate ran in: the session's cwd, then
    the command's one leading `cd`. Provenance only — headSha, the project's
    HEAD, is what a citation is bound to, for every witness alike."""
    cd = _front(command)[1].strip().strip("'\"")
    base = str(payload.get("cwd") or root)
    tree = os.path.join(base, os.path.expanduser(cd)) if cd else base
    return head_sha(tree) if os.path.isdir(tree) else ""


def project_root(start="."):
    """Where the manifest and the attest log live when no --root is given.

    CLAUDE_PROJECT_DIR when it holds a manifest: the PostToolUse hook cds
    there, so a gate run from a linked worktree of the campaign branch is
    attested into the project's log by the wrapper as it is by the hook.
    Otherwise the starting directory, as before: git cannot tell a session
    that works IN a worktree (Codex sets no project variable) from a graph
    node that stepped into one, so it is not asked to. A node is handed the
    root explicitly instead (`--root`, from the launch stamp).
    """
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    if env and os.path.exists(gates_path(env)):
        return env
    return start


def _git(d, *a):
    try:
        import subprocess
        r = subprocess.run(["git", "-C", d] + list(a), capture_output=True, text=True,
                           timeout=10)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, ValueError):
        return None


def _common_dir(d):
    """The repository's shared .git directory, absolute."""
    got = _git(d, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if got:
        return got
    got = _git(d, "rev-parse", "--git-common-dir")  # git < 2.31: relative to d
    return os.path.join(d, got) if got else None


def _same(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def tree_for(root, start="."):
    """Where a gate runs: the project's place in the checkout `start` is in.

    From the project's own checkout — its root or any subdirectory — that
    is the project root: a declared command runs where the manifest says,
    never in whatever subdirectory an agent's shell last cd'd into (a
    `pytest` there runs a subset and would be attested as the gate). From a
    linked worktree of the same repository it is the same place inside that
    worktree, which is the tree under test. Anywhere else, the root.
    """
    top_r, top_s = _git(root, "rev-parse", "--show-toplevel"), _git(start, "rev-parse", "--show-toplevel")
    if not top_r or not top_s or _same(top_r, top_s):
        return root
    com_r, com_s = _common_dir(root), _common_dir(start)
    if not com_r or not com_s or not _same(com_r, com_s):
        return root
    return os.path.join(top_s, _git(root, "rev-parse", "--show-prefix") or "")


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp(root=None):
    """A launch stamp for args._launch: when the run starts, and its nonce.

    `since` bounds what a citation may be older than; the nonce names the
    run, so two runs overlapping on one commit and one gate cannot cite each
    other's executions. Minted here so its format is the rows' own.
    """
    import secrets
    # The project root rides along, so a node that steps into a worktree
    # can name the log it attests into (`--root`) whatever the runtime.
    root = os.path.abspath(root or project_root("."))
    launch = {"since": now(), "nonce": secrets.token_hex(8), "root": root,
              "manifestSha256": fault_policy.manifest_sha(root)}
    import fault_attempts
    fault_attempts.save_launch(root, launch)
    return launch


def append_row(root, row):
    row["producer"] = dict(PRODUCER)
    p = path_for(root)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row) + "\n")


def record(root, payload):
    """Append a row for a hook payload. Returns (row, findings).

    (None, []) means the command was not a declared gate — the common case,
    and deliberately silent.
    """
    gates, findings = load_gates(root)
    if findings or not gates:
        return None, findings
    tool = payload.get("tool_name")
    if tool and tool != "Bash":
        return None, []
    command = (payload.get("tool_input") or {}).get("command")
    gate = gate_for(gates, command, root)
    if not gate or not cd_in_project(root, command, payload.get("cwd"),
                                     (getattr(gates, "cds", None) or {}).get(gate, "")):
        return None, []
    resp = (payload.get("error") if payload.get("hook_event_name") == "PostToolUseFailure"
            else payload.get("tool_response"))
    # A backgrounded launch returns IMMEDIATELY with a success-shaped payload
    # — stdout/stderr/interrupted and no exit code — before the gate has done
    # anything, and completion later arrives as a task notification, never as
    # another Bash PostToolUse. Reading that shape through exit_of would mint
    # exit 0 for a run that has not happened, which is the one direction this
    # file must never fail in: a gate that reports green before running is
    # worse than one that reports nothing. Covers both the deliberate
    # run_in_background and the auto-background-on-timeout path, which comes
    # back carrying backgroundTaskId in the response.
    if (payload.get("tool_input") or {}).get("run_in_background") \
       or (isinstance(resp, dict) and resp.get("backgroundTaskId")):
        return None, []
    code = exit_of(resp)
    if code is None:
        # The gate ran and its verdict was unreadable. Silence here would be
        # indistinguishable from the gate never running, so say so.
        return None, [
            f"gate '{gate}' ran but the hook payload carried no readable exit "
            f"status — nothing was attested for this run"]
    when = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    norm = normalize(command)
    out = resp if isinstance(resp, dict) else {"stdout": str(resp)}
    log = f"{out.get('stdout') or ''}\n---\n{out.get('stderr') or ''}"
    session = str(payload.get("session_id") or "")
    observed_dirt = _execution_dirt(root, _hook_tree(root, payload, command))
    row = {
        # The raw command and its nonce are part of the identity: two
        # executions that normalize alike in one second (a nonce-prefixed
        # run and a plain one) are two rows, never one id cited for either.
        "attestId": "att_" + sha(f"{when}|{norm}|{code}|{session}"
                                 f"|{payload.get('tool_use_id') or ''}"
                                 f"|{nonce_of(command)}|{command}")[:12],
        "gate": gate,
        "command": norm,
        "commandSha": sha(norm),
        "exit": code,
        "logSha256": sha(log),
        "headSha": head_sha(root),
        "treeSha": _tree_sha(root, payload, command),
        "treeOid": content_oid(_hook_tree(root, payload, command)),
        "tree": os.path.abspath(_hook_tree(root, payload, command)),
        "manifestSha256": fault_policy.manifest_sha(root),
        "dirty": any(p["kind"] == "content" for p in observed_dirt),
        "dirtyPaths": observed_dirt,
        "when": when,
        "sessionId": session,
        # Subagent Bash calls fire this hook too, and a gate run inside a
        # graph node is exactly the execution record/run needs to bind.
        "agent": str(payload.get("agent_type") or payload.get("agent_id") or ""),
        "witness": "hook",
        "nonce": nonce_of(command),
    }
    append_row(root, row)
    return row, []


# ------------------------------------------------------------ long gates
def _bg_dir(root):
    return os.path.join(root, BACKGROUND)


def _bg_read(root, token):
    return bg.Store(root, BACKGROUND).read(token)


def _bg_write(root, rec):
    return bg.Store(root, BACKGROUND).write(rec)


def windows_bash(env, exists, git_exec_path):
    """Git Bash for a gate started on Windows, from these inputs alone.

    `env` is the environment, `exists` a file test and `git_exec_path()`
    what `git --exec-path` prints, or None. The sources, in order: FPL_BASH
    (py.sh exports the bash it runs under), CLAUDE_CODE_GIT_BASH_PATH, a
    `bash.exe` in a PATH directory, `bin\\bash.exe` then `usr\\bin\\bash.exe`
    under the prefix git reports, and the directories Git for Windows
    installs into.

    WSL's launcher is never the answer, whatever names it. It lives in
    System32 and among the WindowsApps aliases, CreateProcess finds it before
    PATH for a bare "bash", and it runs the gate in another toolchain or not
    at all. So a bash in a directory named System32, Sysnative or SysWOW64,
    or under WindowsApps, is passed over, and there is no bare "bash" to fall
    back to: with no Git Bash this raises ValueError naming NO-GIT-BASH, and
    the gate is not started.

    Nothing is found by a relative path either. The gate starts in its own
    tree, and a PATH search on Windows looks in the current directory first,
    so a file named bash in that tree would be the shell. PATH is therefore
    read here, one directory at a time: only a directory named with its
    drive or share is searched, and only for bash.exe, since a batch file is
    not a shell a command can be handed to.
    """
    env = {str(key).upper(): value for key, value in env.items()}

    def launchers(directory):
        folded = ntpath.normcase(ntpath.normpath(directory))
        return ntpath.basename(folded) in ('system32', 'sysnative', 'syswow64') or 'windowsapps' in folded

    def placed(path):
        # A drive or a share, and a root under it: C:\x and \\host\share\x,
        # never x, .\x, \x or C:x, which all depend on where the gate starts.
        drive, rest = ntpath.splitdrive(path)
        return bool(drive) and rest[:1] in ('\\', '/')

    def usable(path):
        return bool(path) and placed(path) and exists(path) and not launchers(ntpath.dirname(path))

    for name in ('FPL_BASH', 'CLAUDE_CODE_GIT_BASH_PATH'):
        if usable(env.get(name)):
            return env[name]
    for directory in (env.get('PATH') or '').split(';'):
        directory = directory.strip().strip('"')
        candidate = ntpath.join(directory, 'bash.exe') if directory else ''
        if not launchers(directory) and usable(candidate):
            return candidate
    prefixes = []
    prefix = ntpath.normpath(git_exec_path() or '')
    for _ in range(4 if prefix != '.' else 0):
        # <prefix>/mingw64/libexec/git-core: the install root is three up.
        prefixes.append(prefix)
        prefix = ntpath.dirname(prefix)
    prefixes += [ntpath.join(env[name], 'Git') for name in ('PROGRAMW6432', 'PROGRAMFILES', 'PROGRAMFILES(X86)')
                 if env.get(name)]
    if env.get('LOCALAPPDATA'):
        prefixes.append(ntpath.join(env['LOCALAPPDATA'], 'Programs', 'Git'))
    for parts in (('bin',), ('usr', 'bin')):
        for prefix in prefixes:
            candidate = ntpath.join(prefix, *parts, 'bash.exe')
            if usable(candidate):
                return candidate
    raise ValueError('NO-GIT-BASH: no Git Bash to start the gate under. Tried FPL_BASH, '
                     'CLAUDE_CODE_GIT_BASH_PATH, PATH outside System32 and WindowsApps, the prefix '
                     'git --exec-path reports and the usual install directories; WSL\'s bash.exe is '
                     'never used. Run attest.py through py.sh from Git Bash, or set '
                     'CLAUDE_CODE_GIT_BASH_PATH to <Git>\\bin\\bash.exe')


def _git_exec_path():
    import subprocess
    try:
        done = subprocess.run(['git', '--exec-path'], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def bash_path():
    """The shell a wrapper gate, and its host probe, start under.

    Anywhere but Windows this is process_tree's resolver, unchanged. On
    Windows it is windows_bash: Git Bash, or a refusal.
    """
    if os.name != 'nt':
        return process_tree.bash_path()
    return windows_bash(os.environ, os.path.isfile, _git_exec_path)


# What the wrapper asks a shell to print before it hands it a gate.
SHELL_ANSWER = 'FPL-SHELL-OK'
SHELL_PROBE_SECONDS = 60


@contextlib.contextmanager
def _stops_as_exceptions():
    """While the shell is tested, a runner that is terminated or loses its terminal exits by an exception.

    Python ends on SIGTERM and SIGHUP without running any handler of its
    own, and the test's process tree, in a session of its own, would be
    left behind. A signal the caller chose to ignore stays ignored, and
    outside the main thread nothing is changed.
    """
    import signal
    held = {}

    def stop(signum, frame):
        raise SystemExit(128 + signum)

    for name in ('SIGTERM', 'SIGHUP') if os.name != 'nt' else ():
        number = getattr(signal, name, None)
        try:
            if number is not None and signal.getsignal(number) is signal.SIG_DFL:
                held[number] = signal.signal(number, stop)
        except (ValueError, OSError):
            pass
    try:
        yield
    finally:
        for number, previous in held.items():
            try:
                signal.signal(number, previous)
            except (ValueError, OSError):
                pass


def shell_problem(shell, cwd, cancelled=None):
    """None when `shell` runs a one-word command, else what it did instead.

    This is the whole test for a shell fault, and it is the wrapper's own
    observation: made before the declared command is handed over, in the
    gate's directory and environment. Nothing the declared command prints or
    exits with is read here, so a gate that starts can never be taken for a
    shell that did not.

    The test runs as a process tree of its own, the way a gate does, and
    takes that tree with it: a shell that hangs is stopped together with
    whatever it started. `cancelled`, asked while the shell is waited on,
    stops the test early, and the answer is then {'cancelled': True}.
    """
    import subprocess
    import tempfile
    with tempfile.TemporaryFile() as out, _stops_as_exceptions():
        try:
            tree = process_tree.ProcessTree([shell, '-c', 'printf %s ' + SHELL_ANSWER], cwd, out)
        except OSError as exc:
            return {'exit': None, 'output': b'', 'why': f'could not be started: {exc}'}
        code, stopped = None, False
        try:
            tree.resume()
            deadline = time.monotonic() + SHELL_PROBE_SECONDS
            while True:
                try:
                    code = tree.proc.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if cancelled is not None and cancelled():
                    stopped = True
                    break
                if time.monotonic() >= deadline:
                    break
            if code is None or tree.running():
                tree.terminate()
                tree.proc.wait()
        except BaseException:
            # A signal reaches the runner and not the shell, which has a
            # session of its own. The shell goes with the runner: on an
            # interrupt, and on the two signals turned into exceptions here.
            try:
                tree.terminate()
                tree.proc.wait()
            except Exception:  # noqa: BLE001 - the interrupt is what is reported
                pass
            raise
        finally:
            tree.close()
        out.seek(0)
        output = out.read()
    if stopped:
        return {'cancelled': True}
    if code is None:
        return {'exit': None, 'output': output, 'why': f'gave no answer within {SHELL_PROBE_SECONDS} seconds'}
    if code == 0 and SHELL_ANSWER.encode('ascii') in output:
        return None
    return {'exit': code, 'output': output, 'why': f'exited {code} without running a one-word command'}


def _shell_fault_line(gate, attest_id, why, nonce='', attempt=None):
    """What a shell fault prints, with the one command that follows from it.

    A run with a nonce is told its own, and one without is told none: the
    rerun is held to the nonce the row was minted under. A leg of a fault
    rerun pair is offered no rerun, because the pair is the crash's one.
    """
    head = f"attest: {gate}: SHELL-FAULT {attest_id}: the shell {why}, so "
    if attempt:
        return (head + f"the {attempt.get('role') or 'rerun'} leg of the fault rerun pair was not started. "
                f"A leg that did not start did not pass: the pair is filed red, and it was the "
                f"crash's one rerun")
    return (head + f"the declared command was not started. This is not the gate's verdict and "
            f"carries no exit to cite. Run the gate again with attest.py --rerun-fault {attest_id}"
            + (f" --nonce {nonce}" if nonce else ""))


def run_gate(root, gate, detach=False, token=None, nonce="", tree=None):
    """Run a declared gate and attest its exit. Returns the gate's exit code.

    The command is the manifest's, resolved from the gate NAME, so nothing
    the caller types can widen what gets attested. The row is minted when
    the command ends, which is the point: a gate launched in the background
    finishes long after its Bash call returned, and the hook never sees
    that. `detach` re-launches this runner as its own background process
    and returns at once — for a caller with no background facility of its
    own; under Claude Code, `run_in_background` on a plain --run does the
    same. Either way the token is printed first, and --await is how the
    verdict is collected.

    `root` is where the manifest and the log live; `tree` is where the gate
    runs (root when not given) — a worktree of the campaign branch, say.

    Two answers are not a gate exit. 2 is a refusal before anything started,
    NO-GIT-BASH among them. 4 is a runner error or a shell fault: the shell
    could not run the wrapper's one-word command, the declared command was
    not started, and the row minted carries `fault: shell` and no exit.
    """
    root = os.path.abspath(root)
    tree = os.path.abspath(tree or root)
    nonce = nonce or os.environ.get("FPL_ATTEST_NONCE", "")
    gates, findings = load_gates(root)
    for f in findings:
        print(f"attest: {f}", file=sys.stderr)
    if findings:
        return 2
    if gate not in gates:
        print(f"attest: '{gate}' names no gate in {GATES} (declared: "
              f"{', '.join(sorted(gates)) or 'none'}) — --run takes a gate name, "
              f"never a command", file=sys.stderr)
        return 2
    # The wrapper is held to the hook's rule: the gate runs at the project's
    # place — its directory, or that directory's twin in a linked worktree of
    # this repository — and so does its declared cd. A --tree elsewhere would
    # run another checkout's files and bind the exit to this project's HEAD.
    declared = (getattr(gates, "cds", None) or {}).get(gate, "")
    if _place(root) and (not _is_place(tree, root, root) or (
            declared and not _is_place(_resolve(tree, declared),
                                       _resolve(root, declared), root))):
        print(f"attest: --tree {tree} is not this project's directory or its twin in "
              f"a linked worktree of this repository (or '{gate}' declares a cd outside "
              f"it) — a run there would be attested against this project's HEAD",
              file=sys.stderr)
        return 2
    # A gate with no shell to start under is refused here, before a record or
    # a row exists. A deployed lane starts its interpreter directly.
    if not any(lane['gate'] == gate for lane in getattr(gates, 'deployed', {}).values()):
        try:
            bash_path()
        except ValueError as exc:
            print(f"attest: {exc}", file=sys.stderr)
            return 2
    started = now()
    token = token or "bg_" + sha(f"{gate}|{started}|{os.getpid()}|{time.monotonic_ns()}")[:12]
    if detach:
        import subprocess
        # The record exists before the child does, so an --await issued the
        # moment this returns finds it. No pid yet: the child writes its own
        # when it starts, and never after this line could overwrite a DONE.
        _bg_write(root, {"token": token, "gate": gate, "status": "RUNNING",
                         "pid": None, "started": started, "nonce": nonce,
                         "treeSha": head_sha(tree), "treeOid": content_oid(tree),
                         "dirty": any(p["kind"] == "content" for p in _execution_dirt(root, tree))})
        # Absolute paths: the child starts in `tree`, and a relative root
        # resolved a second time from there named a directory that does not
        # exist — the child exited on a missing manifest, silently.
        try:
            proc = bg.spawn(
                [sys.executable, os.path.abspath(__file__), "--root", root, "--tree", tree,
                 "--run", gate, "--token", token] + (["--nonce", nonce] if nonce else []), tree)
            _bg_write(root, {"token": token, "pid": proc.pid})
        except OSError as exc:
            bg.fail(bg.Store(root, BACKGROUND), token, exc)
            print(f"attest: could not start {gate}: {exc}", file=sys.stderr)
            return 2
        print(f"attest: started {gate} as {token} — collect it with "
              f"attest.py --await {token}", flush=True)
        return 0
    try:
        return _execute(root, gate, started, token, nonce, tree)
    except (OSError, ValueError) as exc:
        bg.fail(bg.Store(root, BACKGROUND), token, exc)
        print(f"attest: runner error: {exc}", file=sys.stderr)
        return 4


def _execute(root, gate, started, token, nonce="", tree=None, control_token=None,
             attempt=None, reference=None):
    import subprocess
    tree = tree or root
    raw = declared_command(root, gate)
    norm = normalize(raw)
    # The project's HEAD, as the hook records it: one notion of the judged
    # commit for every witness. Where the gate actually ran is treeSha.
    head = head_sha(root)
    tree_head = head_sha(tree)
    initial_dirt = _execution_dirt(root, tree, reference)
    if reference:
        tree_head = reference['treeSha']
    tree_content = content_oid(tree, tree_head)
    manifest_hash = fault_policy.manifest_sha(root)
    if attempt:
        import fault_attempts
        launch = fault_attempts.load_launch(root, nonce)
        if not launch or manifest_hash != launch.get('manifestSha256'):
            raise ValueError('fault rerun manifest changed since launch')
    log = os.path.join(_bg_dir(root), f"{token}.log")
    _bg_write(root, {"token": token, "gate": gate, "status": "RUNNING",
                     "pid": os.getpid(), "started": started, "headSha": head,
                     "log": log, "nonce": nonce, "treeSha": tree_head, "treeOid": tree_content,
                     "dirty": any(p["kind"] == "content" for p in initial_dirt),
                     "manifestSha256": manifest_hash, "attempt": attempt})
    print(f"attest: running {gate} as {token} — collect it with "
          f"attest.py --await {token}", flush=True)
    gates, problems = load_gates(root)
    deployed = any(lane['gate'] == gate for lane in getattr(gates, 'deployed', {}).values())
    # A gate that goes through a shell is handed over only once that shell has
    # run the wrapper's own one-word command. A shell that cannot is a shell
    # fault: the declared command is not started, and the row carries no exit.
    shell = shell_fault = None
    store = bg.Store(root, BACKGROUND)
    if not problems and not reference and not deployed:
        shell = bash_path()
        # A tree that is gone is not the shell's doing: left to the launch.
        shell_fault = (shell_problem(shell, tree, lambda: bool(
            (store.read(control_token or token) or {}).get('cancelRequested')))
            if os.path.isdir(tree) else None)
        if shell_fault and shell_fault.get('cancelled'):
            # Cancelled while the shell was being tested: the same answer as a
            # cancellation that arrives before the command is launched.
            bg.finish(store, token, None)
            print(f"attest: {gate} cancelled before command launch; nothing attested", flush=True)
            return 130
    host = (fault_policy.host_for(_api(), tree, gates, gate)
            if not problems and not reference and not shell_fault else None)
    pins_hashes, dependencies, pin_findings = deployed_resolution(root, tree, gate, gates) if not problems and not reference else ({}, {}, problems)
    if shell_fault:
        note = f"\nattest: the shell {shell_fault['why']}. Declared command not started.\n"
        with open(log, "wb") as out:
            out.write(shell_fault['output'] + note.encode("utf-8"))
        code = None
    elif pin_findings:
        with open(log, "wb") as out:
            out.write(("\n".join(pin_findings) + "\nSuite not started.\n").encode("utf-8"))
        code = 1
    else:
        if reference:
            import fault_attempts
            raw_reference, pins_hashes = fault_attempts.reference_command(_api(), root, gates, gate, raw)
            if reference.get('projectPrefix'):
                import shlex
                raw_reference = 'cd ' + shlex.quote(reference['projectPrefix']) + ' && ' + raw_reference
            command, cwd = fault_policy.reference_argv(gates.reference, tree, raw_reference), tree
        else:
            command, cwd, _ = deployed_invocation(tree, gates, gate) if deployed else ([shell, '-c', raw], tree, [])
        code = bg.run_command(store, control_token or token, command, cwd, log)
        if code is None:
            bg.finish(store, token, None)
            print(f"attest: {gate} cancelled before command launch; nothing attested", flush=True)
            return 130
    with open(log, "rb") as fh:
        log_bytes = fh.read()
    text = log_bytes.decode("utf-8", "replace")
    observed_dirt = _merge_dirt(initial_dirt, _execution_dirt(root, tree, reference))
    if head_sha(tree) != tree_head or fault_policy.manifest_sha(root) != manifest_hash:
        observed_dirt.append({'path': '<HEAD moved during execution>', 'kind': 'content', 'root': os.path.realpath(root)})
    row = {
        "attestId": "att_" + sha(f"{started}|{norm}|{code}|{token}")[:12],
        "gate": gate, "command": norm, "commandSha": sha(norm), "exit": code,
        "logSha256": hashlib.sha256(log_bytes).hexdigest(), "headSha": head, "treeSha": tree_head,
        "treeOid": tree_content,
        "started": started, "when": now(), "sessionId": "", "agent": "",
        "witness": "wrapper", "token": token, "nonce": nonce, "tree": os.path.abspath(tree),
        "host": host, "manifestSha256": manifest_hash,
        'dirty': any(p['kind'] == 'content' for p in observed_dirt),
        'dirtyPaths': observed_dirt,
    }
    if shell_fault:
        # No gate exit exists, so `exit` stays null: the row is neither a
        # pass nor a red to any reader, and no node can cite it as a verdict.
        row.update(fault='shell', shell=shell, shellExit=shell_fault['exit'])
    if attempt:
        row['attempt'] = attempt
    if reference:
        import fault_attempts
        row['referenceImage'] = gates.reference['image']
        dependencies, pin_findings = fault_attempts.reference_resolution(text, pins_hashes)
        row['resolutionChecked'] = not pin_findings
    if control_token:
        parent = store.read(control_token) or {}
        if parent.get('cancelRequested'):
            store.write({'token': token, 'cancelRequested': True})
    if pins_hashes or dependencies or pin_findings:
        row.update(pinsSha256=pins_hashes, dependencies=dependencies,
                   resolutionChecked=not pin_findings)
        if deployed:
            row['deployedLaneSha256'] = deployed_lane_sha(gates, gate)
    def publish(rec):
        # Serialize verdict publication with cancellation. A request arriving
        # before publication cannot mint a passing attestation, even if the
        # command happened to exit 0 during that race.
        row['cancelRequested'] = bool(rec.get('cancelRequested'))
        # A cancellation arriving after a genuine assertion/crash exit must
        # not relabel that completed failure as an interrupted race loser.
        row['cancelled'] = row['cancelRequested'] and (code == 0 or code in fault_policy.CANCELLATION_EXITS)
        import fault_attempts
        if shell_fault:
            # A run cancelled before its command started attests nothing.
            if rec.get('cancelRequested'):
                return
            rec.update(fault='shell', shellExit=shell_fault['exit'], shellWhy=shell_fault['why'])
        else:
            classification = fault_policy.classify(gates, row, text, fault_attempts.load_launch(root, nonce))
            if classification:
                row['fault'] = classification
        if not rec.get('cancelRequested') or code != 0:
            rec.update(fault_attempts.runner_facts(row))
            append_row(root, row)
            rec['attestId'] = row['attestId']
    completed = bg.finish(store, token, code, before_finish=publish, headSha=head, log=log,
                          nonce=nonce, treeSha=tree_head, manifestSha256=manifest_hash,
                          logSha256=row['logSha256'], attempt=attempt, dirty=row['dirty'], tree=row['tree'])
    if not completed.get('attestId'):
        print(f"attest: {gate} cancelled before command launch; nothing attested" if shell_fault else
              f"attest: {gate} cancelled; command exit {code}; nothing attested", flush=True)
        return 130
    if shell_fault:
        print(_shell_fault_line(gate, row['attestId'], shell_fault['why'], nonce, attempt), flush=True)
        return 4
    print(f"attest: {gate} exit {code} -> {row['attestId']} sha {tree_head}", flush=True)
    return code


def rerun_shell_fault(root, original_id, nonce, detach=False, tree=None):
    """Run a gate again after a shell fault. Returns what that run returns.

    A shell fault left no gate exit, so there is nothing to settle and no
    pair: the next run is the gate's first, and its exit stands like any
    other. What is checked is that the row named is this run's shell fault
    and that its retained completion and log still say so. A red, a row
    from another run and an edited record are refused. A row minted under
    a nonce is run again under that nonce, given as --nonce or carried in
    FPL_ATTEST_NONCE. One minted without a nonce is run again without the
    flag, as a plain --run of the gate would be. A leg of a fault rerun
    pair is refused: the pair settled it.
    """
    root = os.path.abspath(root)
    given = nonce or ""
    try:
        import fault_attempts
        hits = [row for row in read(root) if isinstance(row, dict) and row.get('attestId') == original_id]
        if len(hits) != 1 or hits[0].get('fault') != 'shell' or hits[0].get('exit') is not None:
            raise ValueError('the row is not one shell fault')
        if hits[0].get('attempt'):
            raise ValueError('the row is a leg of a fault rerun pair, which the pair settled')
        minted = hits[0].get('nonce') or ''
        if minted and (given or os.environ.get("FPL_ATTEST_NONCE", "")) != minted:
            raise ValueError("a shell fault is run again under the nonce it was minted under, "
                             "and this one was minted under another run's")
        if not minted and given:
            raise ValueError("a shell fault is run again under the nonce it was minted under, "
                             "and this one was minted without one: pass no --nonce")
        fault_attempts.witnessed(_api(), root, hits[0])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"attest: shell fault rerun refused: {exc}", file=sys.stderr)
        return 2
    return run_gate(root, hits[0]['gate'], detach, None, minted, tree or hits[0].get('tree'))


def _alive(pid, started=""):
    return bg.alive(pid, started)


def _alive_nt(pid):
    return bg.alive_nt(pid)


def _find_run(root, ref):
    rec = _bg_read(root, ref)
    if rec is None and IDENT.fullmatch(ref or ""):
        candidates = []
        directory = _bg_dir(root)
        for filename in sorted(os.listdir(directory)) if os.path.isdir(directory) else []:
            if filename.endswith(".json"):
                row = _bg_read(root, filename[:-5])
                if row and row.get("gate") == ref:
                    candidates.append(row)
        rec = max(candidates, key=lambda row: str(row.get("started"))) if candidates else None
    return rec


def await_gate(root, ref, timeout, until=None):
    """0 known/matched, 3 running (repeat in foreground), 4 lost, 2 invalid."""
    rec = _find_run(root, ref)
    if rec is None:
        print(f"attest: no background run '{ref}' — start one with --run <gate>", file=sys.stderr)
        return 2
    try:
        status, rec, reason = bg.wait(lambda token: _bg_read(root, token), rec, timeout, until,
                                      is_alive=lambda pid, started: _alive(pid, started))
    except ValueError as exc:
        print(f"attest: {exc}", file=sys.stderr)
        return 2
    if rec.get("fault") == "shell" and rec.get("attestId"):
        # Status 4, as for any run that left no gate exit.
        print(_shell_fault_line(rec.get("gate"), rec["attestId"], rec.get("shellWhy") or "could not run a command",
                                rec.get("nonce") or "", rec.get("attempt")))
    elif rec.get("status") == "DONE" and rec.get("attestId"):
        print(f"attest: {rec['gate']} exit {rec['exit']} -> {rec['attestId']}")
    else:
        print(f"attest: {rec.get('gate')} ({rec['token']}) {rec.get('status')}; "
              f"exit {rec.get('exit')}; {reason}")
        if rec.get('attestId'):
            print(f"attest: -> {rec['attestId']}")
    log_tail = bg.tail(rec.get('log'))
    if log_tail:
        print(log_tail)
    return status


def cancel_gate(root, ref):
    rec = _find_run(root, ref)
    if rec is None:
        print(f"attest: no background run '{ref}'", file=sys.stderr)
        return 2
    try:
        rec = bg.cancel(bg.Store(root, BACKGROUND), rec['token'])
    except bg.CancellationPending as exc:
        print(f"attest: cancellation pending: {exc}", file=sys.stderr)
        return 4
    except (OSError, ValueError) as exc:
        print(f"attest: cancel failed: {exc}", file=sys.stderr)
        return 2
    print(f"attest: {rec.get('gate')} ({rec['token']}) {rec.get('status')}; exit {rec.get('exit')}")
    return 0


# ------------------------------------------------------------ the forge
def forge_contexts(sha_, ci=None, root="."):
    if ci is None:
        raise ValueError("CI identity pins are required")
    client = forge.GitHub(root, repository=ci['repository'])
    client.identity(ci)
    return client.contexts(sha_, ci)[0]


def ci_verdict(contexts, required):
    return forge.verdict(contexts, required)


def resolve_target(pr=None, ref=None, root="."):
    target = f"pr:{pr}" if pr is not None else f"ref:{ref}"
    return forge.GitHub(root, repository=(load_ci(root) or {}).get('repository')).target(target), target


def attest_ci(root, sha_, wait=False, timeout=AWAIT_DEFAULT, pr=None, ref=None, nonce="", reuse=None):
    """Record a forge pointer. Every citation re-reads all of its facts."""
    gates, findings = load_gates(root)
    ci = load_ci(root)
    if not ci:
        findings.append(f"{GATES} declares no valid 'ci' identity policy")
    if reuse and reuse not in gates:
        findings.append("reuse names no declared gate: " + reuse)
    if reuse and not (ci or {}).get('covers', {}).get(reuse):
        findings.append("reuse has no manifest coverage: " + reuse)
    if pr is not None and (pr <= 0 or ref):
        findings.append("choose one positive --pr or --ref")
    if reuse and pr is None and not ref:
        findings.append("--reuse requires --pr or --ref; the forge must choose the commit")
    try:
        if not math.isfinite(timeout):
            raise ValueError("timeout must be finite")
        timeout = min(bg.AWAIT_MAX, max(0, timeout))
    except ValueError as e:
        findings.append(str(e))
    if findings:
        for problem in findings:
            print("attest: " + problem, file=sys.stderr)
        return 2
    target = f"pr:{pr}" if pr is not None else f"ref:{ref}" if ref else None
    gate = reuse or "ci"
    deadline = time.monotonic() + timeout
    while True:
        try:
            if target:
                facts = forge.observe(root, ci, target, gate, deadline=max(deadline, time.monotonic() + 0.01))
            else:
                # Kept for diagnostics only; such a row cannot back a citation.
                contexts = forge_contexts(sha_ or "", ci, root)
                facts = dict(headSha=sha_, target=None, contexts=contexts,
                             exit=ci_verdict(contexts, ci.get('contexts')))
        except forge.PolicyError as e:
            print(f"attest: {e} — nothing attested", file=sys.stderr)
            return 2
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as e:
            print(f"attest: could not establish forge evidence: {e} — nothing attested", file=sys.stderr)
            return 3
        code = facts['exit']
        if code is not None:
            break
        remaining = deadline - time.monotonic()
        if not wait or remaining <= 0:
            print("attest: CI has no verdict yet — nothing attested", file=sys.stderr)
            return 3
        time.sleep(min(15, remaining))
    when = now()
    canon = json.dumps(facts, sort_keys=True)
    row = {
        "attestId": "att_" + sha(f"{when}|{gate}|{nonce}|{canon}")[:12],
        "gate": gate, "command": f"ci:{facts['headSha']}",
        "commandSha": sha(f"ci:{facts['headSha']}"), "exit": code,
        "logSha256": sha(canon), "when": when, "sessionId": "", "agent": "",
        "witness": "forge", "nonce": nonce, **facts,
    }
    if reuse:
        row['reusedFrom'] = 'ci'
    append_row(root, row)
    print(f"attest: {gate} on {facts['headSha']} exit {code} -> {row['attestId']}")
    return code


def _each(value):
    if isinstance(value, list):
        for v in value:
            if isinstance(v, dict):
                yield v
    elif isinstance(value, dict):
        yield value


def _same_commit(a, b):
    a, b = str(a or "").strip(), str(b or "").strip()
    return len(a) >= 7 and len(b) >= 7 and (a.startswith(b) or b.startswith(a))


def _check_cited(rows, node, gate, r, launch=None, head=None, used=None, root=None, gates=None, plugin=None):
    """Hold a `prove:` node to the attestation it cited.

    The node names an attestId; the hook wrote that row when the command
    actually ran. Every way the two can disagree is a different thing to
    say, and collapsing them would either accuse an honest executor of
    tampering or let a real one through.

    A row that matches is still only evidence about THIS run if the run is
    what minted it. Comparing the citation to its row alone let a node that
    never executed its gate cite any earlier row of the same gate and exit —
    another campaign's, weeks old — and be filed ATTESTED. So a matching row
    is also held to the run: minted no earlier than the launch stamp the
    compiled graph carries, about the commit the campaign's tree guard read
    (a forge row is about the commit it names instead), and backing one node
    only. Failing any of those is STALE: the declared verification did not
    happen in this run, which is not the same sentence as a contradiction.
    """
    claimed = r.get("exit")
    cited = r.get("attestId")
    base = {"node": node, "gate": gate, "claimedExit": claimed,
            "declared": True, "attestId": cited}
    if type(claimed) is not int:
        return {**base, 'status': 'MISMATCH', 'detail': 'citation exit must be an integer'}
    if not cited:
        return {**base, "status": "UNATTESTED",
                "detail": (f"declared prove:{gate} but cited no attestId — an "
                           f"exit code nothing witnessed")}
    row = next((a for a in rows if a.get("attestId") == cited), None)
    if row is None:
        return {**base, "status": "MISMATCH",
                "detail": (f"cites attestation {cited}, which is not in the log. "
                           f"Nothing recorded that execution.")}
    if plugin is not None and row.get("producer") != plugin:
        return {**base, "status": "MISMATCH",
                "detail": "citation producer differs from the graph's pinned plugin witness"}
    if row.get("gate") != gate:
        return {**base, "status": "MISMATCH",
                "detail": (f"cites {cited}, which attests gate "
                           f"'{row.get('gate')}', not the declared '{gate}'")}
    if row.get("fault") == "shell":
        return {**base, "status": "STALE",
                "detail": (f"cites {cited}, a shell fault: the declared command never "
                           f"started, so the row holds no gate exit and is no verdict")}
    if type(row.get("exit")) is not int or row.get("exit") != claimed:
        return {**base, "status": "MISMATCH",
                "detail": (f"claims exit {claimed} citing {cited}, but the hook "
                           f"recorded exit {row.get('exit')} for that run")}
    if r.get("logSha256") and r["logSha256"] != row.get("logSha256"):
        return {**base, "status": "MISMATCH",
                "detail": (f"cites {cited} but quotes a different log than the "
                           f"one recorded for it")}
    since = launch.get("since") if isinstance(launch, dict) else None
    if not since:
        return {**base, "status": "STALE",
                "detail": (f"cites {cited}, but the run carries no launch stamp "
                           f"(args._launch) — nothing binds the citation to this "
                           f"run, so any earlier row of '{gate}' would pass")}
    minted = str(row.get("started") or row.get("when") or "")
    if minted < str(since):
        return {**base, "status": "STALE",
                "detail": (f"cites {cited}, minted {minted or 'at an unknown time'}, "
                           f"before this run launched ({since}) — an execution from "
                           f"another run, not this node's")}
    nonce = launch.get("nonce") if isinstance(launch, dict) else None
    if nonce and row.get("nonce") != nonce:
        return {**base, "status": "STALE",
                "detail": (f"cites {cited}, which "
                           + (f"another run minted (nonce {row['nonce']})" if row.get("nonce")
                              else "carries no run nonce")
                           + f" — this run's is {nonce}; a gate run for this node passes "
                           f"FPL_ATTEST_NONCE (or --nonce) so its row names the run")}
    if gate == 'ci' and row.get('witness') not in ('forge', 'reuse'):
        return {**base, 'status': 'MISMATCH',
                'detail': 'ci requires a forge witness; a locally written execution row cannot replace source evidence'}
    fresh_forge_green = False
    if row.get("witness") in ("forge", "reuse"):
        if not row.get("target"):
            return {**base, "status": "STALE", "detail": "forge row names a commit the node named itself; use --pr or --ref"}
        if not r.get("sha"):
            return {**base, "status": "STALE", "detail": "forge claim does not name the commit it judged (sha)"}
        # Prefixes are deliberately refused: the claim names the exact commit.
        if r['sha'] != row.get('headSha'):
            return {**base, "status": "MISMATCH", "detail": "claim and forge pointer name different commits"}
        try:
            ci = load_ci(root) if root else None
            if not ci:
                raise ValueError("no current guarded CI policy")
            if gate != 'ci' and row.get('reusedFrom') != 'ci':
                raise ValueError("local gate forge pointer does not declare CI reuse")
            facts = forge.observe(root, ci, row['target'], gate)
            if facts['headSha'] != r['sha']:
                raise ValueError("forge PR/ref head moved since the gate judged it")
            if facts['exit'] is None or facts['exit'] != claimed:
                raise ValueError("current forge verdict disagrees with the claim or is undecided")
            if (row.get('packetSha') != ci.get('packetSha') or
                    row.get('configBlobs') != facts['configBlobs']):
                raise ValueError("reuse pointer disagrees with current pinned config blobs")
            fresh_forge_green = claimed == 0 and facts['exit'] == 0
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as e:
            return {**base, "status": "MISMATCH", "detail": "forge re-read refused: " + str(e)}
    elif row.get('dirty') is not False or any(p.get('kind') == 'content' for p in (row.get('dirtyPaths') or []) if isinstance(p, dict)):
        paths = ', '.join(p.get('path', '?') for p in (row.get('dirtyPaths') or []) if isinstance(p, dict) and p.get('kind') == 'content')
        return {**base, "status": "STALE", "detail": "local row is dirty or predates content binding; rerun on a clean tree" + (": " + paths if paths else "")}
    if row.get("witness") not in ("forge", "reuse") and (
            not isinstance(r.get("sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", r["sha"])
            or r["sha"] != row.get("treeSha")):
        return {**base, "status": "MISMATCH",
                "detail": "local claim must name the exact commit the gate judged (sha)"}
    if row.get('witness') not in ('forge', 'reuse') and root and (launch or {}).get('manifestSha256'):
        expected_manifest = launch['manifestSha256']
        if (row.get('manifestSha256') != expected_manifest
                or fault_policy.manifest_sha(root) != expected_manifest):
            return {**base, 'status': 'MISMATCH',
                    'detail': 'gate manifest differs from the consumed launch policy'}
    if row.get('cancelled'):
        return {**base, "status": "STALE", "detail": "cancelled execution is not a gate verdict"}
    if row.get('witness') not in ('forge', 'reuse') and root:
        ci = load_ci(root)
        if ci and gate in ci.get('covers', {}):
            target = r.get('target')
            if not target or not r.get('sha') or r['sha'] != row.get('treeSha'):
                return {**base, 'status': 'MISMATCH', 'detail': 'covered local step must name its exact sha and forge target'}
            try:
                facts = forge.observe(root, ci, target, gate)
                if facts['headSha'] != r['sha'] or (claimed == 0 and facts['exit'] == 1):
                    return {**base, 'status': 'MISMATCH', 'detail': 'forge target moved or covering CI source is red'}
            except (forge.PolicyError, forge.TargetMoved) as e:
                return {**base, 'status': 'MISMATCH', 'detail': 'forge identity/target refused: ' + str(e)}
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                # Missing/changed coverage or an unavailable forge permits the
                # independent local execution; it never mints a CI pass.
                pass
    support, event_ids = set(), []
    if row.get('faultPair'):
        if not root:
            return {**base, 'status': 'MISMATCH', 'detail': 'fault pair requires retained wrapper logs for verification'}
        try:
            import fault_attempts
            support.update(fault_attempts.verify_pair(_api(), root, rows, row, launch, gates))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {**base, 'status': 'MISMATCH', 'detail': 'fault pair refused: ' + str(exc)}
    if isinstance(launch, dict):
        import fault_attempts
        if root:
            reds, receipts, event_ids = fault_attempts.unclosed_reds(_api(), root, rows, row, launch, fresh_forge_green)
            support.update(receipts)
        else:
            reds = [a.get('attestId') for a in rows if a.get('gate') == gate
                    and a.get('nonce') == launch.get('nonce')
                    and _same_commit(a.get('treeSha') or a.get('headSha'), row.get('treeSha') or row.get('headSha'))
                    and type(a.get('exit')) is int and a['exit'] != 0]
        if reds and claimed == 0:
            return {**base, 'status': 'SUPERSEDED-RED', 'faultEvents': len(event_ids), 'faultEventIds': event_ids,
                    'detail': 'earlier red attempts remain unsettled at this tree and nonce: ' + ', '.join(str(x) for x in reds)}
    support.add(cited)
    if used is not None:
        reused = next((ident for ident in support if ident in used), None)
        if reused:
            return {**base, "status": "STALE",
                    "detail": (f"cites {cited}, whose supporting execution {reused} already backs node "
                               f"'{used[reused]}' — one execution cannot verify two "
                               f"nodes")}
        used.update({ident: node for ident in support})
    return {**base, "status": "ATTESTED", 'faultEvents': len(event_ids), 'faultEventIds': event_ids,
            "detail": f"exit {claimed} attested {cited}"
                      + (f" ({row.get('witness')})" if row.get("witness") not in (None, "hook")
                         else "")}


def _check_deployed(root, gates, gate, row, claim, check):
    lanes = {name: lane for name, lane in getattr(gates, "deployed", {}).items()
             if lane["gate"] == gate}
    if not lanes or check['status'] != 'ATTESTED':
        return
    if row.get('witness') != 'wrapper':
        check.update(status='MISMATCH', detail='deployed gate requires a wrapper run with a checked dependency resolution')
        return
    if row.get('faultPair'):
        return  # Its retained wrapper executions were checked by verify_pair.
    if claim.get('exit') == 0 and not row.get('resolutionChecked'):
        check.update(status='MISMATCH', detail='deployed gate requires a wrapper run with a checked dependency resolution')
        return
    current = {}
    for name, lane in lanes.items():
        with open(os.path.join(root, lane['pins']), 'rb') as fh:
            current[name] = hashlib.sha256(fh.read()).hexdigest()
    if row.get('pinsSha256') != current:
        check.update(status='STALE', detail='deployed pins changed since the attested execution')
    elif row.get('commandSha') != sha(gates[gate]) or row.get('deployedLaneSha256') != deployed_lane_sha(gates, gate):
        check.update(status='STALE', detail='deployed gate command or lane changed since the attested execution')


def verify_claims(root, summary):
    """Cross-check a run summary's claimed gate exits against the log.

    Returns a list of checks, one per node result that claims to have run a
    declared gate. Nodes that ran something else are not checked and not
    reported — this speaks only about commands the repo itself declared.
    """
    gates, findings = load_gates(root)
    # A CI-only manifest ({"gates": {}, "ci": ...}) still has a witness to
    # hold prove:ci citations to; returning early filed them unchecked.
    if findings:
        return [], findings
    if not gates and not load_ci(root):
        import review_gates
        if review_gates.declared(summary):
            return [], ['review suite claims require a valid gate manifest and execution witnesses']
        return [], []
    for field in ('results', 'contracts', 'prove', 'cites'):
        value = (summary or {}).get(field)
        if value is not None and not isinstance(value, dict):
            return [], ['run summary ' + field + ' must be an object']
    if (summary or {}).get('cites') and not ((summary or {}).get('launch') or {}).get('nonce'):
        return [], ['cited steps require the graph launch nonce']
    for node, steps in ((summary or {}).get('cites') or {}).items():
        if (not isinstance(steps, list) or not steps or any(not isinstance(gate, str) or
                gate not in gates and gate != 'ci' for gate in steps) or len(set(steps)) != len(steps)):
            return [], ['run summary cites must contain unique manifest gate lists']
    plugin = (summary or {}).get("plugin")
    if plugin is not None:
        try: plugin_identity.check_shape(plugin)
        except ValueError as exc: return [], [str(exc)]
    rows = read(root)
    results = (summary or {}).get("results") or {}
    contracts = (summary or {}).get("contracts") or {}
    # Which nodes declared `verify: prove:<gate>`. Those opted into being
    # held to the hook's record; everything else is still only observed.
    proved = (summary or {}).get("prove") or {}
    # What binds a citation to this run: the launch stamp and the commit
    # the tree guard's first reading saw.
    launch = (summary or {}).get("launch")
    head = (((summary or {}).get("tree") or {}).get("baseline") or {}).get("head")
    cited_steps = (summary or {}).get("cites") or {}
    used = {}
    checks = []
    for node, value in results.items():
        for r in _each(value):
            steps = cited_steps.get(node, [])
            if steps:
                claims = r.get('citations')
                valid = isinstance(claims, list) and all(isinstance(x, dict) for x in claims)
                for gate in steps:
                    mine = [x for x in claims if x.get('gate') == gate] if valid else []
                    if len(mine) != 1:
                        checks.append({'node': node, 'gate': gate, 'declared': True, 'status': 'MISMATCH',
                                       'detail': 'each cited step requires exactly one citation'})
                    elif not forge.SHA.fullmatch(str(r.get('sha') or '')) or mine[0].get('sha') != r['sha']:
                        checks.append({'node': node, 'gate': gate, 'declared': True, 'status': 'MISMATCH',
                                       'detail': 'cited step sha must match the node exact judged sha'})
                    else:
                        check = _check_cited(rows, node + ':' + gate, gate, mine[0],
                                             launch, head, used, root=root, gates=gates, plugin=plugin)
                        row = next((a for a in rows if a.get('attestId') == mine[0].get('attestId')), {})
                        _check_deployed(root, gates, gate, row, mine[0], check)
                        checks.append(check)
                if valid and any(x.get('gate') not in steps for x in claims):
                    checks.append({'node': node, 'declared': True, 'status': 'MISMATCH', 'detail': 'undeclared step citation'})
            c = contracts.get(node)
            declared = proved.get(node)
            # A prove: node is held to the log whatever its contract is
            # called: the compiler accepts any contract that keeps the
            # fields this check reads, so the name decides nothing here.
            if not declared and c not in (None, "HarnessCheckV1", "ExecutionV1"):
                continue
            if declared:
                # A prove: result cites its attestation directly, so the check
                # is against the id rather than a command string it never
                # carries.
                check = _check_cited(rows, node, declared, r, launch, head, used, root=root, gates=gates, plugin=plugin)
                row = next((a for a in rows if a.get("attestId") == r.get("attestId")), {})
                _check_deployed(root, gates, declared, row, r, check)
                checks.append(check)
                continue
            if "exit" not in r or "command" not in r:
                continue
            gate = gate_for(gates, r.get("command"), root)
            if not gate:
                continue
            claimed = r.get("exit")
            # A shell fault is not an execution of the gate: it neither
            # attests a claim nor contradicts one.
            mine = [a for a in rows if a.get("commandSha") == sha(normalize(r["command"]))
                    and a.get("fault") != "shell"]
            hit = next((a for a in mine if a.get("exit") == claimed and a.get("dirty") is False and not a.get("cancelled")), None)
            if hit:
                checks.append({
                    "node": node, "gate": gate, "claimedExit": claimed,
                    "status": "ATTESTED", "attestId": hit.get("attestId"),
                    "detail": f"exit {claimed} attested {hit.get('attestId')}"})
            elif mine:
                newest = mine[-1]
                checks.append({
                    "node": node, "gate": gate, "claimedExit": claimed,
                    "status": "MISMATCH", "attestId": newest.get("attestId"),
                    "detail": (f"node claims exit {claimed} for gate '{gate}', but no "
                               f"attested run of it exited {claimed}; the most recent "
                               f"exited {newest.get('exit')} "
                               f"({newest.get('attestId')} at {newest.get('when')})")})
            else:
                checks.append({
                    "node": node, "gate": gate, "claimedExit": claimed,
                    "status": "UNATTESTED", "attestId": None,
                    "detail": (f"gate '{gate}' has no attested execution at all — the "
                               f"exit code rests on the node's own report")})
    for node, steps in cited_steps.items():
        if node not in results or not list(_each(results[node])):
            for gate in steps:
                checks.append({'node': node, 'gate': gate, 'declared': True, 'status': 'MISMATCH',
                               'detail': 'declared cited node produced no result'})
    import review_gates
    checks.extend(review_gates.verify(_api(), root, summary or {}, rows, gates))
    return checks, []


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=None,
                    help="the project (manifest and log); default: CLAUDE_PROJECT_DIR "
                         "when it holds a manifest, else the current directory")
    ap.add_argument("--if-present", action="store_true", help="with --check-ci: no CI policy is dormant")
    ap.add_argument("--tree", default=None,
                    help="with --run: the tree to run the gate in (default: the project "
                         "root, or its place in the linked worktree the caller is in)")
    ap.add_argument("--detach", action="store_true",
                    help="with --run: start the gate as its own background process")
    ap.add_argument("--token", help=argparse.SUPPRESS)
    ap.add_argument("--timeout", type=float, default=AWAIT_DEFAULT,
                    help="seconds --await (or --ci --wait) blocks before answering")
    ap.add_argument("--until", help="with --await: return when a complete log line matches this regex")
    ap.add_argument("--sha", help="with --ci: the commit whose statuses decide")
    ap.add_argument("--wait", action="store_true",
                    help="with --ci: poll until every context has a verdict")
    ap.add_argument("--pr", type=int, help="with --ci: the pull request whose head the forge names")
    ap.add_argument("--ref", help="with --ci: the branch or tag whose tip the forge names")
    ap.add_argument("--nonce", default="",
                    help="with --run or --ci: the run nonce from args._launch")
    pins = ap.add_mutually_exclusive_group()
    pins.add_argument("--plugin-pin", default=os.environ.get("FPL_PLUGIN_PIN"), help="expected compiled plugin identity as JSON")
    pins.add_argument("--plugin-pin-b64", help="the same identity as base64 of its JSON")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--self-check", action="store_true", help="verify and print this execution witness identity")
    g.add_argument("--record", action="store_true")
    g.add_argument("--list", action="store_true")
    g.add_argument("--verify", action="store_true")
    g.add_argument("--run", metavar="GATE")
    g.add_argument("--rerun-fault", metavar="ATTEST_ID",
                   help="settle one classified crash with one native/reference pair; "
                        "for a shell fault, run the gate again")
    g.add_argument("--await", dest="await_", metavar="TOKEN")
    g.add_argument("--cancel", metavar="TOKEN")
    g.add_argument("--ci", action="store_true")
    g.add_argument("--reuse", metavar="GATE", help="cite independent CI coverage pinned by the manifest")
    g.add_argument("--check-ci", action="store_true", help="validate the CI policy and refuse the harness own status identity")
    g.add_argument("--stamp", action="store_true",
                   help="print a launch stamp for args._launch")
    g.add_argument("--show", metavar="ATTEST_ID", help="print one source attest row as JSON without executing it")
    g.add_argument("--last", metavar="GATE",
                   help="print the newest attested row of GATE (with --nonce: of this run)")
    a = ap.parse_args()
    if a.plugin_pin or a.plugin_pin_b64:
        try:
            expected = plugin_identity.decode(a.plugin_pin_b64) if a.plugin_pin_b64 else json.loads(a.plugin_pin)
            plugin_identity.verify(expected)
            if expected != PRODUCER:
                raise ValueError("PLUGIN-PIN: this witness was loaded from a different installation")
            os.environ["FPL_PLUGIN_PIN"] = json.dumps(expected, sort_keys=True)
        except (OSError, ValueError, TypeError) as exc:
            print("attest: " + str(exc), file=sys.stderr)
            return 2
    if a.self_check:
        print(json.dumps(PRODUCER, sort_keys=True))
        return 0
    if a.root is None:
        a.root = project_root(".")

    if a.nonce and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", a.nonce):
        print("attest: --nonce must be 1-64 letters, digits, '-' or '_'", file=sys.stderr)
        return 2
    if a.stamp:
        print(json.dumps(stamp(a.root)))
        return 0
    if a.run:
        tree = a.tree or (None if a.token else tree_for(a.root, "."))
        return run_gate(a.root, a.run, a.detach, a.token, a.nonce, tree)
    if a.rerun_fault:
        if any(isinstance(row, dict) and row.get("attestId") == a.rerun_fault
               and row.get("fault") == "shell" for row in read(a.root)):
            return rerun_shell_fault(a.root, a.rerun_fault, a.nonce, a.detach, a.tree)
        import fault_attempts
        return fault_attempts.rerun(_api(), a.root, a.rerun_fault, a.nonce,
                                    a.detach, a.token, a.tree)
    if a.show:
        row = next((row for row in read(a.root) if row.get("attestId") == a.show
                    and (not a.nonce or row.get("nonce") == a.nonce)), None)
        if row is None:
            print("attest: source row not found for this id/nonce", file=sys.stderr)
            return 1
        print(json.dumps(row, sort_keys=True))
        return 0
    if a.last:
        mine = [r for r in read(a.root) if r.get("gate") == a.last
                and (not a.nonce or r.get("nonce") == a.nonce)]
        if not mine:
            print(f"attest: no attested run of '{a.last}'"
                  + (f" for nonce {a.nonce}" if a.nonce else "")
                  + " — a failed gate is not attested by the hook; run it again, or "
                    "through attest.py --run", file=sys.stderr)
            return 1
        r = mine[-1]
        verdict = "fault shell" if r.get("fault") == "shell" else f"exit {r['exit']}"
        print(f"{r['attestId']} gate {r['gate']} {verdict} when {r.get('when')} "
              f"witness {r.get('witness') or 'hook'} nonce {r.get('nonce') or '-'} "
              f"sha {r.get('treeSha') or r.get('headSha') or 'unknown'}")
        return 0
    if a.await_:
        return await_gate(a.root, a.await_, a.timeout, a.until)
    if a.cancel:
        return cancel_gate(a.root, a.cancel)
    if a.check_ci:
        gates, findings = load_gates(a.root)
        ci = load_ci(a.root)
        if not findings and not ci and a.if_present:
            return 0
        if findings or not ci:
            print('attest: ' + '; '.join(findings or ['no CI policy declared']), file=sys.stderr)
            return 2
        try:
            forge.GitHub(a.root).identity(ci)
        except forge.PolicyError as e:
            print('attest: ' + str(e), file=sys.stderr)
            return 2
        except (OSError, RuntimeError, ValueError) as e:
            print('attest: cannot establish CI identity: ' + str(e), file=sys.stderr)
            return 3
        print('attest: CI identity policy checked for gh stored accounts and GH_TOKEN/GITHUB_TOKEN; other credential stores are outside this check')
        return 0
    if a.ci or a.reuse:
        return attest_ci(a.root, a.sha, a.wait, a.timeout, a.pr, a.ref, a.nonce, a.reuse)

    if a.list:
        gates, findings = load_gates(a.root)
        for f in findings:
            print(f"attest: {f}", file=sys.stderr)
        if findings:
            return 1
        if not gates:
            print(f"attest: no {GATES} in this repo — attestation is dormant")
            return 0
        rows = read(a.root)
        print(f"attest: {len(gates)} declared gate(s), {len(rows)} attested execution(s)")
        for name, cmd in sorted(gates.items()):
            mine = [r for r in rows if r.get("gate") == name]
            last = (f"last {mine[-1]['when']} "
                    + ("fault shell" if mine[-1].get("fault") == "shell" else f"exit {mine[-1]['exit']}")
                    + f" -> {mine[-1].get('attestId')}") if mine else "never run"
            print(f"  {name:<16} {cmd}")
            print(f"  {'':<16} {len(mine)} run(s), {last}")
        ci = load_ci(a.root)
        if ci:
            mine = [r for r in rows if r.get("gate") == "ci"]
            last = (f"last {mine[-1]['when']} exit {mine[-1]['exit']} on "
                    f"{str(mine[-1].get('headSha'))[:12]}") if mine else "never queried"
            print(f"  {'ci':<16} {ci['forge']} statuses: "
                  f"{', '.join(ci.get('contexts') or ['every reported context'])}")
            print(f"  {'':<16} {len(mine)} verdict(s), {last}")
        return 0

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as e:
        print(f"attest: input is not JSON: {e}", file=sys.stderr)
        return 1

    if a.record:
        row, findings = record(a.root, payload)
        for f in findings:
            print(f"attest: {f}", file=sys.stderr)
        if findings:
            return 1
        if row:
            print(f"attest: {row['gate']} exit {row['exit']} -> {row['attestId']}")
        return 0

    checks, findings = verify_claims(a.root, payload)
    for f in findings:
        print(f"attest: {f}", file=sys.stderr)
    if findings:
        return 1
    if not checks:
        print("attest: no declared gate claims in this summary")
        return 0
    bad = 0
    for c in checks:
        print(f"  [{c['status']}] {c['node']}: {c['detail']}")
        bad += c["status"] in ("MISMATCH", "STALE", "SUPERSEDED-RED")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
