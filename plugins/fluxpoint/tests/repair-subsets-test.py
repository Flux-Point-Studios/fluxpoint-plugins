#!/usr/bin/env python3
"""Exercise subset diagnosis through the real checker command on Git patches."""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPTS = PLUGIN / 'scripts'
sys.path.insert(0, str(SCRIPTS))
spec = importlib.util.spec_from_file_location('subset_compiler', SCRIPTS / 'compile-graph.py')
compiler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compiler)


class Subsets(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / 'consumer'
        self.root.mkdir()
        self.git('init', '-q')
        for key in 'abcde':
            (self.root / key).write_text('0\n')
        self.git('add', '.')
        self.git('-c', 'user.name=fixture', '-c', 'user.email=t@example.test',
                 'commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD').decode().strip()
        self.context = dict(base=self.base, round=2, targetClasses=[], subsetAttempts=16,
                            patches=[self.patch(k, k) for k in 'abcd'],
                            integrated=self.patch('_integration', 'abcd'))

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], check=True, capture_output=True).stdout

    def patch(self, item, changed, round_=2):
        for key in changed:
            (self.root / key).write_text('1\n')
        data = self.git('diff', '--binary', '--', '.')
        self.git('restore', '.')
        path = self.tmp / f'{item}-{round_}-{"".join(changed).replace("/", "-")}.diff'
        path.write_bytes(data)
        return dict(item=item, round=round_, patch=str(path), patchSha256=hashlib.sha256(data).hexdigest())

    def invoke(self, command='test "$(cat a)$(cat c)" != 11', control='test -f a', env=None):
        ctx_file = self.tmp / 'context.json'
        ctx_file.write_text(json.dumps(self.context))
        p = subprocess.run([sys.executable, str(SCRIPTS / 'repair-replay.py'),
                            '--root', str(self.root), '--context', str(ctx_file), '--defect-class', 'interaction',
                            '--control', control, '--command', command], capture_output=True, text=True, env=env)
        self.assertEqual(self.git('rev-parse', 'HEAD').decode().strip(), self.base)
        self.assertEqual(self.git('status', '--porcelain'), b'')
        return p

    def diagnosis(self, *args):
        p = self.invoke(*args)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)['originEvidence']['subsetDiagnosis']

    def test_real_combination_across_halves_preserves_checked_tree_and_ruling(self):
        self.context['patches'].insert(0, self.patch('a', 'e', 1))
        p = self.invoke()
        self.assertEqual(p.returncode, 0, p.stderr)
        result = json.loads(p.stdout)
        self.assertEqual(result['origin'], 'cross-slice')
        receipt = result['originEvidence']['subsetDiagnosis']
        self.assertEqual(receipt['integratedTree'], receipt['composedTree'])
        self.assertEqual((receipt['status'], receipt['reproducingMembers']), ('interaction', ['a', 'c']))
        self.assertTrue(receipt['oneMinimal'])
        self.assertEqual([(r['item'], r['round']) for r in receipt['members']], [(k, 2) for k in 'abcd'])
        self.assertTrue(any(r['members'] == ['a', 'c'] and r['status'] == 'reproduced'
                            and r['result'].startswith('exit 1') and r['controlResult'].startswith('exit 0')
                            and r['tree'] for r in receipt['attempts']))

    def test_singleton_uses_current_individual_witness(self):
        receipt = self.diagnosis('test "$(cat b)" != 1')
        self.assertEqual((receipt['status'], receipt['reproducingMembers']), ('single-slice', ['b']))
        self.assertEqual(receipt['attempts'], [])

    def test_user_diff_prefix_cannot_redirect_subset_patches_to_root_twins(self):
        (self.root / 'src').mkdir()
        for k in 'abcd':
            (self.root / 'src' / k).write_text('0\n')
        self.git('add', '.')
        self.git('-c', 'user.name=fixture', '-c', 'user.email=t@example.test',
                 'commit', '-qm', 'distinct root and nested switches')
        self.context['base'] = self.base = self.git('rev-parse', 'HEAD').decode().strip()
        self.context['patches'] = [self.patch(k, ['src/' + k]) for k in 'abcd']
        self.context['integrated'] = self.patch('_integration', ['src/' + k for k in 'abcd'])
        env = dict(os.environ, GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='diff.noprefix',
                   GIT_CONFIG_VALUE_0='true')
        p = self.invoke(command='test "$(cat src/a)$(cat src/c)" != 11', env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        receipt = json.loads(p.stdout)['originEvidence']['subsetDiagnosis']
        self.assertEqual(receipt['reproducingMembers'], ['a', 'c'])
        self.assertEqual(receipt['status'], 'interaction')

    def test_diagnostic_git_cannot_write_the_callers_alternate_index(self):
        alt = self.tmp / 'caller.index'
        alt.write_bytes((self.root / '.git/index').read_bytes())
        before = alt.read_bytes()
        p = self.invoke(env=dict(os.environ, GIT_INDEX_FILE=str(alt)))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)['originEvidence']['subsetDiagnosis']['status'], 'interaction')
        self.assertEqual(alt.read_bytes(), before)

    def test_limit_and_failed_control_do_not_blame_a_slice(self):
        self.context['subsetAttempts'] = 1
        receipt = self.diagnosis()
        self.assertEqual(len(receipt['attempts']), 1)
        self.assertEqual(receipt['status'], 'unresolved')
        self.assertFalse(receipt['oneMinimal'])
        self.context['subsetAttempts'] = 16
        # Fail the control for every double/triple. Base, individual and all
        # four remain valid origin observations.
        receipt = self.diagnosis('test "$(cat a)$(cat c)" != 11',
                                 'n=$(cat a b c d | tr -cd 1 | wc -c); test "$n" -lt 2 || test "$n" -eq 4')
        self.assertEqual(receipt['status'], 'unresolved')
        self.assertTrue(all(r['status'] == 'inconclusive' for r in receipt['attempts']))

    def test_merge_resolution_and_base_failure_stay_unattributed(self):
        self.context['integrated'] = self.patch('_integration', 'abcde')
        receipt = self.diagnosis()
        self.assertNotEqual(receipt['integratedTree'], receipt['composedTree'])
        self.assertEqual(receipt['status'], 'unresolved')
        self.assertNotIn('reproducingMembers', receipt)
        self.assertIn('launch base', self.diagnosis('exit 1')['reason'])

    def test_conflict_invalid_digest_and_default_behavior(self):
        self.context['patches'][1] = self.patch('b', 'a')
        receipt = self.diagnosis()
        self.assertEqual(receipt['status'], 'unresolved')
        self.assertIn('composition failed', receipt['reason'])
        self.context['patches'][1]['patchSha256'] = '0' * 64
        p = self.invoke()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('digest changed', p.stderr)
        del self.context['subsetAttempts']
        p = self.invoke()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn('subsetDiagnosis', json.loads(p.stdout)['originEvidence'])


