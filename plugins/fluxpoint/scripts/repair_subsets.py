"""Bounded diagnostic replays of ordered, digest-pinned repair slices."""
import hashlib
import os
from pathlib import Path
import subprocess


MAX_ATTEMPTS = 16


def freeze_patches(context, directory):
    """Copy each patch once. All observations use these exact bytes."""
    frozen = {}
    for index, row in enumerate([*context['patches'], context['integrated']]):
        path = Path(row['patch'])
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError('subset diagnosis requires regular absolute patch files')
        with path.open('rb') as stream:
            data = stream.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise ValueError('repair patch exceeds 16 MiB')
        if hashlib.sha256(data).hexdigest() != row.get('patchSha256'):
            raise ValueError('patch digest changed: ' + str(path))
        if row['patch'] in frozen:
            raise ValueError('duplicate versioned patch path: ' + str(path))
        copy = directory / str(index)
        copy.write_bytes(data)
        frozen[row['patch']] = str(copy)
    return frozen


def narrow(keys, cache, attempt, limit):
    """Try halves and complements, retaining only an observed failing set.

    A set is 1-minimal once every direct removal defended the observed case.
    Multiple unrelated failures and smaller nonmonotonic subsets may exist.
    """
    candidate = keys
    for key in keys:
        if cache[(key,)]:
            return (key,), True
    granularity = 2
    remaining = limit
    while len(candidate) > 1:
        size = len(candidate)
        parts = [candidate[i * size // granularity:(i + 1) * size // granularity]
                 for i in range(granularity)]
        complements = [tuple(k for k in candidate if k not in chunk) for chunk in parts]
        for subset in dict.fromkeys(parts + complements):
            if subset not in cache:
                if not remaining:
                    return candidate, False
                remaining -= 1
                cache[subset] = attempt(subset)
            if cache[subset] is True:
                candidate = subset
                granularity = min(len(candidate), max(2, granularity - 1))
                break
        else:
            if granularity == size:
                return candidate, all(cache.get(x) is False for x in complements)
            granularity = min(size, granularity * 2)
    return candidate, True


def diagnose(root, context, frozen, evidence, observe, directory):
    """Compare the actual integrated Git tree with the unmodified composition."""
    base = context['base']
    limit = context['subsetAttempts']
    latest = {}
    by_version = {}
    for row in evidence['rounds']:
        key = row['item']
        version = (key, row['round'])
        if version in by_version:
            raise ValueError('ambiguous complete patches for the same item and round')
        by_version[version] = row
        if key not in latest or row['round'] > latest[key]['round']:
            latest[key] = row
    keys = tuple(latest)
    receipt = dict(base=base, maxAttempts=limit, attempts=[], status='unresolved',
                   members=[{name: row[name] for name in ('item', 'round', 'patchSha256')}
                            for row in latest.values()],
                   integratedPatchSha256=context['integrated']['patchSha256'])
    if evidence['base']['reproduces']:
        receipt['reason'] = 'case already reproduces on launch base'
        return receipt

    # Commands only run against archives. The private object store/index builds
    # trees from the original commit even for a detached or linked checkout.
    repo = directory / 'objects.git'
    local_names = subprocess.check_output(['git', 'rev-parse', '--local-env-vars'], cwd=root,
                                          text=True).splitlines()
    git_env = {k: v for k, v in os.environ.items() if k not in local_names}
    subprocess.run(['git', 'clone', '--quiet', '--shared', '--bare', '--local',
                    '--', str(Path(root).resolve()), str(repo)], check=True, capture_output=True, env=git_env)

    def git(*argv):
        return subprocess.run(['git', '--git-dir=' + str(repo), *argv], check=True,
                              capture_output=True, env=git_env).stdout

    def tree(rows):
        git('read-tree', base)
        for row in rows:
            git('apply', '--cached', '--whitespace=nowarn', frozen[row['patch']])
        return git('write-tree').decode().strip()

    try:
        receipt['integratedTree'] = tree([context['integrated']])
        receipt['composedTree'] = tree(latest.values())
    except subprocess.CalledProcessError as exc:
        receipt['reason'] = 'patch composition failed: ' + exc.stderr.decode(errors='replace')[:500]
        return receipt
    if receipt['integratedTree'] != receipt['composedTree']:
        receipt['reason'] = 'the ordered component tree differs from the reviewed integration'
        return receipt

    def attempt(subset):
        row = dict(members=list(subset))
        receipt['attempts'].append(row)
        try:
            row['tree'] = tree(latest[k] for k in subset)
            # Reuse the same base-archive and git-apply path as every origin
            # observation; the checkout never runs in the private object store.
            patch = directory / 'subset.diff'
            patch.write_bytes(git('diff', '--cached', '--binary', '--no-renames',
                                  '--no-ext-diff', '--no-textconv', base, '--'))
            obs = observe(str(patch) if patch.stat().st_size else None)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as exc:
            row.update(status='inconclusive', reason=str(exc)[:500])
            return None
        row.update(status='reproduced' if obs['reproduces'] else 'defended',
                   result=obs['result'][:500], controlResult=obs['controlResult'][:500])
        return obs['reproduces']

    cache = {(): False, keys: True}
    cache.update({(k,): row['reproduces'] for k, row in latest.items()})
    if len(keys) == 1 and not cache[keys]:
        receipt['reason'] = 'identical singleton and integration trees gave different observations'
        return receipt
    observed, minimal = narrow(keys, cache, attempt, limit)
    receipt.update(status=('single-slice' if len(observed) == 1 else 'interaction') if minimal else 'unresolved',
                   reproducingMembers=list(observed), oneMinimal=minimal)
    if not minimal:
        receipt['reason'] = 'attempt bound or inconclusive control left direct removals unverified'
    return receipt
