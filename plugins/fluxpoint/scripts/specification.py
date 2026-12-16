#!/usr/bin/env python3
"""Validate, freeze and execute a requirement packet before implementation."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

import decision
import packet_inputs

SPEC = '.fluxpoint-spec.json'
LOCK = '.fluxpoint-spec-lock.json'
BASELINE = '.fluxpoint-proof-baseline.json'
RESTART_PREFIX_BYTES = 4096
ID = re.compile(r'^[a-z][a-z0-9-]*$')

if os.name == 'nt':
    import ctypes as C
    from ctypes import wintypes as W

    class JobLimits(C.Structure):
        _fields_ = [('PerProcessUserTimeLimit', C.c_int64), ('PerJobUserTimeLimit', C.c_int64),
                    ('LimitFlags', W.DWORD), ('MinimumWorkingSetSize', C.c_size_t),
                    ('MaximumWorkingSetSize', C.c_size_t), ('ActiveProcessLimit', W.DWORD),
                    ('Affinity', C.c_size_t), ('PriorityClass', W.DWORD), ('SchedulingClass', W.DWORD)]

    class ExtendedJobLimits(C.Structure):
        _fields_ = [('BasicLimitInformation', JobLimits), ('IoInfo', C.c_uint64 * 6),
                    ('ProcessMemoryLimit', C.c_size_t), ('JobMemoryLimit', C.c_size_t),
                    ('PeakProcessMemoryUsed', C.c_size_t), ('PeakJobMemoryUsed', C.c_size_t)]

    class JobAccounting(C.Structure):
        _fields_ = [('TotalUserTime', C.c_int64), ('TotalKernelTime', C.c_int64),
                    ('ThisPeriodTotalUserTime', C.c_int64), ('ThisPeriodTotalKernelTime', C.c_int64),
                    ('TotalPageFaultCount', W.DWORD), ('TotalProcesses', W.DWORD),
                    ('ActiveProcesses', W.DWORD), ('TotalTerminatedProcesses', W.DWORD)]

    kernel = C.WinDLL('kernel32', use_last_error=True)
    for name, params, returns in [
        ('CreateJobObjectW', [C.c_void_p, W.LPCWSTR], W.HANDLE),
        ('SetInformationJobObject', [W.HANDLE, C.c_int, C.c_void_p, W.DWORD], W.BOOL),
        ('AssignProcessToJobObject', [W.HANDLE, W.HANDLE], W.BOOL),
        ('QueryInformationJobObject', [W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p], W.BOOL),
        ('TerminateJobObject', [W.HANDLE, W.UINT], W.BOOL),
        ('OpenProcess', [W.DWORD, W.BOOL, W.DWORD], W.HANDLE),
        ('CloseHandle', [W.HANDLE], W.BOOL),
    ]:
        function = getattr(kernel, name)
        function.argtypes, function.restype = params, returns

    def win_checked(value):
        if not value:
            raise C.WinError(C.get_last_error())
        return value

    # The command cannot spawn until its trusted launcher belongs to the job.
    CHECK_LAUNCHER = ('import json,subprocess,sys; go=sys.stdin.buffer.read(1); '
                      'sys.exit(subprocess.call(json.loads(sys.argv[1]),stdin=subprocess.DEVNULL) '
                      'if go==b"1" else 125)')


def strings(value, nonempty=True):
    return (isinstance(value, list) and (bool(value) or not nonempty)
            and all(isinstance(v, str) and v.strip() for v in value))


def validate(doc):
    errors = []

    def shape(value, fields, where, optional=()):
        if not isinstance(value, dict):
            errors.append(f'{where}: expected an object')
            return False
        if set(value) - set(fields) - set(optional) or set(fields) - set(value):
            errors.append(f'{where}: missing or unknown fields')
        return True

    def text_fields(value, fields, where):
        for key in fields:
            if not isinstance(value.get(key), str) or not value[key].strip():
                errors.append(f'{where}.{key}: nonempty text required')

    def entries(key):
        values = doc.get(key)
        if not isinstance(values, list) or not values:
            errors.append(f'{key}: at least one entry required')
            return []
        if any(not isinstance(v, dict) for v in values):
            errors.append(f'{key}: entries must be objects')
            return []
        ids = [v.get('id') for v in values]
        if any(not isinstance(v, str) or not ID.fullmatch(v) for v in ids):
            errors.append(f'{key}: ids must be lowercase kebab-case')
        elif len(set(ids)) != len(ids):
            errors.append(f'{key}: duplicate ids')
        return values

    if not shape(doc, ('version', 'goal', 'asset', 'scope', 'outOfScope',
                       'decisions', 'requirements', 'checks', 'challenges'), 'spec', ('harnessInputs', 'restartPins')):
        return errors
    if 'harnessInputs' in doc and not strings(doc['harnessInputs'], nonempty=False):
        errors.append('harnessInputs: expected a list of repository file or directory paths')
    if type(doc.get('version')) is not int or doc['version'] != 1:
        errors.append('spec: version must be 1')
    text_fields(doc, ('goal', 'asset'), 'spec')
    for key in ('scope', 'outOfScope'):
        if not strings(doc.get(key)):
            errors.append(f'{key}: nonempty text list required')
    decisions = entries('decisions')
    requirements = entries('requirements')
    requirement_ids = {r['id'] for r in requirements if isinstance(r.get('id'), str)}
    pins = doc.get('restartPins', [])
    if (not strings(pins, nonempty=False) or len(pins) != len(set(pins))
            or any(pin not in requirement_ids for pin in pins)):
        errors.append('restartPins: expected distinct declared requirement ids in display order')
    checks = entries('checks')
    dids = {d['id'] for d in decisions if isinstance(d.get('id'), str)}
    cids = {c['id'] for c in checks if isinstance(c.get('id'), str)}
    schema = decision.load_schema(Path(__file__).resolve().parent.parent)
    dependencies = {}
    for d in decisions:
        shape(d, ('id', 'status', 'dependsOn', 'record', 'costs'), 'decision')
        if d.get('status') not in ('defaulted', 'user-confirmed'):
            errors.append(f"decision {d.get('id')}: unresolved or invalid status")
        deps = d.get('dependsOn')
        if not strings(deps, nonempty=False) or any(v not in dids for v in deps):
            errors.append('decision: unknown or invalid dependencies')
        elif isinstance(d.get('id'), str):
            dependencies[d['id']] = deps
        record = d.get('record')
        errors.extend(decision.validate(record, schema))
        if not isinstance(record, dict):
            continue
        if not strings(record.get('evidence')):
            errors.append('decision: evidence is required, including the basis for an estimate')
        options = record.get('options', [])
        names = [o.get('option') for o in options if isinstance(o, dict)] if isinstance(options, list) else []
        if not strings(names) or len(set(names)) != len(names):
            errors.append('decision: distinct named options required')
        costs = d.get('costs')
        if not isinstance(costs, list) or any(not isinstance(c, dict) for c in costs):
            errors.append('decision: costs must be objects')
            continue
        cost_names = [c.get('option') for c in costs]
        if sorted(map(str, cost_names)) != sorted(map(str, names)):
            errors.append('decision: exactly one cost entry per option required')
        for c in costs:
            shape(c, ('option', 'cost', 'basis', 'evidence'), 'cost')
            text_fields(c, ('option', 'cost'), 'cost')
            if c.get('basis') not in ('measured', 'estimate', 'unknown') or not strings(c.get('evidence')):
                errors.append('cost: name measured/estimate/unknown and its evidence')
    pending = dict(dependencies)
    while pending:
        ready = [k for k, deps in pending.items() if not any(v in pending for v in deps)]
        if not ready:
            errors.append('decision: dependency cycle')
            break
        for k in ready:
            del pending[k]
    used_checks = set()
    for r in requirements:
        shape(r, ('id', 'statement', 'decisions', 'checks', 'counterexample'), 'requirement')
        text_fields(r, ('statement', 'counterexample'), 'requirement')
        for key, known in (('decisions', dids), ('checks', cids)):
            if not strings(r.get(key)) or any(v not in known for v in r[key]):
                errors.append(f'requirement: {key} must reference declared ids')
        if strings(r.get('checks')):
            used_checks.update(r['checks'])
    if cids - used_checks:
        errors.append('checks: every check must cover a requirement')
    for c in checks:
        shape(c, ('id', 'kind', 'argv', 'scope', 'assumptions', 'timeoutSeconds'), 'check', ('witness', 'obligations'))
        text_fields(c, ('scope',), 'check')
        if c.get('kind') not in ('test', 'property', 'model', 'proof', 'runtime'):
            errors.append('check: unknown assurance kind')
        if not strings(c.get('argv')) or any('\0' in v for v in c.get('argv', []) if isinstance(v, str)):
            errors.append('check: argv must be a nonempty argument list')
        if not strings(c.get('assumptions'), nonempty=False):
            errors.append('check: assumptions must be a text list')
        if type(c.get('timeoutSeconds')) is not int or not 1 <= c['timeoutSeconds'] <= 3600:
            errors.append('check: timeoutSeconds must be an integer from 1 to 3600')
        if (c.get('kind') in ('model', 'proof') or 'witness' in c) and not strings(c.get('witness')):
            errors.append('check: model/proof requires an executable non-vacuity witness')
        if (c.get('kind') in ('model', 'proof') or 'obligations' in c) and not strings(c.get('obligations')):
            errors.append('check: model/proof requires named obligations from spec-guard.py --scan')
    challenges = doc.get('challenges')
    if not isinstance(challenges, list) or not challenges:
        errors.append('challenges: record at least one resolved challenge to the design')
    else:
        for c in challenges:
            if shape(c, ('claim', 'resolution'), 'challenge'):
                text_fields(c, ('claim', 'resolution'), 'challenge')
    return errors


def digest(path):
    return hashlib.sha256(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest() if path.exists() else None


def unique_keys(pairs):
    doc = {}
    for key, value in pairs:
        if key in doc:
            raise ValueError(f'duplicate JSON key: {key}')
        doc[key] = value
    return doc


# References occupy the whole prose value. A quoted path in a sentence does
# not replace that sentence's contract. `See:` supports an archive entry
# whose entire content forwards to another binding string.
TEXT_REFERENCE = re.compile(r'(?:See:[ \t]*)?([^\s#]+)#(.*)', re.S)
TEXT_FIELDS = {'goal', 'asset', 'scope', 'outOfScope', 'statement', 'counterexample',
               'assumptions', 'claim', 'resolution', 'question', 'rationale',
               'evidence', 'strongest_objection', 'cost'}


def repo_file(root, rel, what):
    """Resolve a repository file without allowing symlink escapes."""
    root = Path(root).resolve()
    path = root / in_repo(rel, what)
    if not path.resolve().is_relative_to(root):
        raise ValueError(f'{what} {rel!r} must stay inside the repository')
    if not path.is_file():
        raise ValueError(f'{what} {rel!r} does not name a repository file')
    return path


def file_snapshot(root, path, snapshots=None):
    """LF-normalized bytes from a read-only projected tree or the real tree."""
    path = Path(path)
    key = path.resolve().relative_to(Path(root).resolve()).as_posix()
    if snapshots is not None and key in snapshots:
        return snapshots[key]
    return path.read_bytes().replace(b'\r\n', b'\n')


def resolve_text(root, doc, snapshots=None):
    """Return (resolved packet, reference-file hashes), from one read per file."""
    files, references = {}, {}

    def resolve(value, chain=()):
        match = TEXT_REFERENCE.fullmatch(value)
        if not match:
            return value
        rel, pointer = match.groups()
        rel = '/'.join(in_repo(rel, 'text reference').parts)
        ref = rel + '#' + pointer
        if ref in chain:
            raise ValueError('text reference cycle: ' + ' -> '.join(chain + (ref,)))
        if len(chain) >= 64:
            raise ValueError('text reference chain exceeds 64 entries')
        if pointer and not pointer.startswith('/'):
            raise ValueError(f'text reference {ref!r}: expected an RFC 6901 pointer')
        if rel not in files:
            path = repo_file(root, rel, 'text reference')
            snapshot = file_snapshot(root, path, snapshots)
            files[rel] = json.loads(snapshot.decode('utf-8'), object_pairs_hook=unique_keys)
            references[rel] = hashlib.sha256(snapshot).hexdigest()
        target = files[rel]
        for token in pointer.split('/')[1:] if pointer else []:
            if re.search(r'~(?:[^01]|$)', token):
                raise ValueError(f'text reference {ref!r}: invalid RFC 6901 escape')
            token = token.replace('~1', '/').replace('~0', '~')
            try:
                if isinstance(target, list) and re.fullmatch(r'0|[1-9][0-9]*', token):
                    target = target[int(token)]
                elif isinstance(target, dict):
                    target = target[token]
                else:
                    raise KeyError(token)
            except (KeyError, IndexError):
                raise ValueError(f'text reference {ref!r} does not resolve') from None
        if not isinstance(target, str) or not target.strip():
            raise ValueError(f'text reference {ref!r} must resolve to nonempty text')
        return resolve(target, chain + (ref,))

    def walk(value, prose=False):
        if isinstance(value, str):
            return resolve(value) if prose else value
        if isinstance(value, list):
            return [walk(v, prose) for v in value]
        if isinstance(value, dict):
            result = {k: walk(v, k in TEXT_FIELDS) for k, v in value.items()}
            for key, original in value.items():
                if key in TEXT_FIELDS and isinstance(original, str) and TEXT_REFERENCE.fullmatch(original):
                    result[key + 'Ref'] = original
            return result
        return value

    return walk(doc), dict(sorted(references.items()))


def restart_prefix(doc, packet_sha):
    """The complete UTF-8 contribution, including its boundary before live context."""
    statements = {r['id']: r['statement'] for r in doc['requirements']}
    lines = [f'fluxpoint locked requirements (packet SHA-256 {packet_sha}):']
    lines.extend(f"- [{rid}] {statements[rid]}" for rid in doc['restartPins'])
    prefix = ('\n'.join(lines) + '\n\n').encode('utf-8')
    if len(prefix) > RESTART_PREFIX_BYTES:
        raise ValueError(f'restartPins: {len(prefix)} UTF-8 bytes exceeds {RESTART_PREFIX_BYTES}; '
                         'select fewer requirements or shorten their statements')
    return prefix


def read_restart_prefix(root, spec):
    """Check the locked packet and selected prose without running checks or scanning proof tools."""
    packet_file, lock_file = packet_paths(root, spec)
    if not packet_file.exists() and not lock_file.exists():
        return b''
    packet = file_snapshot(root, packet_file)
    doc = json.loads(packet, object_pairs_hook=unique_keys)
    lock = json.loads(file_snapshot(root, lock_file), object_pairs_hook=unique_keys) if lock_file.exists() else {}
    if not isinstance(doc, dict) or not isinstance(lock, dict):
        raise ValueError('packet and lock must be objects')
    pins = doc.get('restartPins', [])
    if not pins and 'restartPrefixSha256' not in lock:
        return b''
    sha = hashlib.sha256(packet).hexdigest()
    if sha != lock.get('sha256') or not lock.get('restartPrefixSha256'):
        raise ValueError('restart pins require a current packet lock')
    # The packet hash binds the selected ids and all literal statements. For a
    # reference, also bind each file read while resolving the selected statements.
    selected = [{'id': r['id'], 'statement': r['statement']}
                for r in doc['requirements'] if r['id'] in pins]
    resolved, refs = resolve_text(root, {'restartPins': pins, 'requirements': selected})
    if any(lock.get('references', {}).get(path) != digest for path, digest in refs.items()):
        raise ValueError('a pinned statement reference changed since lock')
    prefix = restart_prefix(resolved, sha)
    if hashlib.sha256(prefix).hexdigest() != lock.get('restartPrefixSha256'):
        raise ValueError('restart prefix differs from lock')
    return prefix


def project_files(root, edits):
    """Apply anchored proposals to original snapshots, without writing any file.

    Replace consumes the anchor; insertAfter inserts after it; append inserts
    at EOF with the anchor as a precondition. All anchors refer to the original
    file, so neither proposal order nor text introduced by a proposal can
    silently change another proposal's target.
    """
    if not isinstance(edits, list):
        raise ValueError('packetEdits must be an array of edit proposals')
    root = Path(root).resolve()
    groups, originals = {}, {}
    fields = {'file', 'anchor', 'op', 'text', 'reason'}
    for index, edit in enumerate(edits):
        where = f'packetEdits[{index}]'
        if (not isinstance(edit, dict) or set(edit) != fields
                or any(not isinstance(edit.get(k), str) for k in fields)
                or any(not edit[k].strip() for k in ('file', 'anchor', 'reason'))
                or edit['op'] not in ('replace', 'append', 'insertAfter')):
            raise ValueError(f'{where}: expected file, nonempty anchor, op, text and reason')
        path = repo_file(root, edit['file'], where)
        rel = path.resolve().relative_to(root).as_posix()
        if rel not in originals:
            originals[rel] = file_snapshot(root, path).decode('utf-8')
        original = originals[rel]
        anchor = edit['anchor'].replace('\r\n', '\n')
        replacement = edit['text'].replace('\r\n', '\n')
        starts = [match.start() for match in re.finditer('(?=' + re.escape(anchor) + ')', original)]
        if len(starts) != 1:
            raise ValueError(f'{where} {rel}: anchor occurs {len(starts)} times; exactly once required')
        start, end = starts[0], starts[0] + len(anchor)
        if edit['op'] == 'replace':
            change = (start, end, replacement)
        else:
            position = end if edit['op'] == 'insertAfter' else len(original)
            change = (position, position, replacement)
        for other_start, other_end, other_change, other_index in groups.get(rel, []):
            if (max(start, other_start) < min(end, other_end)
                    or (change[0] == change[1] == other_change[0] == other_change[1])
                    or (change[0] == change[1] and other_change[0] < change[0] < other_change[1])
                    or (other_change[0] == other_change[1] and change[0] < other_change[0] < change[1])):
                raise ValueError(f'{where} {rel}: anchor or insertion overlaps packetEdits[{other_index}]')
        groups.setdefault(rel, []).append((start, end, change, index))
    snapshots = {}
    for rel, proposals in groups.items():
        text = originals[rel]
        for _, _, (start, end, replacement), _ in sorted(proposals, key=lambda p: p[2][:2], reverse=True):
            text = text[:start] + replacement + text[end:]
        snapshots[rel] = text.encode('utf-8')
    return snapshots


def project(root, edits, spec=None, graph=None):
    """A measured, unlocked packet projection with freshly computed identity."""
    root = Path(root).resolve()
    _, source_identity = load(root, locked=False, spec=spec)
    snapshots = project_files(root, edits)
    packet, identity = load(root, locked=False, spec=spec, snapshots=snapshots)
    packet_file, _ = packet_paths(root, spec)
    allowed = {packet_file.resolve().relative_to(root).as_posix()}
    if graph is not None:
        allowed.add(repo_file(root, graph, 'projected graph').resolve().relative_to(root).as_posix())
    for references in (source_identity.get('references', {}), identity.get('references', {})):
        allowed.update(repo_file(root, rel, 'text reference').resolve().relative_to(root).as_posix()
                       for rel in references)
    # A consolidated round may propose prose/IR changes to several graphs
    # naming this packet. Each graph is measured by its own compiler call.
    for rel in set(snapshots) - allowed:
        path = root / rel
        original = file_snapshot(root, path).decode('utf-8')
        declaration = headers(original).get('SPEC') if path.suffix == '.md' else None
        if (declaration and packet_paths(root, declaration)[0].resolve() == packet_file.resolve()
                and re.search(r'^```json[ \t]+graph-ir[ \t]*$', original, re.M)):
            projected = snapshots[rel].decode('utf-8')
            if packet_paths(root, headers(projected).get('SPEC'))[0].resolve() != packet_file.resolve():
                raise ValueError(f'packetEdits cannot redirect graph {rel} to a different SPEC packet')
            allowed.add(rel)
    # Contract overlays are part of the same reviewable graph proposal. Allow
    # only schemas under an explicitly named, repository-contained overlay.
    graphs = [root / rel for rel in allowed if rel.endswith('.md')]
    overlays = set()
    for path in graphs:
        for contents in (file_snapshot(root, path), file_snapshot(root, path, snapshots)):
            if not re.search(r'^```json[ \t]+graph-ir[ \t]*$', contents.decode('utf-8'), re.M):
                continue
            declaration = headers(contents.decode('utf-8')).get('CONTRACTS')
            if declaration:
                directory = (root / in_repo(declaration, 'CONTRACTS:')).resolve()
                if not directory.is_relative_to(root):
                    raise ValueError('CONTRACTS: overlay must stay inside the repository')
                overlays.add(directory)
    for rel in set(snapshots) - allowed:
        path = (root / rel).resolve()
        if path.name.endswith('.schema.json') and any(path.parent == directory for directory in overlays):
            allowed.add(rel)
    if set(snapshots) - allowed:
        raise ValueError('packetEdits target files outside this packet, its references and graph: '
                         + ', '.join(sorted(set(snapshots) - allowed)))
    return packet, identity, snapshots, source_identity


def harness_inputs(root, doc, allow_missing=False, closure=True):
    """Repository-computed test-support closure; never executes imported code."""
    return packet_inputs.Inputs(root, doc, closure, allow_missing).hashes()


UNTRACKED = 'untracked file in a locked directory: stage it or ignore it: '
# Git lists a repository nested in the tree, or a link to a directory, as one
# path. Staging it does not make it files a lock can freeze.
NESTED = 'untracked nested repository or linked directory in a locked directory: ignore it or move it out: '


def untracked_message(rel, root):
    return (NESTED + rel.rstrip('/') if rel.endswith('/') or (Path(root) / rel).is_dir() else UNTRACKED + rel)


def untracked_inputs(root, inputs, spec=None, held=()):
    """Files under an input directory that Git neither tracks nor ignores. A directory
    input means the tracked files under it, so a lock written now would leave these out.
    The packet, its lock, the proof baseline and the gates are held outside the harness
    map, as are the paths in held: referenced archives and what a lock already froze."""
    fixed = [*packet_paths(root, spec), Path(root) / BASELINE, Path(root) / '.fluxpoint-gates.json']
    return inputs.untracked({path.relative_to(root).as_posix() for path in fixed} | set(held))


def freeze_harness(root, doc, spec=None, references=None, retire=(), because=None):
    """A re-lock may update hashes and add paths. A frozen path leaves the map only by
    --retire, which records its last hash and the reason, or because it lies in the
    plugin's state store, which is named. Returns the map and the retirement records."""
    lock_file = packet_paths(root, spec)[1]
    previous, retired, archives = {}, {}, references
    if lock_file.exists():
        old = json.loads(lock_file.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
        if not isinstance(old, dict):
            raise ValueError('spec lock must be an object')
        validate_lock_maps(old)
        previous, retired = dict(old.get('harness', {})), dict(old.get('retired', {}))
        if references is not None:
            previous.update({rel: sha for rel, sha in old.get('references', {}).items() if rel not in references})
        else:
            archives = old.get('references', {})
    unfrozen = sorted(set(retire) - set(previous))
    if unfrozen:
        raise ValueError('--retire names a path the lock does not freeze: ' + ', '.join(unfrozen))
    kept = set(previous) - set(retire)
    missing = sorted(rel for rel in kept if not (Path(root) / rel).is_file()
                     and not Path(rel).is_relative_to(Path(*packet_inputs.STORE)))
    if missing:
        raise ValueError('frozen path no longer exists: ' + ', '.join(missing) + '; restore it, or retire it with --lock '
                         + ' '.join('--retire ' + rel for rel in missing) + ' --because <decision id or reason>')
    inputs = packet_inputs.Inputs(root, doc, frozen=kept)
    reached = sorted(rel for rel in retire if rel in inputs.reasons)
    if reached:
        # Retiring a live input would leave the checks running code no lock holds.
        raise ValueError('cannot retire a path the packet still reaches: ' + '; '.join(
            rel + ' (' + ', '.join(sorted({kind + (' via ' + via if via else '')
                                           for kind, _, via in inputs.reasons[rel]})) + ')' for rel in reached))
    for warning in sorted(inputs.warnings):
        print('specification: warning: ' + warning, file=sys.stderr)
    untracked = untracked_inputs(root, inputs, spec, archives or ())
    if untracked:
        # Locking would report success over a set that differs from what is on disk.
        nested = [rel.rstrip('/') for rel in untracked if untracked_message(rel, root).startswith(NESTED)]
        files = [rel for rel in untracked if rel.rstrip('/') not in nested]
        raise ValueError('; '.join(part for part in (UNTRACKED + ', '.join(files) if files else '',
                                                     NESTED + ', '.join(nested) if nested else '') if part))
    frozen = inputs.hashes()
    for rel in sorted(kept - set(frozen)):
        # Only a state store path leaves this way; every other frozen path is retained.
        print(f'specification: dropped {rel} from the harness map: '
              'the plugin state store is never a packet input')
    for rel in sorted(set(retired) & set(frozen)):
        # Freezing a path that came back is the safe reading: it only adds protection.
        print(f"specification: re-admitted {rel}; it was retired because {retired.pop(rel)['reason']}")
    for rel in sorted(retire):
        retired[rel] = {'sha256': previous[rel], 'reason': because}
        print(f'specification: retired {rel} {previous[rel]}: {because}')
    return frozen, dict(sorted(retired.items()))


def write_lock(lock_file, lock, retired):
    """A lock that records a retirement is format 3. Any other lock is written as
    before, so it stays readable by a plugin that predates retirement."""
    if retired or 'retired' in lock:
        lock.pop('retired', None)
        lock['lockFormat'] = 3 if retired else 2
        if retired:
            lock['retired'] = retired
    with lock_file.open('w', encoding='utf-8', newline='\n') as out:
        out.write(json.dumps(lock, indent=2) + '\n')


def input_report(root, doc, identity, spec=None, closure=False):
    """Read-only locked set, including old locks and newly computed dependencies."""
    root = Path(root).resolve()
    packet, lock_file = packet_paths(root, spec)
    lock = json.loads(lock_file.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    validate_lock_maps(lock)
    inputs = packet_inputs.Inputs(root, doc, closure, allow_missing=True, frozen=lock.get('harness', {}))
    checks = [check['id'] for check in doc['checks']]
    for path, kind in ((packet, 'packet'), (lock_file, 'lock'),
                       (root / BASELINE, 'baseline'), (root / '.fluxpoint-gates.json', 'gates')):
        for cid in checks:
            inputs.add(path, kind, cid)
    for rel in identity.get('references', {}):
        for cid in checks:
            inputs.add(inputs.path(rel), 'references', cid)
    inputs.warnings.update(untracked_message(rel, root) for rel in inputs.untracked())
    rows = inputs.rows()
    for row in rows:
        row['frozen'] = (row['path'] in lock.get('harness', {})
                         or any(r['kind'] in ('packet', 'lock', 'baseline', 'gates', 'references')
                                for r in row['reasons']))
    return inputs, {'version': 1, 'packet': packet.relative_to(root).as_posix(),
                    'closure': closure, 'inputs': rows,
                    'retired': [dict(path=rel, **entry) for rel, entry in sorted(lock.get('retired', {}).items())],
                    'warnings': sorted(inputs.warnings)}


def planned_touches(inputs, report, paths):
    conflicts = []
    for query in paths:
        rel = inputs.rel(inputs.path(query))
        held = [row for row in report['inputs']
                if rel == '.' or row['path'] == rel or row['path'].startswith(rel.rstrip('/') + '/')]
        ambient = (Path(rel).name in ('conftest.py', '__init__.py', 'pytest.ini', 'tox.ini',
                                      'setup.cfg', 'pyproject.toml', 'package.json')
                   or any(Path(rel).name == prefix + suffix for prefix in ('vite.config', 'vitest.config')
                          for suffix in packet_inputs.JS_SUFFIXES))
        if ambient:
            parent = Path(rel).parent
            held += [row for row in report['inputs'] if Path(row['path']).is_relative_to(parent)
                     and row not in held]
        if held:
            conflicts.append({'path': rel, 'inputs': held,
                              'checks': sorted({cid for row in held for cid in row['checks']})})
    return {'touches': paths, 'conflicts': conflicts, 'warnings': report.get('warnings', []),
            'scope': 'Declared paths only, not edit permission or evidence; live Stop and run recording still check drift.'}


def harness_record(root, spec=None):
    """Name the harness present when a run is recorded, separately from its spec."""
    packet_file, lock_file = packet_paths(root, spec)
    lock = json.loads(lock_file.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    expected = lock.get('harness', {})
    if not isinstance(expected, dict):
        raise ValueError('lock harness must be a map of paths to SHA-256 digests')
    doc = json.loads(packet_file.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    inputs = packet_inputs.Inputs(root, doc, allow_missing=True, frozen=expected)
    current = inputs.hashes()
    for rel in expected:
        in_repo(rel, 'locked harness input')
        path = Path(root) / rel
        if path.exists():
            repo_file(root, rel, 'locked harness input')
        current[rel] = digest(path)
    changed = sorted(rel for rel in set(current) | set(expected)
                     if current.get(rel) != expected.get(rel))
    fingerprint = hashlib.sha256(json.dumps(current, sort_keys=True,
                                            separators=(',', ':')).encode('utf-8')).hexdigest()
    return {'sha256': fingerprint, 'files': current, 'changedPaths': changed}


def strict_harness(root, spec=None):
    """Refuse drift in the exact checkout/snapshot where a gate runs."""
    changed = harness_record(root, spec)['changedPaths']
    if changed:
        raise ValueError('locked harness inputs changed: ' + ', '.join(changed)
                         + '; review and authorize a --lock-harness ruling before verification')


LOCK_ONLY = ('harness', 'lockFormat', 'retired')  # Lock fields outside the compared identity.


def validate_lock_maps(lock):
    if 'lockFormat' in lock and (type(lock['lockFormat']) is not int or lock['lockFormat'] not in (2, 3)):
        raise ValueError('unsupported specification lock format')
    for key in ('references', 'harness'):
        values = lock.get(key, {})
        if (not isinstance(values, dict)
                or any(not isinstance(rel, str) or not isinstance(sha, str)
                       or not re.fullmatch(r'[0-9a-f]{64}', sha)
                       for rel, sha in values.items())):
            raise ValueError(f'lock {key} must be a map of repository paths to SHA-256 digests')
        for rel in values:
            in_repo(rel, f'lock {key}')
    if 'retired' in lock:
        retired = lock['retired']
        if (lock.get('lockFormat') != 3 or not isinstance(retired, dict) or not retired
                or any(not isinstance(rel, str) or not isinstance(entry, dict) or set(entry) != {'sha256', 'reason'}
                       or not isinstance(entry['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', entry['sha256'])
                       or not isinstance(entry['reason'], str) or not entry['reason']
                       or entry['reason'] != ' '.join(entry['reason'].split())
                       for rel, entry in retired.items())):
            raise ValueError('lock retired must map each retired path to its last sha256 and a one-line reason, '
                             'under lockFormat 3')
        for rel in retired:
            in_repo(rel, 'lock retired')
            if rel in lock.get('harness', {}):
                raise ValueError(f'lock retired path {rel!r} is still frozen in the harness map')


def relock_harness(root, doc, spec, gate):
    """Re-freeze check code only after its declared gate passed at this HEAD."""
    import attest
    gates, findings = attest.load_gates(root)
    if findings:
        raise ValueError('; '.join(findings))
    if not gate or gate not in gates:
        raise ValueError('--lock-harness requires --gate naming a declared local gate')
    head = attest.head_sha(root)
    try:
        rows = attest.read(root)
    except SystemExit as e:
        raise ValueError(str(e)) from e
    if not head or not any(isinstance(row, dict) and row.get('gate') == gate
                           and type(row.get('exit')) is int and row['exit'] == 0
                           and row.get('headSha') == head
                           and row.get('treeSha', head) == head
                           and row.get('commandSha') == attest.sha(gates[gate])
                           for row in rows):
        raise ValueError(f"--lock-harness requires an attested exit 0 for gate {gate!r} at HEAD")
    _, lock_file = packet_paths(root, spec)
    lock = json.loads(lock_file.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    current, retired = freeze_harness(root, doc, spec)
    previous = lock.get('harness', {})
    changes = sorted(rel for rel in set(current) | set(previous)
                     if current.get(rel) != previous.get(rel))
    lock['harness'] = current
    write_lock(lock_file, lock, retired)
    for rel in changes:
        print(f'specification: harness changed {rel}: {previous.get(rel)} -> {current.get(rel)}')
    print(f'specification: locked harness after {gate} at {head}; {len(changes)} changed path(s)')


# A graph file declares its packet and its contracts in its header. Only
# lines outside fenced blocks count, so an IR string or a quoted example
# can never redirect the compiler.
HEADER = re.compile(r'^(SPEC|CONTRACTS):[ \t]*(\S[^\r\n]*?)[ \t]*\r?$', re.M)
FENCE = re.compile(r'^```.*?^```[ \t]*\r?$', re.M | re.S)


def headers(text):
    """The SPEC: and CONTRACTS: declarations of a graph file.

    Two different values for one key is an error rather than first-wins:
    which packet a campaign is held to must not depend on reading order.
    """
    out = {}
    for key, value in HEADER.findall(FENCE.sub('', text)):
        if key in out and out[key] != value:
            raise ValueError(f'{key}: declared twice ({out[key]!r} and {value!r})')
        out[key] = value
    return out


def graph_headers(path):
    """headers() of a graph file, or {} when there is no such file."""
    path = Path(path)
    return headers(path.read_text(encoding='utf-8')) if path.is_file() else {}


def in_repo(rel, what):
    """A header path, checked: relative, inside the repository."""
    p = Path(rel)
    if (p.is_absolute() or rel.startswith(('/', '\\')) or '..' in p.parts
            or '\\' in rel or '\0' in rel or re.match(r'^[A-Za-z]:', rel)):
        raise ValueError(f'{what} {rel!r} must be a path inside the repository, '
                         'relative to its root')
    return p


def canonical(spec):
    """A SPEC: path as one spelling: repo-relative, '/'-separated, no './'.

    `SPEC: ./specs/rollout.json` and `SPEC: specs/rollout.json` name one
    packet; comparing their text would refuse a run recorded against the
    packet it was compiled with.
    """
    if spec is None:
        return None
    return '/'.join(in_repo(spec, 'SPEC:').parts)


def packet_paths(root, spec=None):
    """(packet, lock) for a packet path; the default pair when spec is None.

    The lock sits beside its packet and is named after it, so a campaign
    that keeps its packet at a path of its own gets a lock of its own too:
    `.fluxpoint-spec.json` locks into `.fluxpoint-spec-lock.json`, and
    `.fluxpoint-spec.rollout.json` into `.fluxpoint-spec.rollout-lock.json`.
    """
    root = Path(root)
    if spec is None or canonical(spec) == SPEC:
        return root / SPEC, root / LOCK
    rel = Path(canonical(spec))
    if rel.suffix != '.json':
        raise ValueError(f'SPEC: {spec!r} must name a .json packet')
    return root / rel, root / rel.with_name(rel.name[:-len('.json')] + '-lock.json')


def declared_packets(root):
    """Every packet the root's state and graph files declare, plus the default.

    WORK.md, LOOP.md and GRAPH.*.md are where a campaign names its packet;
    a lock beside any of them makes the campaign a locked one.
    """
    root = Path(root)
    specs = [None]
    seen = {packet_paths(root)[0].resolve()}
    for f in [root / 'WORK.md', root / 'LOOP.md'] + sorted(root.glob('GRAPH.*.md')):
        try:
            s = graph_headers(f).get('SPEC')
        except (OSError, ValueError):
            continue
        if s:
            try:
                packet = packet_paths(root, s)[0].resolve()
            except ValueError:
                if s not in specs:
                    specs.append(s)  # Callers handle malformed declarations per packet.
                continue
            if packet not in seen:
                specs.append(s)
                seen.add(packet)
    return specs


def locked(root):
    """True when any declared packet has its lock."""
    for s in declared_packets(root):
        try:
            if packet_paths(root, s)[1].exists():
                return True
        except ValueError:
            continue
    return False


def required(root):
    root = Path(root)
    work = root / 'WORK.md'
    return ((root / SPEC).exists() or (root / LOCK).exists()
            or (work.exists() and re.search(r'^SPEC:[ \t]*\.fluxpoint-spec\.json[ \t]*$',
                                           work.read_text(encoding='utf-8'), re.M)))


def load(root, locked=True, spec=None, snapshots=None, allow_missing_inputs=False):
    root = Path(root)
    packet_file, lock_file = packet_paths(root, spec)
    if locked and snapshots is not None:
        raise ValueError('projected file snapshots cannot be treated as a locked packet')
    snapshot = file_snapshot(root, packet_file, snapshots)
    doc = json.loads(snapshot.decode('utf-8'), object_pairs_hook=unique_keys)
    errors = validate(doc)
    identity = {'version': 1, 'sha256': hashlib.sha256(snapshot).hexdigest(),
                'proofBaselineSha256': digest(root / BASELINE)}
    if not errors:
        doc, references = resolve_text(root, doc, snapshots)
        if references:
            identity['references'] = references
        if doc.get('restartPins'):
            prefix = restart_prefix(doc, identity['sha256'])
            identity['restartPrefixSha256'] = hashlib.sha256(prefix).hexdigest()
        # Validate explicit dependencies even before a harness is frozen.
        harness_inputs(root, doc, allow_missing=locked or allow_missing_inputs, closure=False)
        ids = {oid for check in doc['checks'] for oid in check.get('obligations', [])}
        if ids:
            module = importlib.util.spec_from_file_location('spec_guard', Path(__file__).with_name('spec-guard.py'))
            guard = importlib.util.module_from_spec(module)
            module.loader.exec_module(guard)
            observed, _ = guard.scan(str(root))
            for oid in sorted(ids - observed.keys()):
                errors.append('unknown or unsupported obligation: ' + oid)
            identity['obligations'] = {oid: observed[oid]['statementSha'] for oid in sorted(ids & observed.keys())}
    if locked:
        lock = json.loads(lock_file.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
        if not isinstance(lock, dict):
            raise ValueError('spec lock must be an object')
        validate_lock_maps(lock)
        if identity.get('references') and 'references' not in lock:
            errors.append('lock has no references map (written before 1.44.0); review '
                          + ', '.join(sorted(identity['references'])) + ' and re-lock')
        else:
            for rel in sorted(set(lock.get('references', {})) | set(identity.get('references', {}))):
                if lock.get('references', {}).get(rel) != identity.get('references', {}).get(rel):
                    errors.append(f'a file the packet points into changed since lock: {rel}')
        if {k: v for k, v in lock.items() if k not in LOCK_ONLY} != identity:
            errors.append('spec, obligation or proof baseline changed since lock; review the change and re-lock')
    if errors:
        raise ValueError('; '.join(errors))
    return doc, identity


def recording_identity(root, claimed, spec=None):
    """Verify a record's packet without inventing coverage absent from old locks.

    Legacy acceptance requires exact packet, baseline and obligation identities.
    Reference bytes were never bound by that format; retain that limitation in
    both the artifact and Evidence instead of claiming a modern identity.
    """
    _, current = load(root, locked=False, spec=spec, allow_missing_inputs=True)
    _, lock_file = packet_paths(root, spec)
    lock = json.loads(lock_file.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
    if not isinstance(lock, dict): raise ValueError('spec lock must be an object')
    validate_lock_maps(lock)
    locked_identity = {k: v for k, v in lock.items() if k not in LOCK_ONLY}
    old_current = {k: v for k, v in current.items() if k != 'references'}
    legacy_lock = 'references' not in lock and bool(current.get('references')) and locked_identity == old_current
    if locked_identity != current and not legacy_lock:
        raise ValueError('spec, obligation, reference or proof baseline changed since lock; review and re-lock')
    if claimed == current and not legacy_lock:
        return current, {'references': 'bound', 'lockFormat': lock.get('lockFormat', 1)}
    if current.get('references') and isinstance(claimed, dict) and 'references' not in claimed and claimed == old_current:
        return current, {'references': 'uncovered-legacy', 'paths': sorted(current['references']),
                         'lockFormat': lock.get('lockFormat', 1)}
    raise ValueError('run specification differs from the locked packet')


def run_checks(root, doc, stack):
    failed = False
    checks = doc['checks']
    if any(c['kind'] in ('model', 'proof') for c in checks):
        checks = [{'id': 'spec-proof-ratchet', 'timeoutSeconds': 60,
                   'argv': [sys.executable, str(Path(__file__).with_name('proof-guard.py')),
                            '--check', '--require-armed']}] + checks
    for check in checks:
        for key in ('witness', 'argv'):
            if key not in check:
                continue
            argv = [sys.executable if v == '{python}' else v for v in check[key]]
            print(f"specification: {check['id']} {key}: {json.dumps(argv)}", flush=True)
            process, job = None, None
            try:
                try:
                    env = dict(os.environ, PYTHONIOENCODING='utf-8', FPL_SPEC_STACK=json.dumps(stack))
                    if os.name == 'nt':
                        job = win_checked(kernel.CreateJobObjectW(None, None))
                        limits = ExtendedJobLimits()
                        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
                        win_checked(kernel.SetInformationJobObject(job, 9, C.byref(limits), C.sizeof(limits)))
                        process = subprocess.Popen(
                            [sys.executable, '-I', '-S', '-c', CHECK_LAUNCHER, json.dumps(argv)],
                            cwd=root, env=env, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
                        handle = win_checked(kernel.OpenProcess(0x0101, False, process.pid))
                        try:
                            win_checked(kernel.AssignProcessToJobObject(job, handle))
                        finally:
                            win_checked(kernel.CloseHandle(handle))
                        process.stdin.write(b'1')
                        process.stdin.close()
                    else:
                        process = subprocess.Popen(argv, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                                   start_new_session=True)
                    code = process.wait(timeout=check['timeoutSeconds'])
                finally:
                    pending_error = sys.exc_info()[1]
                    try:
                        try:
                            if job is not None:
                                win_checked(kernel.TerminateJobObject(job, 125))
                                info = JobAccounting()
                                deadline = time.monotonic() + 5
                                while True:
                                    win_checked(kernel.QueryInformationJobObject(job, 1, C.byref(info), C.sizeof(info), None))
                                    if info.ActiveProcesses == 0:
                                        break
                                    if time.monotonic() >= deadline:
                                        raise OSError('check job did not drain within five seconds')
                                    time.sleep(0.01)
                            elif process is not None and os.name != 'nt':
                                try:
                                    os.killpg(process.pid, signal.SIGKILL)
                                except ProcessLookupError:
                                    # An already empty group has nothing left to terminate.
                                    pass
                        finally:
                            try:
                                if job is not None:
                                    win_checked(kernel.CloseHandle(job))
                            finally:
                                if process is not None:
                                    try:
                                        if process.stdin is not None and not process.stdin.closed:
                                            process.stdin.close()
                                    finally:
                                        if process.poll() is None:
                                            process.kill()
                                        process.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired) as e:
                        prior = f'{pending_error}; ' if pending_error else ''
                        raise ValueError(f'{prior}check cleanup failed; stopping remaining checks: {e}') from e
            except (OSError, subprocess.TimeoutExpired) as e:
                print(f"specification: {check['id']} could not complete: {e}", file=sys.stderr)
                failed = True
                continue
            print(f"specification: {check['id']} {key} exit {code}", flush=True)
            failed |= code != 0
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', default='.')
    parser.add_argument('--if-present', action='store_true')
    parser.add_argument('--spec', help='packet path relative to --root (default ' + SPEC + ')')
    parser.add_argument('--graph', help="a graph file whose SPEC: header names the packet")
    parser.add_argument('--gate', help='declared gate whose attested pass permits --lock-harness')
    parser.add_argument('--check-identity', help='expected SHA-256 of the canonical compiled identity (with --check)')
    pins = parser.add_mutually_exclusive_group()
    pins.add_argument('--plugin-pin', help='expected compiler installation identity as JSON')
    pins.add_argument('--plugin-pin-b64', help='the same identity as base64 of its JSON')
    parser.add_argument('--closure', action='store_true', help='include computed test-support closure in --inputs')
    parser.add_argument('--strict-harness', action='store_true', help='refuse locked harness drift at this root before and after checks')
    parser.add_argument('--retire', action='append', default=[], metavar='PATH',
                        help='with --lock, remove a frozen path the packet no longer reaches; repeatable, needs --because')
    parser.add_argument('--because', metavar='REASON', help='decision id or reason recorded in the lock for every --retire')
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--lock', action='store_true')
    action.add_argument('--lock-harness', action='store_true')
    action.add_argument('--check', action='store_true')
    action.add_argument('--run', action='store_true')
    action.add_argument('--restart-prefix', action='store_true', help='emit the verified SessionStart prefix as UTF-8')
    action.add_argument('--inputs', action='store_true', help='report locked input paths and reasons as JSON')
    action.add_argument('--touches', nargs='+', metavar='PATH', help='refuse planned edits to locked inputs (exit 4)')
    action.add_argument('--reach', nargs='+', metavar='PATH_OR_MODULE', help='report locked checks importing these modules')
    args = parser.parse_args()
    root = Path(args.root).resolve()
    try:
        if args.plugin_pin or args.plugin_pin_b64:
            import plugin_identity
            expected_plugin = (plugin_identity.decode(args.plugin_pin_b64) if args.plugin_pin_b64
                               else json.loads(args.plugin_pin))
            plugin_identity.verify(expected_plugin)
            if expected_plugin != plugin_identity.current():
                raise ValueError('PLUGIN-PIN: specification helper differs from the compiled installation')
        if args.check_identity and (not args.check or not re.fullmatch(r'[0-9a-f]{64}', args.check_identity)):
            raise ValueError('--check-identity requires --check and a SHA-256 hex digest')
        because = ' '.join((args.because or '').split())
        if (args.retire or args.because is not None) and not args.lock:
            raise ValueError('--retire and --because are only for --lock')
        if args.retire and not because:
            # A path that leaves the lock without a stated reason leaves no trace of why.
            raise ValueError('--retire requires --because <decision id or reason>')
        if args.because is not None and not args.retire:
            raise ValueError('--because is only for --retire')
        retire = sorted({'/'.join(in_repo(rel, '--retire').parts) or rel for rel in args.retire})
        spec = args.spec
        if not spec and not args.graph and (args.run or args.restart_prefix):
            # Without --spec or --graph the runner reads the state file's own
            # header: the scaffolded harness runs `--run --if-present`, and a
            # WORK.md declaring SPEC: specs/x.json was reported as "a legacy
            # loop without a spec" and checked nothing. --lock and --check
            # keep the default packet: a flow that just wrote
            # .fluxpoint-spec.json locks that file, not another one.
            for cand in ('WORK.md', 'LOOP.md'):
                if (root / cand).is_file():
                    spec = graph_headers(root / cand).get('SPEC')
                    if spec:
                        break
        if args.graph:
            declared = graph_headers(root / args.graph).get('SPEC')
            if spec and declared and canonical(spec) != canonical(declared):
                raise ValueError(f'--spec {spec} contradicts {args.graph}, which declares SPEC: {declared}')
            spec = spec or declared
        if args.if_present and not args.run:
            raise ValueError('--if-present is only for the legacy harness runner')
        if args.if_present and not spec and not required(root):
            print('specification: legacy loop without a spec; no requirements checked')
            return 0
        if args.strict_harness and not (args.check or args.run):
            raise ValueError('--strict-harness is only for --check or --run')
        packet_file, lock_path = packet_paths(root, spec)
        if args.restart_prefix:
            sys.stdout.buffer.write(read_restart_prefix(root, spec))
            return 0
        doc, identity = load(root, locked=not args.lock, spec=spec)
        if args.check_identity:
            actual = hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
            if actual != args.check_identity:
                raise ValueError('packet differs from the exact compiled identity; review and recompile before continuing')
        name = packet_file.relative_to(root).as_posix()
        if args.gate and not args.lock_harness:
            raise ValueError('--gate is only for --lock-harness')
        if args.closure and not args.inputs:
            raise ValueError('--closure is only for --inputs; --touches and --reach always include closure')
        if args.inputs or args.touches or args.reach:
            inputs, report = input_report(root, doc, identity, spec,
                                          closure=args.closure or bool(args.touches or args.reach))
            if args.touches:
                report = planned_touches(inputs, report, args.touches)
            elif args.reach:
                report = inputs.reach(args.reach)
            print(json.dumps(report, indent=2))
            return 4 if args.touches and report['conflicts'] else 0
        if args.lock_harness:
            relock_harness(root, doc, spec, args.gate)
            return 0
        if args.lock:
            frozen, retired = freeze_harness(root, doc, spec, identity.get('references', {}), retire, because)
            write_lock(lock_path, dict(identity, harness=frozen, lockFormat=2), retired)
            print(f"specification: locked {name} {identity['sha256']}; checks have not run")
            return 0
        if args.strict_harness:
            strict_harness(root, spec)
        print(f"specification: validated {name} {identity['sha256']}", flush=True)
        lock = json.loads(lock_path.read_text(encoding='utf-8'), object_pairs_hook=unique_keys)
        for rel, entry in sorted(lock.get('retired', {}).items()):
            print(f"specification: retired {rel} {entry['sha256']}: {entry['reason']}", flush=True)
        for check in doc['checks']:
            scope = check['scope']
            if 'scopeRef' not in check and re.fullmatch(r'[^\s#]+\.[a-zA-Z0-9]+', scope):
                print(f"specification: warning: check {check['id']} scope is a bare path; "
                      'use path#/pointer to bind its text', file=sys.stderr)
        # A warning here and a refusal at --lock: an unstaged scratch file must not turn a gate red.
        live = packet_inputs.Inputs(root, doc, closure=False, allow_missing=True)
        for rel in untracked_inputs(root, live, spec, {**identity.get('references', {}), **lock.get('harness', {})}):
            print('specification: warning: ' + untracked_message(rel, root), file=sys.stderr)
        if args.run:
            stack = json.loads(os.environ.get('FPL_SPEC_STACK', '[]'))
            if not strings(stack, nonempty=False) or str(root) in stack:
                raise ValueError('recursive specification check or invalid check stack')
            result = run_checks(root, doc, stack + [str(root)])
            _, after = load(root, spec=spec)
            if args.strict_harness:
                strict_harness(root, spec)
            if after != identity:
                raise ValueError('spec, obligation or proof baseline changed during checks')
            return result
        return 0
    except (OSError, ValueError, TypeError) as e:
        print(f'specification: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