class GraphOption(unittest.TestCase):
    def test_option_is_scoped_and_budgeted_in_the_integrated_context(self):
        ir = compiler.extract_ir((PLUGIN / 'templates/WORK.repair.md').read_text())
        contracts = compiler.load_contracts(str(PLUGIN / 'contracts'))
        checker = next(n for n in ir['nodes'] if n.get('repeat'))
        self.assertNotIn('originContext.subsetAttempts', compiler.emit(ir, contracts))
        checker['repeat']['subsetAttempts'] = 8
        self.assertFalse(any('subsetAttempts' in f for f in compiler.validate(ir, contracts)))
        js = compiler.emit(ir, contracts)
        self.assertEqual(js.count('originContext.subsetAttempts = 8'), 1)
        self.assertIn('pending_n_check.push(...passed_n_check', js)
        for invalid in (True, None, 0, 17, '3'):
            checker['repeat']['subsetAttempts'] = invalid
            self.assertTrue(any('subsetAttempts' in f for f in compiler.validate(ir, contracts)))
        checker['repeat']['subsetAttempts'] = 4
        for changed in (dict(integrate=[]), dict(untilDryRounds=2)):
            malformed = copy.deepcopy(ir)
            rep = next(n['repeat'] for n in malformed['nodes'] if n.get('repeat'))
            if 'untilDryRounds' in changed:
                del rep['until']
            rep.update(changed)
            self.assertTrue(any('subsetAttempts' in f for f in compiler.validate(malformed, contracts)))


if __name__ == '__main__':
    unittest.main()
