# Runtimes: Claude Code and Codex

Both plugins are one tree that two runtimes load. This page records what
each runtime provides, what the adapter does with the differences, and what
stays runtime-specific. The payload shapes below are the adapter contract
covered by repository fixtures. Actual hook delivery also depends on the
installed runtime version and plugin activation; use the release smoke test
in [CONTRIBUTING.md](../CONTRIBUTING.md) to check a live installation.

## What the runtimes share

| Surface | Claude Code | Codex |
|---|---|---|
| Plugin manifest | `.claude-plugin/plugin.json` | `plugin.json` at the plugin root, on the Agent Plugins schema |
| Marketplace | `.claude-plugin/marketplace.json` | `.agents/plugins/marketplace.json` |
| Hooks | `hooks/hooks.json` (Claude exec-form entries) | `hooks/codex-hooks.json` (portable shell entries) |
| Skills | `skills/<name>/SKILL.md` | the same directories |
| Plugin root in hook commands | `CLAUDE_PLUGIN_ROOT` | `PLUGIN_ROOT`, and `CLAUDE_PLUGIN_ROOT` for compatibility |
| Hook payload | JSON on stdin with `session_id`, `cwd`, `hook_event_name`, `tool_name`, `tool_input`, `tool_response` | the same fields |
| Blocking a stop or an edit | exit 2 with the reason on stderr, or `{"decision":"block"}` | the same |
| Context from `SessionStart` | plain stdout | plain stdout |

Each runtime reads only its own manifest and ignores the other's, so the
extra files cost nothing on the runtime that does not use them.
`scripts/harness.sh --full` checks that the two manifest sets of each plugin
agree on name, version and description, and that every command has its
Codex entry point.

## Codex 0.172.0 project-level startup hooks

