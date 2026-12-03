#!/usr/bin/env python3
"""Time one real SessionStart hook in a fresh, locked consumer checkout."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


FIXTURE = Path(__file__).resolve().parent
POLICY_IDS = ('contract-10', 'contract-09')
MARKER = b'fluxpoint work context, generated '


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def measure(source, case, scratch):
    if case not in ('legacy', 'pinned'):
        raise ValueError(f'unknown SessionStart case: {case}')
    plugin = source / 'plugins' / 'fluxpoint'
    manifest = json.loads((plugin / 'hooks/hooks.json').read_bytes())
    # A newly added or conditional hook would change the operation we measure.
    [group] = manifest['hooks']['SessionStart']
    [hook] = group['hooks']
    if group.get('matcher') or hook.get('type') != 'command' or hook.get('args'):
        raise ValueError('expected one unconditional SessionStart shell command')

    root = scratch / 'consumer'
    home = scratch / 'home'
    root.mkdir()
    home.mkdir()
    packet_bytes = (FIXTURE / 'packet.json').read_bytes()
    packet = json.loads(packet_bytes)
    if case == 'legacy':
        del packet['restartPins']
        packet_bytes = (json.dumps(packet, indent=2) + '\n').encode('utf-8')
    lock_bytes = (FIXTURE / f'{case}-lock.json').read_bytes()
    if json.loads(lock_bytes)['sha256'] != sha256(packet_bytes):
        raise ValueError('fixture packet differs from its checked-in lock')
    work = (FIXTURE / 'WORK.md').read_bytes()
    (root / '.fluxpoint-spec.json').write_bytes(packet_bytes)
    (root / '.fluxpoint-spec-lock.json').write_bytes(lock_bytes)
    (root / 'WORK.md').write_bytes(work)
    (root / '.gitignore').write_bytes(b'.claude/\n')
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT',
                                            'TEMP', 'TMP', 'TMPDIR') if key in os.environ}
    env.update(HOME=home.as_posix(), LANG='C', LC_ALL='C', GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_AUTHOR_DATE='2020-01-01T00:00:00Z',
               GIT_COMMITTER_DATE='2020-01-01T00:00:00Z', FPL_PY=Path(sys.executable).as_posix(),
               CLAUDE_PLUGIN_ROOT=plugin.as_posix(), CLAUDE_PROJECT_DIR=root.as_posix(),
               FPL_RECALL_REFRESH='0', PYTHONDONTWRITEBYTECODE='1')

    def run(*args, **kwargs):
        process = subprocess.run(args, cwd=root, env=env, capture_output=True, **kwargs)
        if process.returncode:
            reason = process.stderr[-2000:].decode(errors='replace').strip()
            raise RuntimeError(f'{args[0]} exited {process.returncode}: {reason}')
        return process.stdout

    run('git', 'init', '-q', '-b', 'main')
    run('git', 'add', '.')
    run('git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@invalid',
        'commit', '-qm', 'SessionStart consumer')
    payload = json.dumps({'hook_event_name': 'SessionStart', 'source': 'startup',
                          'session_id': 'paired-session', 'cwd': root.as_posix()}).encode()
    workload = {'event': 'SessionStart:startup', 'hookCount': 1, 'hookCommand': hook['command'],
                'workSha256': sha256(work), 'packetSha256': sha256(packet_bytes),
                'lockSha256': sha256(lock_bytes), 'focusRequirementIds': list(POLICY_IDS),
                'restartPins': packet.get('restartPins', []),
                'bash': run('bash', '--version').decode().splitlines()[0],
                'git': run('git', '--version').decode().strip(),
                'python': run(sys.executable, '--version').decode().strip()}

    start = time.perf_counter_ns()
    output = run('bash', '-c', hook['command'], input=payload, timeout=hook['timeout'])
    elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000

    prefix, marker, summary = output.partition(MARKER)
    if not marker:
        raise ValueError('hook did not emit its live Git work context')
    statements = {row['id']: row['statement'].encode() for row in packet['requirements']}
    # Report the two rules in the order actually visible anywhere in stdout.
    observed = [key for key in POLICY_IDS if statements[key] in output]
    observed.sort(key=lambda key: output.index(statements[key]))
    visible_rows = [line for line in summary.splitlines() if line.startswith(b'- [ ] ')]
    expected_rows = [line for line in work.splitlines() if line.startswith(b'- [ ] ')][:8]
    observations = {'retainedFocusIds': observed, 'prefixBytes': len(prefix),
                    'prefixSha256': sha256(prefix) if prefix else None,
                    'visibleDoDRows': len(visible_rows), 'firstEightRowsExact': visible_rows == expected_rows,
                    'twoMoreRowsElided': b'2 more unmet DoD item(s)' in summary}
    return {'workload': workload, 'observations': observations, 'metrics': {'hookMs': elapsed_ms}}


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(measure(Path(sys.argv[1]).resolve(), sys.argv[2], Path(tmp))))
