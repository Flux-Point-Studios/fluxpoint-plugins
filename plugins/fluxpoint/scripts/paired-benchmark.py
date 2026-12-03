#!/usr/bin/env python3
"""Compare two Git commits with one fixture and re-evaluate the raw paired receipt."""
import argparse
import hashlib
import json
import math
import ntpath
import os
from pathlib import Path
import platform
import posixpath
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from process_tree import ProcessTree, remove_tree

ARMS = ('baseline', 'candidate')
MAX_STREAM = 256 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def object_pairs(pairs):
    obj = {}
    for key, value in pairs:
        require(key not in obj, 'duplicate JSON key: ' + key)
        obj[key] = value
    return obj


def parse(text):
    # json.loads also admits infinite values via numeric exponent overflow.
    value = json.loads(text, object_pairs_hook=object_pairs)
    canonical(value)
    return value


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(part)
    return value.hexdigest()


def fixture_digest(directory):
    rows = []
    for path in sorted(directory.rglob('*')):
        require(not path.is_symlink() and (path.is_dir() or path.is_file()),
                'fixture contains a link or special file: ' + str(path))
        rows.append([path.relative_to(directory).as_posix(),
                     bool(path.is_file() and path.stat().st_mode & 0o111),
                     None if path.is_dir() else file_digest(path)])
    return digest(canonical(rows).encode())


def read_manifest(path):
    raw = path.read_bytes()
    spec = parse(raw)
    fields = {'version', 'fixture', 'argv', 'pairs', 'warmupPairs', 'seed',
              'timeoutSeconds', 'expected', 'metrics'}
    require(isinstance(spec, dict) and set(spec) == fields, 'invalid manifest fields')
    require(type(spec['version']) is int and spec['version'] == 1, 'unsupported manifest version')
    for key, low, high in [('pairs', 1, 1000), ('warmupPairs', 0, 1000),
                           ('timeoutSeconds', 1, 3600), ('seed', 0, 2**63 - 1)]:
        require(type(spec[key]) is int and low <= spec[key] <= high, f'{key} must be an integer in [{low}, {high}]')
    argv = spec['argv']
    require(isinstance(argv, list) and argv and all(isinstance(s, str) and s and '\0' not in s for s in argv),
            'argv must be a nonempty list of arguments')
    require(any('{source}' in arg for arg in argv[1:]), 'argv must pass the selected {source} to the driver')
    require('{source}' not in argv[0], 'driver executable must be shared by both arms')
    require(isinstance(spec['metrics'], dict) and spec['metrics'] and
            all(k.strip() and isinstance(u, str) and u.strip() for k, u in spec['metrics'].items()),
            'metrics must map names to nonempty units')
    expected = spec['expected']
    require(isinstance(expected, dict) and set(expected) == set(ARMS) and
            all(isinstance(expected[a], dict) and expected[a] for a in ARMS), 'expected observations required for both arms')
    require(set(expected['baseline']) == set(expected['candidate']), 'observations must have the same declared keys')
    require(isinstance(spec['fixture'], str) and spec['fixture'], 'fixture path required')
    rel = Path(spec['fixture'])
    directory = path.parent / rel
    require(not rel.is_absolute() and '..' not in rel.parts and directory.is_dir() and
            directory.resolve() == directory, 'fixture must be a local directory without symlinks')
    return spec, digest(raw), directory


def git(repo, *args):
    # CI may mount the explicitly selected repository with a different owner.
    # Trust exactly this path for this invocation, without changing global config.
    command = ['git', '-c', 'safe.directory=' + repo.as_posix(), '-C', str(repo), *args]
    # Hooks can inherit the caller's real index/worktree. Git revision aliases
    # (replace refs) would also let source discovery and clone checkout disagree.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_NO_REPLACE_OBJECTS='1', GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=120, env=env)
    require(result.returncode == 0, result.stderr.decode(errors='replace').strip() or 'Git command failed')
    return result.stdout


def arm_identity(repo, ref):
    # Resolve once and always clone/check out the resulting commit, even if the input ref moves.
    commit = git(repo, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}').decode().strip()
    tree = git(repo, 'rev-parse', commit + '^{tree}').decode().strip()
    location = 'plugins/fluxpoint/plugin.json'
    version = None
    if git(repo, 'ls-tree', commit, '--', location):
        version = parse(git(repo, 'show', commit + ':' + location)).get('version')
        require(isinstance(version, str) and version.strip(), 'missing Fluxpoint plugin version')
    return {'commit': commit, 'tree': tree, 'pluginVersion': version}