Stock Codex CLI 0.172.0 discovers the installed plugins and their skills, but
its [plugin loader](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core-plugins/src/loader.rs#L941-L953)
returns an empty bundled hook list for the root Agent Plugins manifest format.
This affects both Flux Point and Substrate. An isolated installation also
reproduced this behavior on 0.172.0-alpha.2.

In an affected client, open `/hooks` in the project and check for
`inject-state.sh`, `substrate-graph.mjs --check` and `memory-lint.mjs`.
For each missing startup handler, add its entry below to the project's
`.codex/hooks.json`. Preserve existing handlers and other events. Substitute
absolute paths to the reviewed plugin installation or a pinned checkout.
The examples show a checkout under `/opt/fluxpoint-plugins`.

```json
{
  "hooks": {
    "SessionStart": [{
      "hooks": [
        {"type": "command", "command": "bash '/opt/fluxpoint-plugins/plugins/fluxpoint/scripts/inject-state.sh'", "timeout": 15},
        {"type": "command", "command": "node '/opt/fluxpoint-plugins/plugins/substrate/scripts/substrate-graph.mjs' --check", "timeout": 30},
        {"type": "command", "command": "node '/opt/fluxpoint-plugins/plugins/substrate/scripts/memory-lint.mjs'", "timeout": 15}
      ]
    }]
  }
}
```

Start a fresh Codex session in the workspace, review the new hook commands
under the client's normal project and hook trust settings, and check that
each command appears once. This wires startup context only. Other declared
events, including the Stop gate, require separate runtime support or
configuration. Review these entries when changing versions or plugin paths;
remove the manual entry for any handler the client now loads from the plugin.
On 0.172.0 a local-provider acceptance run with installed plugin paths
delivered the locked prefix and Substrate graph summary to the model request.

## Where they differ, and what the adapter does

**File edits.** Claude Code's `Write`, `Edit` and `MultiEdit` payloads carry
`tool_input.file_path`. Codex edits through `apply_patch`, whose payload
carries the whole patch in `tool_input.command` and no path. Codex fires the
`Write|Edit|MultiEdit` matcher for `apply_patch` through matcher aliases, so
the hook wiring is unchanged; `fpl_edit_paths` in `scripts/lib.sh` reads the
paths out of the patch headers (`*** Add File`, `*** Update File`,
`*** Move to`, `*** Delete File`) and re-bases a relative path from the
payload's `cwd`. The per-edit verify hook and the prose-smell hook both go
through it. A deletion arms the Stop gate and checks nothing.

**Shell results.** Claude Code's `PostToolUse` for `Bash` fires on success
and hands the hook an object with `stdout` and `stderr`. The separate
`PostToolUseFailure` event invokes the same attestation hook and carries
`error: "Command failed with exit code N"`; legacy failure response strings
beginning `Error: Exit code N` remain accepted. Codex fires for every completed
command and hands the hook one string whose header carries
`Process exited with code N` (the classic shell tool writes `Exit code: N`).
`attest.py` reads the exit from that header and only from the header, so a
command that prints a header-shaped line cannot mint its own exit. A
response with no readable exit is recorded as nothing. Both configured
runtimes retain readable red and green gate observations.

**Project directory.** Claude Code sets `CLAUDE_PROJECT_DIR` for hooks; Codex
does not. `fpl_cd_project` in `scripts/lib.sh` already resolves the project
from the payload's `cwd` and the git toplevel when the variable is absent,
so Flux Point hooks do not require it. The Substrate graph CLI instead uses
`--root`, then `CLAUDE_PROJECT_DIR`, then the process working directory. Run
its commands from the workspace root or pass `--root` explicitly; it does
not derive a workspace from the hook payload or the Git toplevel.

**Commands.** Claude Code loads `commands/<name>.md` as `/plugin:<name>`.
Codex has no command directory and deprecated its custom prompts in favour
of skills, so each command has a thin skill under
`skills/<plugin>-<name>/SKILL.md` that reads the command file and carries out
its steps. Those skills carry `user-invocable: false` and
`disable-model-invocation: true`, which Claude Code honours and Codex
ignores, so they stay out of Claude Code's menus and nothing is listed
twice. Each one has an `agents/openai.yaml` with its display name; the
commands that write files or fire effects (`init`, `migrate`, `release`,
`graph-design`, `graph-run`, `emit`) are explicit-invocation only.

The new `grill-me` entry point is also available for implicit Codex selection
because it is a planning prerequisite. It shares `commands/grill-me.md` with
Claude's `/fluxpoint:grill-me`. Both populate the same requirement packet;
optional user answers can revise model defaults and never supply implicit
authorization. The compiler, packet runner and lock checks are shared Python.

**Agents.** Claude Code runs `agents/*.md` as subagents by name. Codex has
subagents but does not read those files, so the commands that name an
agent tell a Codex session to hand the agent file to a subagent as its
instructions, or to perform the pass inline. The verdict format and the
contracts are the same either way.

**Outer loop.** `templates/loop.sh` drives one iteration through
`claude -p` by default and through `codex exec` with `AGENT_CLI=codex`. Both
read `WORK_PROMPT.md`; Codex takes its approval and sandbox settings as
config overrides in `CODEX_ARGS`, whose default permits edits inside the
workspace without prompting. The bypass flag, like Claude Code's, belongs in
a sandboxed container only.

**Plugin lookup outside a hook.** The scaffolded harness and the outer loop
locate the installed plugin when no runtime variable is set. They search
Claude Code's cache under `~/.claude/plugins` and Codex's under
`~/.codex/plugins/cache` (`CODEX_HOME` when set), preferring a locally
installed marketplace copy and then the highest cached version.
The harness first accepts `FPL_PLUGIN_ROOT`, `CLAUDE_PLUGIN_ROOT`, then
`PLUGIN_ROOT`. For command instructions, use the injected runtime root or the
parent of the loaded command's `commands/` directory. A recursive `find` with
`head -1` can select a stale cache copy and should not determine the version.

**State directory.** Repo-local state lives under `.claude/fluxpoint/` on
both runtimes. The path predates Codex support and is kept because every
onboarded repo ignores it and every script reads it; it is a state directory
name, and nothing in it is specific to Claude Code.

## What stays runtime-specific

- **Graph execution.** `/fluxpoint:graph-run` compiles the IR into a Claude
  Code Workflow script and invokes the Workflow tool. Codex has no
  native Workflow executor. Without that tool, the command documents running
  the nodes as parallel subagent calls with the same contracts and recording
  `--executor degraded-subagents`. That fallback has explicit executor
  provenance; it does not establish Workflow journal replay guarantees.
  `graph-design`, the compile check and `graph-audit` run on either runtime.
- **In-session drivers.** `/goal`, `/loop` and cloud Routines are Claude
  Code features. On Codex, the outer loop and scheduled `codex exec` runs
  cover unattended work.
- **Memory lint.** The substrate memory lint reads Claude Code's per-project
  memory directory under `~/.claude/projects`. Codex keeps no such
  directory, so the lint is silent there.
- **Attestation of failures.** Claude Code uses `PostToolUseFailure`; Codex
  supplies the completed shell header. Both feed the same strict exit parser.

## Verifying a change against both runtimes

The suites under `plugins/fluxpoint/tests/` and `plugins/substrate/tests/`
drive the hook scripts with payloads in both shapes: `hooks-test.sh` and
`prose-smell.test.mjs` cover `apply_patch` payloads, `attest-test.sh` covers
the string-shaped shell response, and `loop-runner-test.sh` runs the outer
loop against a fake `claude` and a fake `codex`. `scripts/harness.sh --full`
runs those suites. Native Blaster and the selected Windows jobs are separate;
see [development setup](development-setup.md#ci-and-cloud-environments).


### Native Python hooks on Claude Code

Claude Code **2.1.312 or newer**, Node.js **18 or newer**, and Python **3.9 or
newer** are required for the secret guard and gate-attestation hooks. Their
`command: "node"` plus `args` descriptors launch the native entry directly,
without Bash, PowerShell or a command-string parser. The guard's
`onFailure: "block"` refuses tool execution when Node cannot start. The
launcher checks Node and Claude versions, and refuses a missing Python
interpreter. Install the native `claude` executable on PATH, or set
`FPL_CLAUDE_BINARY` to its absolute path (`claude.exe` on Windows); a `.cmd`
shim is not a native executable. `FPL_PY` selects an explicit interpreter.

Python selection and the checked Claude binary are cached under the private
`$XDG_CACHE_HOME/fluxpoint/native-hooks` directory (normally
`$HOME/.cache/fluxpoint/native-hooks`). PATH and executable file identity
invalidate the cache. WindowsApps interpreter aliases are skipped. Version
checks and probes use native private pipes; a cache hit starts only Python.
The older `py.sh` command launcher retains its separate interpreter cache.

The native entry bounds stdin to 4 MiB and three seconds, output to 1 MiB
per stream, and secret-guard execution to forty seconds inside a fifty-second
total budget. Attestation gets eight seconds inside a fifteen-second budget.
These settle before the configured runtime hook limits. A process exit has a
bounded 250 ms pipe drain; incomplete output fails the secret guard closed.
Python descendants receive private pipes. Only the Node entry holds Claude's
hook handles, so a hard-killed entry cannot leave a Python descendant holding
those handles open. Attestation remains advisory and warns once per session;
normal policy findings use repo state and launcher failures use private cache
markers. Payload parsing and gate exit interpretation remain in Python.

This removes the MSYS launch path implicated in #124 for these Claude hooks.
It does not promise that an arbitrary hard kill cleans up every descendant.
The Windows suite proves pipe ownership with running and `CREATE_SUSPENDED`
orphans, a deliberately leaking inherited-pipe control, and a real
`claude --init-only` exec-hook timeout. That runtime smoke makes no model calls
and needs no account credentials. It does not claim a CPU-saturation benchmark.

Codex explicitly selects `hooks/codex-hooks.json`, preserving its existing
Bash launchers and payload support. Its native exec-hook schema is not assumed.
Other shell-based hooks and manual Python commands keep their existing launch
behavior. The native test suite also checks both runtime descriptors.
