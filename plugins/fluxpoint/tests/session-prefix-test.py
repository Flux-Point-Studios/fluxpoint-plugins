"""Locked restart pins through the Claude Code and Codex SessionStart commands."""
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
SPEC = PLUGIN / 'scripts/specification.py'
packet = runpy.run_path(str(Path(__file__).with_name('specification-test.py')))['packet']


class RestartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'project'
        self.root.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=self.root, check=True)
        self.doc = packet()
        self.doc['requirements'].append(dict(self.doc['requirements'][0], id='report-exit',
                                             statement='archive.json#/receipt'))
        self.doc['restartPins'] = ['report-exit', 'reject-missing']
        self.spec = self.root / 'custom.json'
        self.work = self.root / 'WORK.md'
        self.work.write_text('SPEC: custom.json\n\n## Definition of Done\n' +
                             '- [ ] ordinary check\n' * 30, encoding='utf-8')
        self.archive = self.root / 'archive.json'
        self.archive.write_text(json.dumps({'receipt': 'Keep the actual exit. ✓'}), encoding='utf-8')

    def lock(self):
        self.spec.write_text(json.dumps(self.doc), encoding='utf-8')
        return subprocess.run([sys.executable, str(SPEC), '--graph', 'WORK.md', '--lock'],
                              cwd=self.root, capture_output=True, encoding='utf-8')

    def hook(self, runtime='claude', source='startup', extra_env=None):
        name = 'hooks.json' if runtime == 'claude' else 'codex-hooks.json'
        manifest = json.loads((PLUGIN / 'hooks' / name).read_text())
        cmd = manifest['hooks']['SessionStart'][0]['hooks'][0]['command']
        env = dict(os.environ, HOME=str(self.root.parent), CLAUDE_PLUGIN_ROOT=str(PLUGIN),
                   FPL_RECALL_INJECT='0', FPL_DISABLE='0')
        env.update(extra_env or {})
        env.pop('CLAUDE_PROJECT_DIR', None)
        if runtime == 'claude':
            env['CLAUDE_PROJECT_DIR'] = str(self.root)
        payload = {'cwd': str(self.root), 'hook_event_name': 'SessionStart',
                   'session_id': runtime, 'source': source}
        return subprocess.run(['bash', '-c', cmd], input=json.dumps(payload).encode(),
                              cwd=self.root, env=env, capture_output=True, check=True).stdout

    def test_ordered_prefix_across_hosts_and_state_changes(self):
        self.assertEqual(self.lock().returncode, 0)
        prefix = self.hook().split(b'\n\n', 1)[0]
        self.assertTrue(prefix.startswith(b'fluxpoint locked requirements'))
        self.assertIn('Keep the actual exit. ✓'.encode(), prefix)
        self.assertIn(b'An absent spec prevents compilation', prefix)
        self.assertLess(prefix.index(b'report-exit'), prefix.index(b'reject-missing'))
        self.work.write_text(self.work.read_text() + '\n## Plan\n- [ ] live status\n')
        state = self.root / '.claude/fluxpoint'
        (state / 'codex.compacted').write_text(json.dumps({'flushed': 'no', 'codeChanged': 'yes'}))
        compacted = self.hook('codex', 'compact')
        self.assertEqual(compacted.split(b'\n\n', 1)[0], prefix)
        self.assertIn(b'CONTEXT WAS COMPACTED', compacted[len(prefix):])
        self.doc['requirements'][0]['statement'] = 'The new rule.'
        self.assertEqual(self.lock().returncode, 0)
        changed = self.hook().split(b'\n\n', 1)[0]
        self.assertNotEqual(changed, prefix)
        self.assertIn(b'The new rule.', changed)

    def test_untrusted_and_absent_pins(self):
        self.assertEqual(self.lock().returncode, 0)
        self.archive.write_text(json.dumps({'receipt': 'UNLOCKED RULE'}))
        output = self.hook()
        self.assertNotIn(b'UNLOCKED RULE', output)
        self.assertNotIn(b'fluxpoint locked requirements', output)
        self.assertIn(b'restart pins unavailable', output)
        self.assertIn(b'work context', output)
        self.doc.pop('restartPins')
        self.assertEqual(self.lock().returncode, 0)
        output = self.hook()
        self.assertNotIn(b'restart pins', output)
        self.assertNotIn(b'fluxpoint locked requirements', output)

    def test_legacy_startup_skips_spec_process(self):
        trace = self.root.parent / 'interpreters'
        wrapper = self.root.parent / 'trace-python'
        wrapper.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$TRACE"\n'
                           'exec "$REAL_PY" "$@"\n')
        wrapper.chmod(0o755)
        env = {'FPL_PY': wrapper.as_posix(), 'TRACE': trace.as_posix(),
               'REAL_PY': Path(sys.executable).as_posix()}
        self.doc.pop('restartPins')
        self.assertEqual(self.lock().returncode, 0)
        for case in ('named-legacy-packet', 'work-only'):
            with self.subTest(case=case):
                if case == 'work-only':
                    self.work.write_text('## Plan\n- [ ] ordinary check\n')
                trace.write_text('')
                self.assertIn(b'work context', self.hook(extra_env=env))
                commands = trace.read_text()
                self.assertTrue(commands)
                self.assertNotIn('--restart-prefix', commands)

    def test_escaped_json_keys_loop_header_and_removed_selection(self):
        self.work.unlink()
        (self.root / 'LOOP.md').write_bytes(b'# Campaign\rSPEC: custom.json\r')
        # The standard packet hash binds its original JSON spelling.
        self.spec.write_text(json.dumps(self.doc).replace('"restartPins"', r'"\u0072estartPins"'))
        command = [sys.executable, str(SPEC), '--graph', 'LOOP.md', '--lock']
        subprocess.run(command, cwd=self.root, capture_output=True, check=True)
        lock = self.root / 'custom-lock.json'
        lock.write_text(lock.read_text().replace('"restartPrefixSha256"', r'"\u0072estartPrefixSha256"'))
        self.assertIn(b'fluxpoint locked requirements', self.hook())
        self.doc.pop('restartPins')
        self.spec.write_text(json.dumps(self.doc))
        output = self.hook()
        self.assertIn(b'restart pins unavailable', output)
        self.assertNotIn(b'fluxpoint locked requirements', output)

    def test_invalid_and_oversized_pins_fail_lock(self):
        for pins in [['absent'], ['report-exit', 'report-exit'], 'report-exit']:
            with self.subTest(pins=pins):
                self.doc['restartPins'] = pins
                self.assertNotEqual(self.lock().returncode, 0)
        self.doc['restartPins'] = ['report-exit']
        self.archive.write_text(json.dumps({'receipt': '✓' * 1500}))
        error = self.lock()
        self.assertNotEqual(error.returncode, 0)
        self.assertIn('4096', error.stderr)


if __name__ == '__main__':
    unittest.main()