def schedule(spec):
    rng = random.Random(spec['seed'])
    for phase, count in [('warmup', spec['warmupPairs']), ('measured', spec['pairs'])]:
        # Half of pairs lead with each arm; an odd leftover uses the seeded choice.
        leads = [0, 1] * (count // 2)
        if count % 2:
            leads.append(rng.randrange(2))
        rng.shuffle(leads)
        for pair, lead in enumerate(leads):
            for arm in (ARMS[lead], ARMS[1 - lead]):
                yield {'phase': phase, 'pair': pair, 'arm': arm}


def expand(argv, fixture, source, python=sys.executable):
    replacements = {'{python}': python, '{fixture}': str(fixture), '{source}': str(source)}
    return [re.sub(r'\{(?:python|fixture|source)\}', lambda m: replacements[m[0]], arg) for arg in argv]


def executable_path(argv, cwd):
    command = argv[0]
    if os.path.dirname(command):
        path = Path(cwd, command).resolve()
    else:
        path = shutil.which(command)
    require(path and Path(path).is_file(), 'driver executable missing: ' + command)
    return Path(path).resolve()


def sample_environment(root):
    env = {k: os.environ[k] for k in ('PATH', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT',
                                      'SystemDrive', 'LANG', 'LC_ALL') if k in os.environ}
    home = root / 'home'
    home.mkdir()
    temp = root / 'tmp'
    temp.mkdir()
    env.update(HOME=str(home), USERPROFILE=str(home), TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
               PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1', GIT_TERMINAL_PROMPT='0')
    return env


def capture(repo, identity, seed_fixture, root, spec, slot, executable_sha):
    fixture, source = root / 'fixture', root / 'source'
    shutil.copytree(seed_fixture, fixture)
    # A separate repository per observation isolates refs, ignored files, Git common-dir
    # memory and modifications made by an adapter. Preparation is outside its metrics.
    git(repo, '-c', 'safe.directory=' + (repo / '.git').as_posix(), 'clone',
        '--quiet', '--shared', '--no-checkout', '--', str(repo), str(source))
    git(source, '-c', 'advice.detachedHead=false', 'checkout', '--quiet', '--detach', identity['commit'])
    commit, tree_id = git(source, 'rev-parse', 'HEAD', 'HEAD^{tree}').decode().splitlines()
    require((commit, tree_id) == (identity['commit'], identity['tree']), 'checkout differs from selected revision')
    argv = expand(spec['argv'], fixture, source)
    argv[0] = str(executable_path(argv, fixture))
    require(file_digest(Path(argv[0])) == executable_sha, 'driver executable changed during capture')
    env = sample_environment(root)
    sample = dict(slot, argv=argv, cwd=str(fixture), source=str(source), sourceCommit=commit, sourceTree=tree_id)
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        tree = ProcessTree(argv, fixture, stdout, env=env, stderr=stderr)
        try:
            tree.resume()
            try:
                deadline = time.monotonic() + spec['timeoutSeconds']
                sample['exit'] = tree.proc.wait(timeout=spec['timeoutSeconds'])
                while tree.running():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, spec['timeoutSeconds'])
                    time.sleep(min(0.05, remaining))
                sample['timedOut'] = False
            except subprocess.TimeoutExpired:
                sample.update(exit=None, timedOut=True)
        finally:
            try:
                if tree.running():
                    tree.terminate()
                tree.proc.wait(timeout=5)
            finally:
                tree.close()
        for key, out in [('stdout', stdout), ('stderr', stderr)]:
            out.seek(0)
            raw = out.read(MAX_STREAM + 1)
            if len(raw) > MAX_STREAM:
                sample['error'] = f'{key} exceeds {MAX_STREAM} bytes'
            try:
                sample[key] = raw[:MAX_STREAM].decode('utf-8')
            except UnicodeDecodeError:
                sample[key] = raw[:MAX_STREAM].decode('utf-8', 'replace')
                sample['error'] = f'{key} contains invalid UTF-8'
    return sample


def observations(sample, spec):
    require(not sample.get('error'), sample.get('error'))
    require(sample.get('timedOut') is False, 'driver timed out')
    require(type(sample.get('exit')) is int and sample['exit'] == 0, 'driver exit ' + str(sample.get('exit')))
    obj = parse(sample['stdout'])
    require(isinstance(obj, dict) and set(obj) == {'workload', 'observations', 'metrics'},
            'stdout must contain workload, observations and metrics')
    require(isinstance(obj['workload'], dict) and obj['workload'], 'empty realized workload')
    require(canonical(obj['observations']) == canonical(spec['expected'][sample['arm']]),
            'incorrect observations for ' + sample['arm'])
    metrics = obj['metrics']
    require(isinstance(metrics, dict) and set(metrics) == set(spec['metrics']), 'metric names differ from manifest')
    for name, value in metrics.items():
        require(type(value) in (float, int) and math.isfinite(value), 'invalid metric ' + name)
    return obj


def finite_median(values):
    require(all(math.isfinite(v) for v in values), 'paired comparison exceeds the finite numeric range')
    middle = statistics.median(values)
    if not math.isfinite(middle):
        # The sum of the middle two finite values may overflow before halving.
        middle = 2 * statistics.median([v / 2 for v in values])
    return middle


def evaluate_samples(spec, samples):
    errors, matched, workload = [], {}, None
    expected = list(schedule(spec))
    require(isinstance(samples, list), 'missing raw samples')
    if len(samples) != len(expected):
        errors.append('incomplete or extra samples')
    for index, (slot, sample) in enumerate(zip(expected, samples)):
        try:
            require(isinstance(sample, dict) and all(canonical(sample.get(k)) == canonical(v) for k, v in slot.items()),
                    'sample order differs from seeded schedule')
            obj = observations(sample, spec)
            require(all(k in sample and canonical(sample[k]) == canonical(v) for k, v in obj.items()),
                    'stored values differ from raw driver output')
            actual = canonical(obj['workload'])
            if workload is None:
                workload = actual
            require(actual == workload, 'realized workload differs')
            if slot['phase'] == 'measured':
                matched.setdefault(slot['pair'], {})[slot['arm']] = obj['metrics']
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            errors.append(f'sample {index} ({slot["arm"]}): {exc}')
    summary = None
    if not errors:
        summary = {}
        try:
            for name, unit in spec['metrics'].items():
                baseline = [pair['baseline'][name] for pair in matched.values()]
                candidate = [pair['candidate'][name] for pair in matched.values()]
                deltas = [c - b for b, c in zip(baseline, candidate)]
                ratios = [c / b for b, c in zip(baseline, candidate) if b != 0]
                summary[name] = dict(unit=unit, baselineMedian=finite_median(baseline),
                                     candidateMedian=finite_median(candidate),
                                     medianPairedDelta=finite_median(deltas),
                                     medianPairedRatio=finite_median(ratios) if len(ratios) == len(baseline) else None)
            canonical(summary)
        except (ValueError, OverflowError) as exc:
            errors.append('metric summary: ' + str(exc))
            summary = None
    return {'valid': not errors, 'errors': errors, 'summary': summary}


def verify_receipt(report, spec, manifest_sha, fixture_sha, repo):
    require(isinstance(report, dict) and type(report.get('version')) is int and report['version'] == 1,
            'invalid receipt version')
    payload = dict(report)
    expected_sha = payload.pop('evidenceSha256', None)
    require(expected_sha == digest(canonical(payload).encode()), 'receipt digest differs from captured evidence')
    require(report['manifestSha256'] == manifest_sha and report['fixtureSha256'] == fixture_sha,
            'manifest or fixture identity differs')
    require(canonical(report['argv']) == canonical(spec['argv']), 'shared command differs from manifest')
    require(isinstance(report['arms'], dict) and set(report['arms']) == set(ARMS), 'invalid arm identities')
    for arm in ARMS:
        identity = report['arms'][arm]
        require(isinstance(identity, dict) and isinstance(identity.get('commit'), str) and
                re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', identity['commit']), 'invalid Git commit')
        require(arm_identity(repo, identity['commit']) == identity, 'Git identity mismatch for ' + arm)
    runtime = report['runtime']
    runtime_fields = {'platform', 'machine', 'pathStyle', 'pythonVersion', 'pythonExecutable',
                      'executable', 'executableSha256', 'gitVersion'}
    require(isinstance(runtime, dict) and set(runtime) == runtime_fields and
            all(isinstance(v, str) and v.strip() for v in runtime.values()) and
            re.fullmatch('[0-9a-f]{64}', runtime['executableSha256']), 'invalid captured runtime identity')
    require(runtime['pathStyle'] in ('posix', 'nt'), 'unsupported recorded path style')
    paths = ntpath if runtime['pathStyle'] == 'nt' else posixpath
    for key in ('repo', 'fixtureRoot'):
        require(isinstance(report[key], str) and paths.isabs(report[key]), 'missing recorded ' + key)
    require(all(paths.isabs(runtime[k]) for k in ('executable', 'pythonExecutable')), 'missing executable path')
    require(isinstance(report['samples'], list), 'missing raw samples')
    for sample in report['samples']:
        require(isinstance(sample, dict), 'invalid raw sample')
        if 'error' in sample and 'argv' not in sample:
            continue  # A failed checkout or spawn has no command receipt.
        cwd, source = sample['cwd'], sample['source']
        require(paths.isabs(cwd) and paths.basename(cwd) == 'fixture' and
                source == paths.join(paths.dirname(cwd), 'source'), 'invalid sample locations')
        identity = report['arms'][sample['arm']]
        require((sample['sourceCommit'], sample['sourceTree']) == (identity['commit'], identity['tree']),
                'sample checkout differs from arm identity')
        argv = expand(spec['argv'], cwd, source, runtime['pythonExecutable'])
        executable = runtime['executable']
        prefix = report['fixtureRoot'].rstrip(paths.sep) + paths.sep
        if paths.normcase(executable).startswith(paths.normcase(prefix)):
            executable = paths.join(cwd, paths.relpath(executable, report['fixtureRoot']))
        argv[0] = executable
        require(sample['argv'] == argv, 'executed argv differs from declared command')
        require(all(isinstance(sample.get(k), str) for k in ('stdout', 'stderr')), 'missing raw output')
    result = evaluate_samples(spec, report['samples'])
    for key in result:
        require(canonical(result[key]) == canonical(report.get(key)), f'recorded {key} differs from raw observations')
    return result


def publish(path, report):
    # Link a completed file into place. Two racing captures cannot replace one another.
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(report, out, indent=2, ensure_ascii=False, allow_nan=False)
            out.write('\n')
            out.flush()
        except BaseException:
            tmp.unlink()
            raise
    try:
        os.link(tmp, path)
    finally:
        tmp.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--repo', required=True, type=Path)
    parser.add_argument('--baseline')
    parser.add_argument('--candidate')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--output', type=Path)
    mode.add_argument('--evaluate', type=Path)
    args = parser.parse_args()
    repo = args.repo.resolve()
    try:
        spec, manifest_sha, fixture = read_manifest(args.manifest.resolve())
        fixture_sha = fixture_digest(fixture)
        if args.evaluate:
            require(not args.baseline and not args.candidate, 'evaluate reads commits from the receipt')
            result = verify_receipt(parse(args.evaluate.read_bytes()), spec, manifest_sha, fixture_sha, repo)
        else:
            require(args.baseline and args.candidate, 'capture requires baseline and candidate revisions')
            output = args.output.absolute()
            require(not output.exists() and not output.is_symlink(), 'output already exists')
            require(not output.resolve().is_relative_to(fixture), 'output must be outside the fixture')
            arms = {arm: arm_identity(repo, getattr(args, arm)) for arm in ARMS}
            exe = executable_path(expand(spec['argv'], fixture, repo), fixture)
            runtime = {'platform': platform.platform(), 'machine': platform.machine(), 'pathStyle': os.name,
                       'pythonVersion': platform.python_version(), 'pythonExecutable': sys.executable,
                       'executable': str(exe), 'executableSha256': file_digest(exe), 'gitVersion': git(repo, '--version').decode().strip()}
            report = {'version': 1, 'manifestSha256': manifest_sha, 'fixtureSha256': fixture_sha, 'arms': arms,
                      'repo': str(repo), 'fixtureRoot': str(fixture), 'argv': spec['argv'], 'runtime': runtime, 'samples': []}
            with tempfile.TemporaryDirectory(prefix='fluxpoint-paired-') as scratch:
                root = Path(scratch)
                seed = root / 'seed'
                shutil.copytree(fixture, seed, symlinks=True)
                require(fixture_digest(seed) == fixture_sha, 'fixture changed before capture')
                for slot in schedule(spec):
                    run = root / 'run'
                    run.mkdir()
                    try:
                        sample = capture(repo, arms[slot['arm']], seed, run, spec, slot, runtime['executableSha256'])
                        try:
                            sample.update(observations(sample, spec))
                        except (KeyError, TypeError, ValueError, OverflowError):
                            pass  # Preserve the raw failing output; evaluation explains it.
                    except (OSError, ValueError, subprocess.SubprocessError) as exc:
                        sample = dict(slot, error=str(exc))
                    finally:
                        remove_tree(run)
                    report['samples'].append(sample)
            result = evaluate_samples(spec, report['samples'])
            report.update(result)
            report['evidenceSha256'] = digest(canonical(report).encode())
            publish(output, report)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 0 if result['valid'] else 1
    except (OSError, ValueError, TypeError, KeyError, OverflowError, subprocess.SubprocessError) as exc:
        print(json.dumps({'valid': False, 'errors': [str(exc)], 'summary': None}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
