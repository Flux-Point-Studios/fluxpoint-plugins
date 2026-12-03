#!/usr/bin/env python3
"""Run paired measurements and independent receipt evaluation on real Git revisions."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


CLI = Path(__file__).resolve().parents[1] / 'scripts' / 'paired-benchmark.py'

# Count actual record visits, a deterministic cost independent of clock noise.
# A second call in the same working directory fails even when stdout would otherwise match.
DRIVER = '''import json
from pathlib import Path
import sys

Path("trial-marker").touch(exist_ok=False)
source = Path(sys.argv[1])
mode = (source / "strategy").read_text().strip()
data = json.loads(Path("cases.json").read_text())
keys = data["queries"][:1] if mode == "smaller" else data["queries"]
records = data["records"]
values, visits = [], 0
for key in keys:
    if mode in ("scan", "double-scan"):
        for _ in range(2 if mode == "double-scan" else 1):
            for record in records:
                visits += 1
                if record == key:
                    break
        value = record
    else:
        visits += 1
        value = records[key]
    values.append((-1 if mode == "wrong" else value) + (100 if mode == "annotated" else 0))
if mode == "crash":
    print("fixture stopped before collecting its measurement", file=sys.stderr)
    sys.exit(4)
row = {"workload": {"queries": keys, "records": records},
       "observations": {"values": values},
       "metrics": {} if mode == "missing" else {"visits": visits}}
if mode == "zero":
    row["metrics"]["visits"] = 0
if mode == "nonfinite":
    row["metrics"]["visits"] = float("nan")
print(json.dumps(row))
'''


class PairedBenchmark(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix='fluxpoint-paired-')
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.repo = self.work / 'source checkout'
        self.fixture = self.work / 'fixture'
        self.repo.mkdir()
        self.fixture.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Benchmark fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        self.baseline = self.commit('scan')
        self.candidate = self.commit('index')
        self.manifest = self.work / 'benchmark.json'
        self.receipt = self.work / 'receipt.json'
        (self.fixture / 'driver.py').write_text(DRIVER, encoding='utf-8')
        self.write(self.fixture / 'cases.json', {'records': list(range(5)), 'queries': [2, 4]})
        self.plan = {
            'version': 1, 'fixture': 'fixture',
            'argv': ['{python}', '{fixture}/driver.py', '{source}'],
            'pairs': 2, 'warmupPairs': 1, 'seed': 42, 'timeoutSeconds': 15,
            'expected': {'baseline': {'values': [2, 4]}, 'candidate': {'values': [2, 4]}},
            'metrics': {'visits': 'records'},
        }
        self.write(self.manifest, self.plan)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, name):
        (self.repo / 'strategy').write_text(name, encoding='utf-8')
        self.git('add', 'strategy')
        self.git('commit', '-qm', name)
        return self.git('rev-parse', 'HEAD')

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value, indent=2), encoding='utf-8')

    def cli(self, *args, env=None):
        return subprocess.run([sys.executable, str(CLI), '--manifest', str(self.manifest),
                               '--repo', str(self.repo), *map(str, args)],
                              cwd=self.work, capture_output=True, text=True, timeout=60, env=env)

    def run_pair(self, candidate=None, baseline=None, output=None, valid=True, env=None):
        output = output or self.receipt
        p = self.cli('--baseline', baseline or self.baseline, '--candidate', candidate or self.candidate,
                     '--output', output, env=env)
        self.assertEqual(p.returncode, 0 if valid else 1, p.stdout + p.stderr)
        receipt = json.loads(output.read_text(encoding='utf-8'))
        self.assertIs(receipt['valid'], valid)
        if not valid:
            self.assertTrue(receipt['errors'])
            self.assertIsNone(receipt['summary'])
        return receipt

    def evaluate(self, path=None, valid=True):
        p = self.cli('--evaluate', path or self.receipt)
        self.assertEqual(p.returncode, 0 if valid else 1, p.stdout + p.stderr)
        if valid:
            return json.loads(p.stdout)
        return p

    def test_matched_runs_pin_provenance_measure_both_arms_and_replay(self):
        receipt = self.run_pair()
        self.assertFalse(receipt['errors'])
        self.assertRegex(receipt['fixtureSha256'], r'^[0-9a-f]{64}$')
        self.assertRegex(receipt['manifestSha256'], r'^[0-9a-f]{64}$')
        self.assertIn(self.baseline, json.dumps(receipt['arms']['baseline']))
        self.assertIn(self.candidate, json.dumps(receipt['arms']['candidate']))
        runtime = receipt['runtime']
        for field in ('platform', 'pythonVersion', 'gitVersion'):
            self.assertTrue(runtime[field])
        self.assertRegex(runtime['executableSha256'], r'^[0-9a-f]{64}$')
        samples = receipt['samples']
        schedule = [(s['phase'], s['pair'], s['arm']) for s in samples]
        expected = [(phase, pair, arm) for phase, pairs in [('warmup', 1), ('measured', 2)]
                    for pair in range(pairs) for arm in ('baseline', 'candidate')]
        self.assertCountEqual(schedule, expected)
        for sample in samples:
            self.assertEqual(sample['metrics']['visits'], 8 if sample['arm'] == 'baseline' else 2)
            self.assertEqual(sample['observations']['values'], [2, 4])
        self.assertFalse((self.fixture / 'trial-marker').exists())
        self.assertEqual(self.git('status', '--porcelain'), '')
        # The checkout can advance. Evaluation still binds the original two revisions.
        self.commit('double-scan')
        replay = self.evaluate()
        self.assertTrue(replay['valid'])
        self.assertEqual(replay['summary'], receipt['summary'])
        second = self.run_pair(output=self.work / 'second.json')
        self.assertEqual(schedule, [(s['phase'], s['pair'], s['arm']) for s in second['samples']])
        self.assertEqual(receipt['summary']['visits'], second['summary']['visits'])
        metric = receipt['summary']['visits']
        self.assertEqual((metric['baselineMedian'], metric['candidateMedian']), (8, 2))
        self.assertEqual((metric['medianPairedDelta'], metric['medianPairedRatio']), (-6, 0.25))

    def test_pairwise_reductions_exclude_warmup_and_require_matching_repetitions(self):
        # Drive synthetic costs through the *real CLI* in a known sequence.
        # Separate, test-owned counters survive the runner's fresh fixture copies.
        counter_prefix = str(self.work / 'invocations-')
        counter = f'''counter = Path({counter_prefix!r} + mode)
index = int(counter.read_text()) if counter.exists() else 0
counter.write_text(str(index + 1))
series = {{"scan": [999, 100, 1, 20], "index": [999, 103, 90, 19]}}
row["metrics"]["visits"] = series[mode][index]
'''
        driver = DRIVER.replace('print(json.dumps(row))', counter + 'print(json.dumps(row))')
        (self.fixture / 'driver.py').write_text(driver, encoding='utf-8')
        self.plan['pairs'] = 3
        self.write(self.manifest, self.plan)
        receipt = self.run_pair()
        metric = receipt['summary']['visits']
        self.assertEqual((metric['baselineMedian'], metric['candidateMedian']), (20, 90))
        self.assertEqual(metric['medianPairedDelta'], 3)
        self.assertAlmostEqual(metric['medianPairedRatio'], 1.03)
        self.assertEqual(self.evaluate()['summary'], receipt['summary'])
        self.assertTrue(all(Path(counter_prefix + m).read_text() == '4' for m in ('scan', 'index')))

    def test_unfavorable_result_and_zero_denominator_remain_reportable(self):
        slower = self.run_pair(candidate=self.commit('double-scan'))
        metric = slower['summary']['visits']
        self.assertEqual((metric['medianPairedDelta'], metric['medianPairedRatio']), (8, 2))
        zero = self.run_pair(baseline=self.commit('zero'), output=self.work / 'zero.json')
        self.assertIsNone(zero['summary']['visits']['medianPairedRatio'])

    def test_declared_observation_change_is_checked_with_workload_held_fixed(self):
        self.plan['expected']['candidate']['values'] = [102, 104]
        self.write(self.manifest, self.plan)
        receipt = self.run_pair(candidate=self.commit('annotated'))
        self.assertEqual({tuple(s['observations']['values']) for s in receipt['samples']},
                         {(2, 4), (102, 104)})
        self.assertEqual({tuple(s['workload']['queries']) for s in receipt['samples']}, {(2, 4)})
        self.assertEqual(self.evaluate()['summary'], receipt['summary'])

    def test_different_workload_invalidates_even_declared_correctness_and_lower_cost(self):
        # The cheaper arm answers its own declared example correctly but processed only one query.
        self.plan['expected']['candidate']['values'] = [2]
        self.write(self.manifest, self.plan)
        bad = self.run_pair(candidate=self.commit('smaller'), valid=False)
        self.assertIn('workload', json.dumps(bad['errors']).lower())
        self.evaluate(valid=False)

    def test_incorrect_answer_missing_measurement_or_dead_arm_suppresses_comparison(self):
        for mode in ('wrong', 'missing', 'crash', 'nonfinite'):
            with self.subTest(mode=mode):
                path = self.work / (mode + '.json')
                receipt = self.run_pair(candidate=self.commit(mode), output=path, valid=False)
                self.assertTrue(any(s['arm'] == 'candidate' for s in receipt['samples']))
                self.evaluate(path, valid=False)

    def test_evaluation_refuses_changed_inputs_forged_summary_and_unpaired_samples(self):
        receipt = self.run_pair()
        tampered = self.work / 'tampered.json'
        for mutation in ('summary', 'metric', 'raw-output', 'missing-sample', 'duplicate-arm',
                         'missing-runtime', 'wrong-executable', 'changed-command', 'swapped-source'):
            with self.subTest(mutation=mutation):
                doc = copy.deepcopy(receipt)
                if mutation == 'summary':
                    doc['summary']['visits']['candidateMedian'] = -999
                elif mutation == 'metric':
                    doc['samples'][0]['metrics']['visits'] = 999
                elif mutation == 'raw-output':
                    doc['samples'][0]['stdout'] = '{"unrelated":true}'
                elif mutation == 'missing-sample':
                    doc['samples'].pop()
                elif mutation == 'duplicate-arm':
                    doc['samples'][-1] = copy.deepcopy(doc['samples'][-2])
                elif mutation == 'missing-runtime':
                    del doc['runtime']
                elif mutation == 'wrong-executable':
                    doc['runtime']['executable'] = str(self.work / 'unrelated-driver')
                elif mutation == 'changed-command':
                    doc['samples'][0]['argv'][-1] = 'wrong-checkout'
                elif mutation == 'swapped-source':
                    doc['arms']['baseline'] = doc['arms']['candidate']
                # The digest detects accidental damage. Recompute it so these
                # cases specifically exercise the evaluator's independent checks.
                if 'evidenceSha256' in doc:
                    del doc['evidenceSha256']
                    payload = json.dumps(doc, sort_keys=True, separators=(',', ':'), allow_nan=False)
                    doc['evidenceSha256'] = hashlib.sha256(payload.encode('utf-8')).hexdigest()
                self.write(tampered, doc)
                self.evaluate(tampered, valid=False)

        before = self.manifest.read_bytes()
        self.plan['seed'] += 1
        self.write(self.manifest, self.plan)
        self.evaluate(valid=False)
        self.manifest.write_bytes(before)
        self.write(self.fixture / 'cases.json', {'records': [1, 2, 3], 'queries': [2]})
        self.evaluate(valid=False)

    @unittest.skipUnless(os.name == 'posix', 'POSIX fixture permissions')
    def test_permission_differences_preserve_the_fixture_when_execution_semantics_match(self):
        driver = self.fixture / 'driver.py'
        cases = self.fixture / 'cases.json'
        driver.chmod(0o755)
        cases.chmod(0o644)
        receipt = self.run_pair()
        driver.chmod(0o700)
        cases.chmod(0o600)
        self.fixture.chmod(0o700)
        self.assertEqual(self.evaluate()['summary'], receipt['summary'])
        driver.chmod(0o600)
        self.evaluate(valid=False)

    def test_sandbox_checkout_preserves_dirty_worktree_and_callers_git_index(self):
        strategy = self.repo / 'strategy'
        strategy.write_text('staged caller change', encoding='utf-8')
        self.git('add', 'strategy')
        strategy.write_text('unstaged caller change', encoding='utf-8')
        self.assertEqual(self.git('status', '--porcelain'), 'MM strategy')
        alternate_index = self.work / 'caller index'
        before = (self.repo / '.git' / 'index').read_bytes()
        alternate_index.write_bytes(before)
        branch = self.git('symbolic-ref', 'HEAD')
        env = dict(os.environ, GIT_INDEX_FILE=str(alternate_index), GIT_DIR=str(self.repo / '.git'),
                   GIT_WORK_TREE=str(self.repo))
        self.run_pair(env=env)
        self.assertEqual(alternate_index.read_bytes(), before)
        self.assertEqual((self.repo / '.git' / 'index').read_bytes(), before)
        self.assertEqual(strategy.read_text(encoding='utf-8'), 'unstaged caller change')
        self.assertEqual(self.git('symbolic-ref', 'HEAD'), branch)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.candidate)
        self.assertEqual(self.git('status', '--porcelain'), 'MM strategy')

    def test_driver_is_incomplete_while_its_background_child_outlives_the_deadline(self):
        # A process can exit with valid stdout while leaving measured work
        # running with all three standard handles closed.
        background = """import subprocess
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'],
                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""
        (self.fixture / 'driver.py').write_text(DRIVER.replace('print(json.dumps(row))',
            background + 'print(json.dumps(row))'), encoding='utf-8')
        self.plan.update(pairs=1, warmupPairs=0, timeoutSeconds=1)
        self.write(self.manifest, self.plan)
        invalid = self.run_pair(valid=False)
        self.assertTrue(all(s['timedOut'] for s in invalid['samples']))
        self.evaluate(valid=False)

    def test_local_git_replace_refs_cannot_relabel_measured_source(self):
        tree = self.git('rev-parse', self.baseline + '^{tree}')
        self.git('replace', self.baseline, self.candidate)
        receipt = self.run_pair()
        self.assertEqual(receipt['arms']['baseline']['tree'], tree)
        self.assertEqual(receipt['summary']['visits']['baselineMedian'], 8)
        self.assertEqual(self.evaluate()['summary'], receipt['summary'])

    def test_shipped_session_start_workloads_run_against_recorded_plugin_revisions(self):
        plugin = CLI.parents[1]
        example = plugin / 'bench' / 'session-start'
        shutil.copytree(example / 'fixture', self.work / 'consumer-fixture')
        self.repo = plugin.parents[1]
        for case in ('pinned', 'legacy'):
            with self.subTest(case=case):
                plan = json.loads((example / (case + '.json')).read_bytes())
                plan.update(fixture='consumer-fixture', pairs=1, warmupPairs=0)
                self.write(self.manifest, plan)
                path = self.work / (case + '.receipt.json')
                receipt = self.run_pair(baseline='f8b1f57ea24f6f954794dc99e57a1ea2f20ac5fa',
                                        candidate='a9a40ce68960f718785437e9d84a2e17d12dad9c', output=path)
                samples = {s['arm']: s for s in receipt['samples']}
                self.assertEqual(samples['baseline']['observations']['retainedFocusIds'], [])
                self.assertEqual(samples['candidate']['observations']['retainedFocusIds'],
                                 ['contract-10', 'contract-09'] if case == 'pinned' else [])
                for sample in samples.values():
                    self.assertGreaterEqual(sample['metrics']['hookMs'], 0)
                self.assertEqual(self.evaluate(path)['summary'], receipt['summary'])

    def test_manifest_which_never_passes_source_to_driver_is_rejected(self):
        # Both arms would otherwise read exactly the same fixture and falsely
        # report a revision comparison without ever receiving either checkout.
        self.plan['argv'] = ['{python}', '-c', 'print("unused source")']
        self.write(self.manifest, self.plan)
        p = self.cli('--baseline', self.baseline, '--candidate', self.candidate, '--output', self.receipt)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('source', (p.stderr + p.stdout).lower())
        self.assertFalse(self.receipt.exists())

    def test_preexisting_receipt_and_unresolvable_revision_leave_no_advantage(self):
        self.receipt.write_bytes(b'existing evidence')
        p = self.cli('--baseline', self.baseline, '--candidate', self.candidate, '--output', self.receipt)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.receipt.read_bytes(), b'existing evidence')
        self.receipt.unlink()
        p = self.cli('--baseline', 'does-not-exist', '--candidate', self.candidate, '--output', self.receipt)
        self.assertNotEqual(p.returncode, 0)
        if self.receipt.exists():
            self.assertFalse(json.loads(self.receipt.read_text(encoding='utf-8'))['valid'])


if __name__ == '__main__':
    unittest.main()
