#!/usr/bin/env python3
"""Execute the code red-team workflow and durable coverage gate (#127)."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN / 'workflows/red-team.js'
SUBJECT = [{'repository': '/code/app', 'base': 'a' * 40, 'head': 'b' * 40,
            'files': 345, 'additions': 181038, 'deletions': 13590}]
BASE = {'pluginRoot': '/plug', 'subject': SUBJECT}
LENSES = ['authority', 'value', 'state', 'input', 'operations', 'composition']

HARNESS = r'''
import {writeFileSync} from 'node:fs';
const calls=[],logs=[],phases=[];
Date.now=()=>{throw new Error('clock unavailable')};
Math.random=()=>{throw new Error('random unavailable')};
const args=__ARGS__;
const subject=args.subject || args.repositories || [args];
const F=(severity,title)=>({severity,title,failurePath:'Executable failure path for '+title,
  evidence:'ran scratch/repro.py with a passing valid control',rewire:'Enforce the violated invariant at the reached boundary'});
const lens=(findings=[],extra={})=>({subject,completed:true,sampled:false,
  evidence:'Ran every applicable attack and valid control on the pinned state',blockers:[],findings,...extra});
const snapshot=(extra={})=>({stable:true,subject,evidence:'Resolved git objects and recomputed clean range counts',blockers:[],...extra});
const items=p=>JSON.parse(p.slice(p.indexOf('FINDINGS:\n')+'FINDINGS:\n'.length));
const singletons=p=>({clusters:items(p).map(f=>({members:[f.id],settled:''}))});
const respond=__RESPOND__;
const agent=async(p,o={})=>{calls.push({prompt:p,...o});return respond(p,o)};
const parallel=async ts=>Promise.all(ts.map(t=>Promise.resolve().then(t).catch(()=>null)));
const pipeline=async(xs,...ss)=>Promise.all(xs.map(async(x,i)=>{
 let p=x;for(const s of ss){try{p=await s(p,x,i)}catch(e){return null}}return p}));
const log=s=>logs.push(s),phase=s=>phases.push(s);
(async()=>{__SCRIPT__})().then(r=>writeFileSync(__OUT__,JSON.stringify({r,calls,logs,phases})),
 e=>writeFileSync(__OUT__,JSON.stringify({err:String(e.message||e),calls,logs,phases})));
'''
DEFAULT = r'''(p,o)=>o.label.startsWith('lens:')||o.label==='skeptic:coverage'?lens():o.label==='snapshot:final'?snapshot():null'''


def run(args=None, responder=DEFAULT):
    body = re.sub(r'(?m)^export const meta', 'const meta', SCRIPT.read_text())
    with tempfile.TemporaryDirectory() as tmp:
        out, script = Path(tmp) / 'out.json', Path(tmp) / 'script.mjs'
        text = (HARNESS.replace('__ARGS__', json.dumps(BASE if args is None else args))
                .replace('__RESPOND__', responder).replace('__SCRIPT__', body)
                .replace('__OUT__', json.dumps(str(out))))
        script.write_text(text)
        result = subprocess.run(['node', str(script)], capture_output=True, text=True, timeout=30)
        if not out.exists():
            raise AssertionError(result.stderr or result.stdout)
        return json.loads(out.read_text())


def record(results, contracts=None, *flags, summary=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        graph = root / 'WORK.md'
        graph.write_text('| When (UTC) | Source | Outcome | Claim | Proof |\n|---|---|---|---|---|\n')
        summary = summary if summary is not None else {'outcome': 'COMPLETE', 'contracts': contracts or {k: 'RedTeamV1' for k in results},
                   'results': results, 'provenance': []}
        p = subprocess.run([sys.executable, str(PLUGIN / 'scripts/record-run.py'), '--run-id', 'review',
                            '--graph', str(graph), '--root', str(root), *flags],
                           input=json.dumps(summary), cwd=root, text=True, capture_output=True, timeout=30)
        if p.returncode:
            raise AssertionError(p.stderr)
        return json.loads((root / '.claude/fluxpoint/runs/review.json').read_text()), graph.read_text(), p.stderr


class WorkflowTests(unittest.TestCase):
    def test_six_lenses_and_fresh_identity_check(self):
        out = run()
        self.assertNotIn('err', out)
        result = out['r']
        self.assertEqual(result['verdict'], 'SHIP')
        self.assertEqual(result['coverage'], {'subject': SUBJECT, 'attackers': 6, 'lenses': LENSES, 'sampled': False})
        self.assertEqual((result['worstSeverity'], result['worstSeverityRank'], result['findings']), ('NONE', 0, []))
        self.assertEqual([c['label'] for c in out['calls']], ['lens:' + l for l in LENSES] + ['skeptic:coverage', 'snapshot:final'])
        for c in out['calls'][:6]:
            self.assertIn('/plug/agents/red-team-reviewer.md', c['prompt'])
            for s in SUBJECT:
                self.assertIn(s['base'], c['prompt'])
                self.assertIn(s['head'], c['prompt'])
            self.assertIn('valid controls', c['prompt'])

    def test_subject_aliases_multi_repository_and_immutability(self):
        args = copy.deepcopy(BASE)
        args['subject'].append(dict(SUBJECT[0], repository='/code/other', head='c' * 40))
        args['repositories'] = args.pop('subject')
        self.assertEqual(len(run(args)['r']['coverage']['subject']), 2)
        for key, value in [('head', 'main'), ('base', 'HEAD~3'), ('files', -1), ('additions', True), ('deletions', 1.2)]:
            invalid = copy.deepcopy(BASE)
            invalid['subject'][0][key] = value
            self.assertIn('err', run(invalid), key)

    def test_component_lenses_require_composition_and_unique_ids(self):
        args = dict(BASE, lenses=[{'id': 'payments', 'focus': 'Transfers across providers'}, 'composition'])
        self.assertEqual(run(args)['r']['coverage']['lenses'], ['payments', 'composition'])
        for lenses in [[], ['authority'], ['composition'], ['authority', 'authority', 'composition'], ['unknown', 'composition']]:
            self.assertIn('err', run(dict(BASE, lenses=lenses)))

    def test_missing_malformed_incomplete_or_mismatched_attacker_blocks(self):
        responses = ['null', '{}', 'lens([], {completed:false})', 'lens([], {evidence:""})',
                     'lens([], {subject:[]})', 'lens([], {sampled:null})',
                     'lens([], {blockers:["No build tools available"]})',
                     'lens([{severity:"HIGH",title:"missing exploit path"}])']
        for response in responses:
            out = run(responder=f'''(p,o)=>o.label==='lens:authority'?{response}:
                o.label.startsWith('lens:')?lens():snapshot()''')
            self.assertEqual(out['r']['verdict'], 'BLOCK', response)
            self.assertTrue(out['r']['review']['blockers'], response)

    def test_sampling_is_explicit_and_durable(self):
        out = run(responder='''(p,o)=>o.label.startsWith('lens:')?
            lens([], {sampled:o.label==='lens:authority'}):o.label==='skeptic:coverage'?lens():snapshot()''')
        self.assertEqual(out['r']['verdict'], 'SHIP')
        self.assertTrue(out['r']['coverage']['sampled'])
        art, row, _ = record({'rt': out['r']})
        self.assertTrue(art['redTeamCoverage'][0]['coverage']['sampled'])
        self.assertIn('SAMPLED', row)
        self.assertIn('345 files, 6 attacker(s), 6 lens(es)', row)

    def test_medium_findings_get_three_independent_refuters(self):
        out = run(responder='''(p,o)=>{
          if(o.label==='lens:authority')return lens([F('MEDIUM','replay permits duplicate debit')]);
          if(o.label.startsWith('lens:'))return lens();
          if(o.label==='reduce')return singletons(p);
          if(o.label.startsWith('refute:'))return {resolution:'CONFIRMED',evidence:'Ran the exploit and its valid control on the pinned head'};
          return snapshot();}''')
        result = out['r']
        refs = [c for c in out['calls'] if c['label'].startswith('refute:')]
        self.assertEqual(len(refs), 3)
        self.assertEqual({c['label'].split(':')[1] for c in refs}, {'reproduce', 'reachability', 'scope'})
        self.assertEqual((result['verdict'], result['worstSeverity'], result['worstSeverityRank']), ('BLOCK', 'MEDIUM', 2))
        self.assertEqual(result['findings'][0]['finding'], 'replay permits duplicate debit')

    def test_low_findings_get_one_combined_refuter(self):
        out = run(responder='''(p,o)=>o.label==='lens:input'?lens([F('LOW','small invalid input claim')]):
          o.label.startsWith('lens:')?lens():o.label==='reduce'?singletons(p):
          o.label.startsWith('refute:')?{resolution:'REFUTED',evidence:'Valid control passed and the boundary rejected the attack'}:snapshot()''')
        self.assertEqual(out['r']['verdict'], 'SHIP')
        self.assertEqual(out['r']['review']['counts']['verifiers'], 1)
        self.assertEqual(out['r']['review']['counts']['refuted'], 1)

    def test_uncertain_missing_malformed_or_divided_refuters_cannot_erase_a_claim(self):
        for vote in ['null', '{}', "{resolution:'REFUTED',evidence:''}",
                     "{resolution:'UNRESOLVED',evidence:'The required runtime tool is unavailable'}",
                     "{resolution:o.label.includes('reproduce')?'CONFIRMED':'REFUTED',evidence:'Independent contradictory evidence was recorded'}"]:
            out = run(responder='''(p,o)=>o.label==='lens:state'?lens([F('HIGH','forged receipt accepted by parser')]):
              o.label.startsWith('lens:')?lens():o.label==='reduce'?singletons(p):
              o.label.startsWith('refute:')?''' + vote + ''':snapshot()''')
            self.assertEqual(out['r']['verdict'], 'BLOCK', vote)
            self.assertEqual(out['r']['review']['counts']['unverified'], 1, vote)
            self.assertEqual(out['r']['worstSeverity'], 'HIGH')

    def test_reduce_cannot_drop_invent_duplicate_or_overmerge_claims(self):
        out = run(dict(BASE, settled=['Earlier receipt issue']), responder='''(p,o)=>{
          if(o.label==='lens:authority')return lens([F('HIGH','first independent authority bug'),F('MEDIUM','second independent authority bug')]);
          if(o.label==='lens:state')return lens([F('CRITICAL','same receipt failure under state lens')]);
          if(o.label.startsWith('lens:'))return lens();
          if(o.label==='reduce')return {clusters:[{members:['F1','F2','F3','invented'],settled:'Earlier receipt issue'},
            {members:['F1'],settled:'not a settled title'}]};
          if(o.label.startsWith('refute:'))return {resolution:'CONFIRMED',evidence:'The original attack and valid control both reproduce'};
          return snapshot();}''')
        r = out['r']
        self.assertEqual(r['review']['counts']['raw'], 3)
        self.assertEqual(r['review']['counts']['distinct'], 2)
        self.assertEqual(r['worstSeverity'], 'CRITICAL')
        self.assertEqual(r['review']['counts']['verifiers'], 6)
        self.assertIn('Earlier receipt issue', next(c['prompt'] for c in out['calls'] if c['label'].startswith('refute:')))
        self.assertIn('Every merged claim must be checked', next(c['prompt'] for c in out['calls'] if 'FINDING D1' in c['prompt']))

    def test_failed_reduce_preserves_every_original_claim(self):
        out = run(responder='''(p,o)=>o.label==='lens:input'?lens([F('LOW','first separate parser failure'),F('LOW','second separate parser failure')]):
          o.label.startsWith('lens:')?lens():o.label==='reduce'?null:
          o.label.startsWith('refute:')?{resolution:'CONFIRMED',evidence:'Reproduced the input fault independently'}:snapshot()''')
        self.assertEqual(out['r']['review']['counts']['distinct'], 2)
        self.assertEqual(len(out['r']['findings']), 2)

    def test_malformed_reduce_clusters_leave_claims_for_independent_refutation(self):
        out = run(responder='''(p,o)=>o.label==='lens:input'?lens([F('LOW','independent invalid input failure')]):
          o.label.startsWith('lens:')?lens():o.label==='reduce'?{clusters:[null,{},false]}:
          o.label.startsWith('refute:')?{resolution:'CONFIRMED',evidence:'Ran the attack and verified the claimed invalid result'}:snapshot()''')
        self.assertEqual(out['r']['verdict'], 'BLOCK')
        self.assertEqual(out['r']['review']['counts']['distinct'], 1)

    def test_final_drift_missing_recheck_and_mismatched_counts_block_ship(self):
        for snapshot in ['null', 'snapshot({stable:false})', 'snapshot({subject:[]})',
                         'snapshot({blockers:["Working tree changed during review"]})']:
            out = run(responder=f"(p,o)=>o.label.startsWith('lens:')||o.label==='skeptic:coverage'?lens():{snapshot}")
            self.assertEqual(out['r']['verdict'], 'BLOCK')
            self.assertTrue(out['r']['review']['blockers'])

    def test_coverage_counts_completed_attackers_and_retains_planned_scope_separately(self):
        out = run(responder='''(p,o)=>o.label==='lens:authority'?null:
            o.label==='lens:value'?lens([], {completed:false}):lens()''')
        result = out['r']
        self.assertEqual(result['verdict'], 'BLOCK')
        self.assertEqual(result['coverage']['attackers'], 4)
        self.assertEqual(result['coverage']['lenses'], LENSES[2:])
        self.assertEqual(result['review']['plannedLenses'], LENSES)
        self.assertEqual(result['review']['counts']['attackersCompleted'], 4)
        empty = run(responder='(p,o)=>null')['r']
        self.assertEqual(empty['verdict'], 'BLOCK')
        self.assertNotIn('coverage', empty)
        self.assertEqual(empty['review']['subject'], SUBJECT)

    def test_no_claims_still_requires_executed_independent_skeptic_sampling(self):
        for response in ['null', 'lens([], {completed:false})', 'lens([], {subject:[]})',
                         'lens([], {blockers:["Valid control did not build"]})']:
            out = run(responder=f"(p,o)=>o.label==='skeptic:coverage'?{response}:o.label.startsWith('lens:')?lens():snapshot()")
            self.assertEqual(out['r']['verdict'], 'BLOCK', response)
            self.assertTrue(out['r']['review']['blockers'])
            self.assertEqual(out['r']['coverage']['attackers'], 6)

    def test_skeptic_finds_missed_exploit_and_sends_it_to_fresh_refuters(self):
        out = run(responder='''(p,o)=>o.label.startsWith('lens:')?lens():
            o.label==='skeptic:coverage'?lens([F('HIGH','defended case rejected at wrong boundary')]):
            o.label==='reduce'?singletons(p):o.label.startsWith('refute:')?
            {resolution:'CONFIRMED',evidence:'Fresh reproduction proves the missed attack violates the invariant'}:snapshot()''')
        self.assertEqual(out['r']['verdict'], 'BLOCK')
        self.assertEqual(out['r']['review']['counts']['confirmed'], 1)
        self.assertEqual(out['r']['review']['counts']['verifiers'], 3)
        self.assertEqual(out['r']['coverage']['attackers'], 6)
        self.assertEqual(out['r']['review']['confirmed'][0]['sources'], ['coverage-skeptic'])


class RecordTests(unittest.TestCase):
    def ship(self):
        return {'verdict': 'SHIP', 'findings': [], 'worstSeverity': 'NONE', 'worstSeverityRank': 0,
                'coverage': {'subject': copy.deepcopy(SUBJECT), 'attackers': 6, 'lenses': LENSES, 'sampled': False}}

    def test_broad_ship_without_coverage_fails_even_if_schema_was_skipped(self):
        result = self.ship()
        del result['coverage']
        art, row, stderr = record({'rt': result})
        self.assertEqual(art['outcome'], 'BLOCKED-REDTEAM')
        self.assertEqual(art['redTeam'], 'BLOCK')
        self.assertIn('SHIP has no coverage object', stderr)
        self.assertIn('coverage missing', row)

    def test_bad_coverage_types_and_missing_fields_block(self):
        mutations = [lambda c: c.pop('subject'), lambda c: c.update(subject=[]),
                     lambda c: c['subject'][0].update(files=True), lambda c: c['subject'][0].update(additions=-1),
                     lambda c: c['subject'][0].pop('head'), lambda c: c.update(attackers=0),
                     lambda c: c.update(attackers=True), lambda c: c.update(lenses=[]),
                     lambda c: c.update(sampled='false')]
        for mutate in mutations:
            result = self.ship()
            mutate(result['coverage'])
            art, _, _ = record({'rt': result})
            self.assertEqual(art['outcome'], 'BLOCKED-REDTEAM', result)

    def test_coverage_is_preserved_per_gate_and_foreach_item(self):
        first, second = self.ship(), self.ship()
        second['coverage']['sampled'] = True
        art, row, _ = record({'rt': [first, second], 'other': first})
        records = art['redTeamCoverage']
        self.assertEqual(len(records), 3)
        self.assertEqual([r.get('index') for r in records[:2]], [0, 1])
        self.assertEqual(records[1]['coverage'], second['coverage'])
        self.assertEqual(art['outcome'], 'COMPLETE')
        self.assertIn('SAMPLED', row)

    def test_foreach_coverage_keeps_the_original_item_index_after_a_dead_item(self):
        result = self.ship()
        art, _, _ = record({'rt': [None, result]})
        self.assertEqual(art['redTeamCoverage'][0]['index'], 1)

    def test_ship_cannot_override_explicit_unresolved_review(self):
        result = self.ship()
        result['review'] = {'blockers': ['Missing composition attacks']}
        art, _, _ = record({'rt': result})
        self.assertEqual(art['outcome'], 'BLOCKED-REDTEAM')

    def test_cli_ship_cannot_replace_an_absent_review(self):
        art, _, _ = record({}, None, '--red-team', 'SHIP')
        self.assertEqual(art['outcome'], 'BLOCKED-REDTEAM')
        self.assertEqual(art['redTeam'], 'BLOCK')


class CompiledReview(unittest.TestCase):
    """The shipped feature red-team shape, compiled by the real compiler."""
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(PLUGIN / 'scripts'))
        spec = importlib.util.spec_from_file_location('cg_review', PLUGIN / 'scripts' / 'compile-graph.py')
        cls.cg = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.cg)
        cls.contracts = cls.cg.load_contracts(str(PLUGIN / 'contracts'))

    def shipped(self, mode='refuted'):
        ir = self.cg.extract_ir((PLUGIN / 'templates' / 'WORK.feature.md').read_text())
        ir['nodes'] = ir['nodes'][-4:]
        ir['nodes'][0].pop('after', None)
        ir['nodes'][0]['prompt'] = ir['nodes'][0]['prompt'].replace('{{prev}}', 'No prior proof in this isolated review fixture')
        ir['nodes'][0].pop('isolation', None)
        ir['nodes'][0]['onRed'] = 'drop+log'
        if mode == 'underverified':
            ir['nodes'][2]['verify'] = 'panel:1'
        ir['treeGuard'] = False
        ir['requiredArgs'] = []
        return ir


class CompilerReviewTests(CompiledReview):
    """Exercise the actual shipped feature red-team shape, with real emitted panels."""
    def compiled(self, mode='refuted', shape=None, contracts=None):
        ir = self.shipped(mode)
        if shape:
            shape(ir)
        # Keep the exact six-lens/reduce/panel:3/terminal shape and role binding.
        js = self.cg.emit(ir, contracts or self.contracts).replace('export const meta', 'const meta')
        prefix = r"""
import {writeFileSync} from 'node:fs';
const mode=MODE,scope=SCOPE,lenses=LENSES,calls=[],prompts=[],logs=[];
const args={},log=s=>logs.push(String(s)),phase=()=>{},budget={total:null,remaining:()=>1e9,spent:()=>0};
const parallel=async(xs)=>Promise.all(xs.map(f=>f()));
const claim={severity:mode==='unknown-source'?'URGENT':mode==='medium'?'MEDIUM':'HIGH',finding:'reachable review boundary bypass',exploit_path:'valid control and attack at pinned subject',minimal_fix:'Enforce the guard at that boundary'};
const coverage=(lens)=>({subject:structuredClone(scope),attackers:lens?1:lenses.length,lenses:lens?[lens]:lenses,sampled:false});
// Two lenses word one defect differently and agree on where it is and what kind it is.
const worded=['two-wordings','missing-class','worse-restatement','object-key'].includes(mode);
const placed={target:mode==='object-key'?{file:'src/gate.py',line:40}:'src/gate.py:40',class:'authorization-bypass'};
const second={severity:mode==='worse-restatement'?'HIGH':'MEDIUM',finding:'the review boundary can be bypassed',exploit_path:'attack from the pinned subject with its valid control',minimal_fix:'Check the caller at the boundary',...placed};
if(mode==='missing-class')delete second.class;
const first=worded||mode==='collector-same-key'?{...claim,severity:mode==='worse-restatement'?'MEDIUM':'HIGH',...placed}:claim;
const rank=f=>f.severity==='MEDIUM'?2:3;
const agent=async(p,o)=>{const label=String(o.label);calls.push(label);prompts.push({label,p});
 if(label.startsWith('red-team-lenses:')){
  const lens=label.split(':')[1];
  if(mode==='dead-attacker'&&lens==='authority')return null;
  const mine=lens==='authority'?first:(worded&&lens==='value')?second:null; const c=coverage(lens);
  if(mode==='sampled'&&mine)c.sampled=true;
  return {verdict:mine?'BLOCK':'SHIP',findings:mine?[mine]:[],coverage:c,
   worstSeverity:mine?mine.severity:'NONE',worstSeverityRank:mine?rank(mine):0};
 }
 if(label==='red-team-refute'){
  const returned=mode==='collector-drop'||mode==='no-prev'||worded?[]:mode==='collector-unknown'?[{...claim,severity:'URGENT'}]
   :mode==='collector-reworded'?[{...claim,finding:claim.finding+', restated by the collector'}]
   :mode==='collector-novel'?[claim,{severity:'HIGH',finding:'a claim only the collector makes',exploit_path:'no lens reported it',minimal_fix:'none'}]
   :mode==='collector-same-key'?[first,{severity:'HIGH',finding:'any caller takes the admin role at this gate',exploit_path:'call it with no session',minimal_fix:'check the session',...placed}]:[claim];
  return {verdict:'BLOCK',findings:returned,worstSeverity:returned.length?claim.severity:'NONE',worstSeverityRank:returned.length?rank(claim):0,
   ...(mode==='collector-blocker'?{review:{blockers:['Missing control execution']}}:{})};
 }
 if(label.includes(':refute')){
  if(mode==='missing-vote'&&label.endsWith('3'))return null;
  return {refuted:mode==='invalid-vote'?'false':mode==='majority'? !label.endsWith('3'):
    ['refuted','sampled','dead-attacker','missing-vote','underverified','collector-blocker','collector-reworded','collector-novel',
     'two-wordings','missing-class','worse-restatement','no-prev','collector-same-key','object-key'].includes(mode),reason:'Contradictory executable case and passing valid control'};
 }
 return {verdict:'SHIP',findings:[],worstSeverity:'NONE',worstSeverityRank:0,coverage:coverage(),
  ...(mode==='terminal-blocker'?{review:{blockers:['Missing deployment configuration']}}:{})};
};
""".replace('MODE', json.dumps(mode)).replace('SCOPE', json.dumps(SUBJECT)).replace('LENSES', json.dumps(LENSES))
        with tempfile.TemporaryDirectory() as tmp:
            script, out = Path(tmp) / 'run.mjs', Path(tmp) / 'out.json'
            script.write_text(prefix + '\n(async()=>{\n' + js + '\n})().then(r=>writeFileSync(' + json.dumps(str(out))
                              + ',JSON.stringify({r,calls,prompts,logs}))).catch(e=>writeFileSync(' + json.dumps(str(out))
                              + ',JSON.stringify({error:String(e)})));')
            result = subprocess.run(['node', str(script)], capture_output=True, text=True, timeout=30)
            self.assertTrue(out.exists(), result.stderr)
            doc = json.loads(out.read_text())
            self.assertNotIn('error', doc, doc)
            return doc

    def test_unanimously_refuted_high_claim_ships_and_records_with_actual_receipts(self):
        doc = self.compiled()
        self.assertEqual(doc['r']['outcome'], 'COMPLETE')
        self.assertEqual(len([label for label in doc['calls'] if ':refute' in label]), 3)
        receipt = doc['r']['redTeamReviews']['checks']['red-team-refute']
        self.assertEqual(receipt['requested'], 3)
        self.assertEqual(len(receipt['rows'][0]['votes']), 3)
        art, _, err = record({}, summary=doc['r'])
        self.assertEqual((art['outcome'], art['redTeam']), ('COMPLETE', 'SHIP'), err)
        self.assertEqual(len(art['summary']['redTeamReviews']['checks']['red-team-refute']['rows'][0]['votes']), 3)

    def test_collectors_missing_attackers_and_bad_refuters_cannot_manufacture_ship(self):
        for mode in ('collector-drop', 'majority', 'invalid-vote', 'missing-vote', 'dead-attacker',
                     'sampled', 'medium', 'terminal-blocker', 'unknown-source', 'collector-unknown', 'underverified', 'collector-blocker'):
            with self.subTest(mode=mode):
                doc = self.compiled(mode)
                self.assertEqual(doc['r']['outcome'], 'HALTED', doc)
                if mode == 'collector-drop':
                    self.assertEqual(len([label for label in doc['calls'] if ':refute' in label]), 3)

    def refutes(self, doc):
        return [label for label in doc['calls'] if ':refute' in label]

    def test_a_collector_adds_no_claim_to_the_panel(self):
        # The panel node reads the lenses' output and reviews nothing itself.
        # A reworded copy of a lens claim used to be judged as a second
        # claim, at three refuters out of the node ceiling.
        for mode, text in (('collector-reworded', 'restated by the collector'), ('collector-novel', 'only the collector makes')):
            with self.subTest(mode=mode):
                doc = self.compiled(mode)
                self.assertEqual(doc['r']['outcome'], 'COMPLETE', doc)
                self.assertEqual(len(self.refutes(doc)), 3)
                receipt = doc['r']['redTeamReviews']['checks']['red-team-refute']
                self.assertEqual((len(receipt['rows']), len(receipt['dropped'])), (1, 1))
                self.assertIn(text, receipt['dropped'][0]['finding'])
                self.assertTrue(any('red-team-refute' in line and 'not judged' in line for line in doc['logs']), doc['logs'])
                art, _, err = record({}, summary=doc['r'])
                self.assertEqual((art['outcome'], art['redTeam']), ('COMPLETE', 'SHIP'), err)
                # What the collector returned and nobody judged stays in the record.
                kept = art['summary']['redTeamReviews']['checks']['red-team-refute']['dropped']
                self.assertEqual([f['finding'] for f in kept], [receipt['dropped'][0]['finding']])
        # A collector that copies a lens claim exactly drops nothing.
        self.assertEqual(self.compiled()['r']['redTeamReviews']['checks']['red-team-refute']['dropped'], [])

    def test_a_collector_wording_that_shares_a_lens_claims_key_is_kept_too(self):
        # The collector names the place and kind a lens named and says something
        # else about it. No lens wrote those words, so no refuter read them: they
        # are not judged, and they used to be in no record at all.
        coarse = lambda ir: ir['nodes'][1]['reduce'].update(dedupeBy=['target', 'class'])
        doc = self.compiled('collector-same-key', coarse)
        self.assertEqual((doc['r']['outcome'], len(self.refutes(doc))), ('COMPLETE', 3), doc)
        receipt = doc['r']['redTeamReviews']['checks']['red-team-refute']
        self.assertEqual([row['finding'] for row in receipt['rows']], ['reachable review boundary bypass'])
        # The lens claim it repeated word for word is the lens claim, and is not listed.
        self.assertEqual([f['finding'] for f in receipt['dropped']], ['any caller takes the admin role at this gate'])
        self.assertTrue(any('not judged' in line for line in doc['logs']), doc['logs'])
        art, _, err = record({}, summary=doc['r'])
        self.assertEqual((art['outcome'], art['redTeam']), ('COMPLETE', 'SHIP'), err)

    def test_a_key_field_that_holds_a_structure_is_keyed_and_recorded(self):
        # A repository's own RedTeamV1 may type target as {file, line}.
        local = copy.deepcopy(self.contracts)
        local['RedTeamV1']['properties']['findings']['items']['properties']['target'] = {
            'type': 'object', 'required': ['file', 'line'],
            'properties': {'file': {'type': 'string'}, 'line': {'type': 'integer'}}}
        coarse = lambda ir: ir['nodes'][1]['reduce'].update(dedupeBy=['target', 'class'])
        doc = self.compiled('object-key', coarse, local)
        self.assertEqual((doc['r']['outcome'], len(self.refutes(doc))), ('COMPLETE', 3), doc)
        receipt = doc['r']['redTeamReviews']['checks']['red-team-refute']
        self.assertEqual(len(receipt['rows'][0]['restatements']), 1)
        art, _, err = record({}, summary=doc['r'])
        self.assertEqual((art['outcome'], art['redTeam']), ('COMPLETE', 'SHIP'), err)
        # The recheck still bites: move one lens's claim to another line, or
        # swap its target for a string that merely spells the structure.
        moved = copy.deepcopy(doc['r'])
        moved['results']['red-team-lenses'][1]['findings'][0]['target']['line'] = 41
        spelled = copy.deepcopy(doc['r'])
        claim = spelled['results']['red-team-lenses'][1]['findings'][0]
        claim['target'] = json.dumps(claim['target'], sort_keys=True, separators=(',', ':'))
        for forged in (moved, spelled):
            art, _, _ = record({}, summary=forged)
            self.assertEqual((art['outcome'], art['redTeam']), ('BLOCKED-REDTEAM', 'BLOCK'))

    def test_the_claim_key_is_read_between_the_lenses_and_the_panel_only(self):
        # A reduce over a sweep that runs before the lenses dedupes the sweep's
        # findings. It says nothing about when two lens findings are one claim.
        lens = [{'key': k} for k in LENSES]

        def graph(upstream, between=None):
            nodes = [{'id': 'sweep', 'prompt': 'find defects', 'contract': 'FindingsV1'}]
            if upstream:
                nodes.append({'id': 'distinct-defects', 'reduce': {'from': 'sweep', 'over': 'findings', 'dedupeBy': ['file', 'line']}})
            nodes.append({'id': 'lenses', 'after': nodes[-1]['id'], 'foreach': 'lens', 'prompt': 'attack {{item.key}} given {{prev}}',
                          'contract': 'RedTeamV1', 'resume': 'never'})
            if between:
                nodes.append({'id': 'distinct-claims', 'reduce': {'from': 'lenses', 'over': 'findings', 'dedupeBy': between}})
            nodes += [{'id': 'refute', 'after': nodes[-1]['id'], 'prompt': 'start the panel', 'contract': 'RedTeamV1',
                       'verify': 'panel:3', 'verifyOver': 'findings', 'expectItems': 4},
                      {'id': 'verdict', 'after': 'refute', 'prompt': 'bind {{prev}}', 'contract': 'RedTeamV1',
                       'haltWhen': "verdict == 'BLOCK'", 'independent': True, 'verifies': 'lenses'}]
            return {'version': 1, 'campaign': 'sweep then review', 'treeGuard': False, 'budget': {'maxNodes': 40},
                    'lists': {'lens': lens}, 'nodes': nodes}

        def key(ir):
            return self.cg.red_team_key(next(n for n in ir['nodes'] if n['id'] == 'refute'), ir)

        def warned(ir):
            return [w for w in self.cg.warnings(ir) if 'lenses feed a panel' in w]

        for upstream in (False, True):
            with self.subTest(upstream=upstream):
                ir = graph(upstream)
                self.assertEqual(self.cg.validate(ir, self.contracts), [])
                self.assertIsNone(key(ir))
                self.assertEqual(len(warned(ir)), 1, self.cg.warnings(ir))
        between = graph(True, ['target', 'class'])
        self.assertEqual(self.cg.validate(between, self.contracts), [])
        self.assertEqual(key(between), ['target', 'class'])
        self.assertEqual(warned(between), [])
        # A panel that also reads the upstream reduce directly reaches it by a
        # second path that does not pass through the lenses.
        two = graph(True)
        panel = next(n for n in two['nodes'] if n['id'] == 'refute')
        panel.update(after=['lenses', 'distinct-defects'], prompt='start the panel over {{prev.lenses}} given {{prev.distinct-defects}}')
        self.assertIsNone(key(two))
        self.assertEqual(len(warned(two)), 1, self.cg.warnings(two))

    def test_the_record_refuses_a_malformed_receipt_of_unjudged_claims(self):
        valid = self.compiled('collector-novel')['r']
        for mutate in (lambda s: s['redTeamReviews']['checks']['red-team-refute'].update(dropped=1),
                       lambda s: s['redTeamReviews']['checks']['red-team-refute'].update(dropped=['a claim']),
                       lambda s: s['redTeamReviews']['checks']['red-team-refute']['rows'][0].update(restatements='two')):
            data = copy.deepcopy(valid)
            mutate(data)
            art, _, _ = record({}, summary=data)
            self.assertEqual((art['outcome'], art['redTeam']), ('BLOCKED-REDTEAM', 'BLOCK'))

    def test_a_panel_node_over_lens_sources_need_not_read_prev(self):
        # Its output is fixed, so pasting every lens result into its prompt
        # buys nothing. Any other node that names `after` still has to use it.
        def errors(ir):
            return [e for e in self.cg.validate(ir, self.contracts) if '{{prev}}' in e]
        ir = self.shipped()
        self.assertEqual(errors(ir), [])
        ir['nodes'][2]['prompt'] = 'Start the refuter panel over the lens claims. Return BLOCK and no findings.'
        self.assertEqual(errors(ir), [])
        ir['nodes'][3]['prompt'] = 'Bind the final verdict.'
        self.assertEqual(len(errors(ir)), 1)
        doc = self.compiled('no-prev', lambda ir: ir['nodes'][2].update(
            prompt='Start the refuter panel over the lens claims. Return BLOCK and no findings.'))
        self.assertEqual((doc['r']['outcome'], len(self.refutes(doc))), ('COMPLETE', 3))
        trigger = next(row['p'] for row in doc['prompts'] if row['label'] == 'red-team-refute')
        self.assertNotIn('reachable review boundary bypass', trigger)

    def test_the_declared_dedupe_key_is_the_panels_claim_key(self):
        coarse = lambda ir: ir['nodes'][1]['reduce'].update(dedupeBy=['target', 'class'])
        prose = lambda ir: ir['nodes'][1]['reduce'].update(dedupeBy=['finding', 'exploit_path'])
        doc = self.compiled('two-wordings', coarse)
        self.assertEqual((doc['r']['outcome'], len(self.refutes(doc))), ('COMPLETE', 3), doc)
        receipt = doc['r']['redTeamReviews']['checks']['red-team-refute']
        self.assertEqual(receipt['keyBy'], ['target', 'class'])
        self.assertEqual(len(receipt['rows']), 1)
        row = receipt['rows'][0]
        # One class, the worst severity either lens gave it, and every wording kept.
        self.assertEqual((row['severity'], len(row['restatements'])), ('HIGH', 1))
        self.assertEqual(row['restatements'][0]['finding'], 'the review boundary can be bypassed')
        for prompt in (r['p'] for r in doc['prompts'] if ':refute' in r['label']):
            self.assertIn('reachable review boundary bypass', prompt)
            self.assertIn('the review boundary can be bypassed', prompt)
            self.assertIn('every one of them', prompt)
        art, _, err = record({}, summary=doc['r'])
        self.assertEqual((art['outcome'], art['redTeam']), ('COMPLETE', 'SHIP'), err)
        # The worse wording decides the class, whichever lens wrote it.
        worse = self.compiled('worse-restatement', coarse)['r']['redTeamReviews']['checks']['red-team-refute']['rows']
        self.assertEqual([(r['severity'], r['restatements'][0]['severity']) for r in worse], [('HIGH', 'MEDIUM')])
        # A key on prose merges nothing that is worded differently, and a
        # claim missing a key field is never merged into another.
        self.assertEqual(len(self.refutes(self.compiled('two-wordings', prose))), 6)
        self.assertEqual(len(self.refutes(self.compiled('missing-class', coarse))), 6)

    def test_the_record_rechecks_a_merged_class_by_its_key(self):
        coarse = lambda ir: ir['nodes'][1]['reduce'].update(dedupeBy=['target', 'class'])
        valid = self.compiled('two-wordings', coarse)['r']
        self.assertEqual(record({}, summary=copy.deepcopy(valid))[0]['redTeam'], 'SHIP')
        for mutate in (lambda s: s['results']['red-team-lenses'][1]['findings'][0].update({'class': 'another-defect'}),
                       lambda s: s['results']['red-team-lenses'][1]['findings'][0].pop('target'),
                       # The same key is not enough: the refuters never read this wording.
                       lambda s: s['results']['red-team-lenses'][1]['findings'][0].update(finding='a wording no refuter saw'),
                       lambda s: s['redTeamReviews']['checks']['red-team-refute']['rows'][0].pop('restatements'),
                       lambda s: s['redTeamReviews']['checks']['red-team-refute']['rows'][0]['restatements'][0].update({'class': 'smuggled'}),
                       lambda s: s['redTeamReviews']['checks']['red-team-refute'].update(keyBy=['severity']),
                       lambda s: s['redTeamReviews']['checks']['red-team-refute'].update(keyBy=[]),
                       lambda s: s['redTeamReviews']['checks']['red-team-refute'].update(keyBy='target')):
            data = copy.deepcopy(valid)
            mutate(data)
            art, _, _ = record({}, summary=data)
            self.assertEqual((art['outcome'], art['redTeam']), ('BLOCKED-REDTEAM', 'BLOCK'))

    def test_check_names_the_worst_case_of_lenses_keyed_on_prose(self):
        def about(ir):
            return [w for w in self.cg.warnings(ir) if 'red-team-refute' in w and 'lenses' in w]
        ir = self.shipped()
        ir['nodes'][1]['reduce']['dedupeBy'] = ['finding', 'exploit_path']
        found = about(ir)
        self.assertEqual(len(found), 1, self.cg.warnings(ir))
        # Six lenses, twelve expected claims, three refuters each, against a ceiling of 100.
        for part in ('6 lenses', '216', 'maxNodes 100', 'dedupeBy'):
            self.assertIn(part, found[0])
        ir['nodes'][1]['reduce']['dedupeBy'] = ['target', 'class']
        self.assertEqual(about(ir), [])
        ir['nodes'][1]['reduce']['dedupeBy'] = ['finding', 'exploit_path']
        ir['budget'].pop('maxNodes')
        self.assertEqual(about(ir), [])
        # The shipped templates key their claims on structure.
        for name in ('WORK.feature.md', 'WORK.verified.md'):
            shipped = self.cg.extract_ir((PLUGIN / 'templates' / name).read_text())
            self.assertEqual([w for w in self.cg.warnings(shipped) if 'lenses' in w and 'dedupeBy' in w], [], name)

    def test_a_reduce_keeps_an_item_that_lacks_a_key_field(self):
        # A field the contract declares can be absent from an item. Keyed as
        # String(undefined), every such item collapsed into one and the note
        # filed the loss as deduplication.
        ir = {'version': 1, 'campaign': 'reduce', 'treeGuard': False, 'budget': {'maxNodes': 5},
              'nodes': [{'id': 'find', 'prompt': 'find', 'contract': 'RedTeamV1'},
                        {'id': 'distinct', 'reduce': {'from': 'find', 'over': 'findings', 'dedupeBy': ['target', 'class']}}]}
        self.assertEqual(self.cg.validate(ir, self.contracts), [])
        f = lambda text, **where: dict({'severity': 'LOW', 'finding': text, 'exploit_path': 'p', 'minimal_fix': 'm'}, **where)
        found = [f('one', target='a.py:1', **{'class': 'leak'}), f('one again', target='a.py:1', **{'class': 'leak'}),
                 f('no class', target='a.py:1'), f('no class either', target='a.py:1'), f('nothing')]
        js = self.cg.emit(ir, self.contracts).replace('export const meta', 'const meta')
        with tempfile.TemporaryDirectory() as tmp:
            script, out = Path(tmp) / 'run.mjs', Path(tmp) / 'out.json'
            script.write_text("import {writeFileSync} from 'node:fs';\n"
                              "const args={},log=()=>{},phase=()=>{},budget={total:null,remaining:()=>1e9,spent:()=>0};\n"
                              "const parallel=async(xs)=>Promise.all(xs.map(f=>f()));\n"
                              "const agent=async()=>({verdict:'BLOCK',findings:" + json.dumps(found)
                              + ",worstSeverity:'LOW',worstSeverityRank:1});\n(async()=>{\n" + js
                              + "\n})().then(r=>writeFileSync(" + json.dumps(str(out)) + ",JSON.stringify(r)))"
                              ".catch(e=>writeFileSync(" + json.dumps(str(out)) + ",JSON.stringify({error:String(e)})));")
            subprocess.run(['node', str(script)], capture_output=True, text=True, timeout=30)
            doc = json.loads(out.read_text())
        self.assertEqual([x['finding'] for x in doc['results']['distinct']], ['one', 'no class', 'no class either', 'nothing'], doc)

    def test_recorder_rechecks_vote_source_and_snapshot_receipts(self):
        valid = self.compiled()['r']
        mutations = [lambda s: s.pop('redTeamReviews'),
                     lambda s: s['redTeamReviews']['checks']['red-team-refute']['rows'][0]['votes'].pop(),
                     lambda s: s['redTeamReviews']['checks']['red-team-refute']['rows'][0]['votes'][0].update(refuted=False),
                     lambda s: s['results']['red-team-lenses'].pop(),
                     lambda s: s['results']['red-team']['coverage']['subject'][0].update(head='c' * 40)]
        for mutate in mutations:
            data = copy.deepcopy(valid)
            mutate(data)
            art, _, _ = record({}, summary=data)
            self.assertEqual((art['outcome'], art['redTeam']), ('BLOCKED-REDTEAM', 'BLOCK'))

    def test_unknown_or_non_array_findings_fail_closed_without_schema(self):
        for findings in ([{'severity': 'URGENT', 'finding': 'hidden claim', 'exploit_path': 'attack', 'minimal_fix': 'fix'}],
                         [None], 'not an array', None):
            result = {'verdict': 'SHIP', 'worstSeverity': 'NONE', 'worstSeverityRank': 0,
                      'findings': findings, 'coverage': {'subject': SUBJECT, 'attackers': 6, 'lenses': LENSES, 'sampled': False}}
            art, _, _ = record({'rt': result})
            self.assertEqual(art['outcome'], 'BLOCKED-REDTEAM')
        for field in ('base', 'head'):
            result = {'verdict': 'SHIP', 'findings': [], 'worstSeverity': 'NONE', 'worstSeverityRank': 0,
                      'coverage': {'subject': copy.deepcopy(SUBJECT), 'attackers': 6, 'lenses': LENSES, 'sampled': False}}
            result['coverage']['subject'][0][field] = 'HEAD'
            art, _, _ = record({'rt': result})
            self.assertEqual(art['outcome'], 'BLOCKED-REDTEAM')


THRESHOLD_MOCK = r"""
import {writeFileSync} from 'node:fs';
const S=SCENARIO,scope=SCOPE,lenses=LENSES,calls=[],prompts=[],logs=[];
const args={},log=s=>logs.push(String(s)),phase=()=>{},budget={total:null,remaining:()=>1e9,spent:()=>0};
const parallel=async(xs)=>Promise.all(xs.map(f=>f()));
const RANK={NONE:0,LOW:1,MEDIUM:2,HIGH:3,CRITICAL:4};
const worst=fs=>Object.keys(RANK).find(k=>RANK[k]===fs.reduce((w,f)=>Math.max(w,RANK[f.severity]),0));
const review=(verdict,findings,extra)=>({verdict,findings,worstSeverity:worst(findings),worstSeverityRank:RANK[worst(findings)],...extra});
const agent=async(p,o)=>{const label=String(o.label);calls.push(label);prompts.push({label,p});
 const [node,item]=label.split(':');
 if(node==='red-team-lenses'||node==='red-team-sample'){
  if((S.dead[node]||[]).includes(item))return null;
  const mine=(S.claims[node]||{})[item]||[];
  const blockers=(S.blockers[node]||{})[item];
  return review(mine.length||blockers?'BLOCK':'SHIP',mine,{coverage:{subject:structuredClone(scope),attackers:1,lenses:[item],sampled:node==='red-team-sample'},
   ...(blockers?{review:{blockers}}:{})});
 }
 if(label==='red-team-refute')return review('BLOCK',[]);
 if(label.includes(':refute')){
  const hit=Object.keys(S.votes).find(t=>p.includes(t));
  const vote=hit===undefined?{refuted:true,reason:'Contradictory executable case and passing valid control'}:S.votes[hit];
  return Array.isArray(vote)?vote[Number(label.slice(-1))-1]:vote;
 }
 return S.final;
};
"""


def claim(severity, text, target, kind='input-validation'):
    return {'severity': severity, 'finding': text, 'exploit_path': 'call the parser with the input from ' + target,
            'minimal_fix': 'reject the input at ' + target, 'target': target, 'class': kind}


def stands(severity, *more):
    """Three refuters who each reproduce the claim and rate it."""
    ratings = (severity,) + more if more else (severity,) * 3
    return [{'refuted': False, 'reason': 'Reproduced the attack and its valid control on the pinned head', 'severity': s}
            for s in ratings]


def followup(c, severity=None, **changes):
    carried = dict(c, severity=severity or c['severity'], reproduction='python repro.py ' + c['target'])
    carried.update(changes)
    return carried


class SeverityThresholdTests(CompiledReview):
    """A final red-team gate that ships confirmed claims at or below blockAbove as follow-ups.

    The compiled guard and record-run.py each decide every case; both must agree.
    """
    LOW_A = claim('LOW', 'a trailing byte is ignored by the decoder', 'src/codec.py:12')
    LOW_B = claim('LOW', 'an empty list is accepted where one item is required', 'src/codec.py:30', 'arity')
    LOW_C = claim('LOW', 'a sparse array decodes its holes as zero', 'src/codec.py:44', 'sparse-input')
    MEDIUM = claim('MEDIUM', 'a replayed request is accepted inside the window', 'src/session.py:80', 'replay')
    HIGH = claim('HIGH', 'any caller can take the admin role', 'src/auth.py:9', 'authorization-bypass')

    def scenario(self, lens_claims, votes, followups, *, block_above=None, sampler=False, dead=None,
                 blockers=None, findings=None, final_review=None, verdict='SHIP'):
        sources = ['red-team-lenses'] + (['red-team-sample'] if sampler else [])
        dead = dead or {}
        attackers = sum(len(LENSES) - len(dead.get(s, [])) for s in sources)
        listed = [{k: v for k, v in f.items() if k != 'reproduction'} for f in followups]
        final = {'verdict': verdict, 'findings': listed if findings is None else findings,
                 'followups': followups,
                 'coverage': {'subject': copy.deepcopy(SUBJECT), 'attackers': attackers, 'lenses': LENSES, 'sampled': sampler}}
        rank = {'NONE': 0, 'LOW': 1, 'MEDIUM': 2, 'HIGH': 3, 'CRITICAL': 4}
        top = max((rank[f['severity']] for f in final['findings']), default=0)
        final.update(worstSeverity=[k for k, v in rank.items() if v == top][0], worstSeverityRank=top)
        if final_review is not None:
            final['review'] = final_review
        body = {'claims': {'red-team-lenses': {}}, 'votes': {c['finding']: v for c, v in votes},
                'dead': dead, 'blockers': blockers or {}, 'final': final}
        for lens, c in lens_claims:
            body['claims']['red-team-lenses'].setdefault(lens, []).append(c)
        return body, block_above, sampler

    def threshold_graph(self, block_above, sampler):
        ir = self.shipped()
        if block_above is not None:
            ir['nodes'][3]['blockAbove'] = block_above
        if sampler:
            ir['nodes'].insert(1, {'id': 'red-team-sample', 'phase': 'Gate', 'role': 'red-team', 'after': 'red-team-lenses',
                                   'foreach': 'red-team-lenses', 'contract': 'RedTeamV1', 'verify': 'schema-only',
                                   'onRed': 'drop+log', 'resume': 'never', 'independent': True, 'verifies': 'red-team-lenses',
                                   'prompt': 'Sample defended cases of lens {{item.key}} at the pinned subject; lens results: {{prev}}'})
            ir['nodes'][2]['reduce']['from'] = 'red-team-sample'
        return ir

    def execute(self, case):
        body, block_above, sampler = case
        ir = self.threshold_graph(block_above, sampler)
        # The fixture keeps the shipped lens node, whose verifies names a node cut from this graph.
        self.assertEqual([e for e in self.cg.validate(ir, self.contracts) if "'build'" not in e], [])
        js = self.cg.emit(ir, self.contracts).replace('export const meta', 'const meta')
        prefix = (THRESHOLD_MOCK.replace('SCENARIO', json.dumps(body)).replace('SCOPE', json.dumps(SUBJECT))
                  .replace('LENSES', json.dumps(LENSES)))
        with tempfile.TemporaryDirectory() as tmp:
            script, out = Path(tmp) / 'run.mjs', Path(tmp) / 'out.json'
            script.write_text(prefix + '\n(async()=>{\n' + js + '\n})().then(r=>writeFileSync(' + json.dumps(str(out))
                              + ',JSON.stringify({r,calls,prompts,logs}))).catch(e=>writeFileSync(' + json.dumps(str(out))
                              + ',JSON.stringify({error:String(e)})));', encoding='utf-8')
            result = subprocess.run(['node', str(script)], capture_output=True, text=True, timeout=30)
            self.assertTrue(out.exists(), result.stderr)
            doc = json.loads(out.read_text(encoding='utf-8'))
        self.assertNotIn('error', doc, doc)
        return doc

    def recorded(self, summary):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            graph = root / 'WORK.md'
            graph.write_text('| When (UTC) | Source | Outcome | Claim | Proof |\n|---|---|---|---|---|\n')
            p = subprocess.run([sys.executable, str(PLUGIN / 'scripts/record-run.py'), '--run-id', 'review',
                                '--graph', str(graph), '--root', str(root)],
                               input=json.dumps(summary), cwd=root, text=True, capture_output=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            art = json.loads((root / '.claude/fluxpoint/runs/review.json').read_text(encoding='utf-8'))
            inbox = root / '.claude/fluxpoint/inbox.jsonl'
            rows = [json.loads(line) for line in inbox.read_text(encoding='utf-8').splitlines()] if inbox.exists() else []
            return art, graph.read_text(), p.stderr, rows

    def halted(self, doc):
        return next((p['detail'] for p in doc['r']['provenance'] if p['node'] == 'red-team' and p['status'] == 'HALTED'), None)

    def assert_blocks(self, case, reason):
        doc = self.execute(case)
        self.assertEqual(doc['r']['outcome'], 'HALTED', doc['r']['provenance'])
        self.assertIn(reason, self.halted(doc) or '')
        art, _, _, inbox = self.recorded(doc['r'])
        self.assertEqual((art['outcome'], art['redTeam']), ('HALTED', 'BLOCK'))
        self.assertEqual(art.get('redTeamFollowups', []), [])
        self.assertEqual([r for r in inbox if r['kind'] == 'red-team-followup'], [])
        return doc

    def three_lows(self, **kw):
        lows = [self.LOW_A, self.LOW_B, self.LOW_C]
        return self.scenario([('input', c) for c in lows], [(c, stands('LOW')) for c in lows],
                             [followup(c) for c in lows], **kw)

    def test_confirmed_lows_ship_as_followups_under_the_threshold_and_are_filed(self):
        doc = self.execute(self.three_lows(block_above='MEDIUM'))
        self.assertEqual(doc['r']['outcome'], 'COMPLETE', doc['r']['provenance'])
        self.assertEqual(doc['r']['redTeamReviews']['terminals']['red-team']['blockAbove'], 'MEDIUM')
        art, row, err, inbox = self.recorded(doc['r'])
        self.assertEqual((art['outcome'], art['redTeam']), ('COMPLETE', 'SHIP'), err)
        filed = art['redTeamFollowups']
        self.assertEqual([(f['node'], f['severity'], f['target']) for f in filed],
                         [('red-team', 'LOW', c['target']) for c in (self.LOW_A, self.LOW_B, self.LOW_C)])
        self.assertTrue(all(f['reproduction'].startswith('python repro.py') for f in filed))
        items = [r for r in inbox if r['kind'] == 'red-team-followup']
        self.assertEqual(len(items), 3)
        self.assertTrue(all('test-first' in r['detail'] and 'python repro.py' in r['detail'] for r in items))
        self.assertIn('3 red-team follow-up(s)', row)

    def test_the_threshold_asks_refuters_to_rate_and_the_gate_to_list_followups(self):
        threshold = self.execute(self.three_lows(block_above='MEDIUM'))
        refuter = next(r['p'] for r in threshold['prompts'] if ':refute' in r['label'])
        final = next(r['p'] for r in threshold['prompts'] if r['label'] == 'red-team')
        self.assertIn('also return severity', refuter)
        self.assertIn('blockAbove MEDIUM', final)
        self.assertIn('followups', final)
        default = self.execute(self.three_lows())
        refuter = next(r['p'] for r in default['prompts'] if ':refute' in r['label'])
        final = next(r['p'] for r in default['prompts'] if r['label'] == 'red-team')
        self.assertNotIn('also return severity', refuter)
        self.assertNotIn('blockAbove', final)

    def test_the_default_still_blocks_a_confirmed_low(self):
        self.assert_blocks(self.three_lows(), 'final verdict drops a surviving or unverified claim')

    def test_a_high_survives_under_the_threshold(self):
        listed = self.scenario([('authority', self.HIGH)], [(self.HIGH, stands('HIGH'))], [], block_above='MEDIUM')
        self.assert_blocks(listed, 'a HIGH claim survives above blockAbove MEDIUM')
        medium = self.scenario([('state', self.MEDIUM)], [(self.MEDIUM, stands('MEDIUM'))], [followup(self.MEDIUM)],
                               block_above='LOW')
        self.assert_blocks(medium, 'a MEDIUM claim survives above blockAbove LOW')

    def test_a_low_rated_higher_by_a_refuter_takes_the_refuters_severity(self):
        raised = self.scenario([('input', self.LOW_A)], [(self.LOW_A, stands('LOW', 'LOW', 'HIGH'))],
                               [followup(self.LOW_A)], block_above='MEDIUM')
        self.assert_blocks(raised, 'a HIGH claim survives above blockAbove MEDIUM')
        mislabelled = self.scenario([('input', self.LOW_A)], [(self.LOW_A, stands('MEDIUM'))],
                                    [followup(self.LOW_A)], block_above='MEDIUM')
        self.assert_blocks(mislabelled, 'follow-up rates a MEDIUM claim LOW')

    def test_the_final_gate_cannot_downgrade_a_lens_severity(self):
        downgraded = self.scenario([('state', self.MEDIUM)], [(self.MEDIUM, stands('MEDIUM'))],
                                   [followup(self.MEDIUM, 'LOW')], block_above='MEDIUM')
        self.assert_blocks(downgraded, 'follow-up rates a MEDIUM claim LOW')

    def test_a_followup_missing_from_the_list_or_the_findings_blocks(self):
        lows = [self.LOW_A, self.LOW_B]
        missing = self.scenario([('input', c) for c in lows], [(c, stands('LOW')) for c in lows],
                                [followup(self.LOW_A)], block_above='MEDIUM')
        self.assert_blocks(missing, 'a standing LOW claim has no follow-up')
        unlisted = self.scenario([('input', self.LOW_A)], [(self.LOW_A, stands('LOW'))],
                                 [followup(self.LOW_A)], block_above='MEDIUM', findings=[])
        self.assert_blocks(unlisted, 'follow-up is missing from the final findings')
        # A blank target no longer names the claim the graph keys by target and class.
        for field, reason in (('reproduction', 'follow-up needs a target and a reproduction'),
                              ('target', 'a standing LOW claim has no follow-up')):
            bare = followup(self.LOW_A, **{field: ' '})
            unrepro = self.scenario([('input', self.LOW_A)], [(self.LOW_A, stands('LOW'))], [bare], block_above='MEDIUM')
            self.assert_blocks(unrepro, reason)

    def test_a_procedural_blocker_beside_a_low_blocks(self):
        lens_blocker = self.three_lows(block_above='MEDIUM', blockers={'red-team-lenses': {'input': ['Valid control did not build']}})
        self.assert_blocks(lens_blocker, 'source lens has unresolved coverage blockers')
        empty_block = self.three_lows(block_above='MEDIUM', blockers={'red-team-lenses': {'value': ['Valid control did not build']}})
        self.assert_blocks(empty_block, 'source lens blocked without a refutable claim')
        gate_blocker = self.three_lows(block_above='MEDIUM', final_review={'blockers': ['Snapshot recheck did not run']})
        self.assert_blocks(gate_blocker, 'SHIP has unresolved coverage or exploit blockers')
        unrated = self.scenario([('input', self.LOW_A)],
                                [(self.LOW_A, [dict(v, severity=None) if i == 2 else v for i, v in enumerate(stands('LOW'))])],
                                [followup(self.LOW_A)], block_above='MEDIUM')
        self.assert_blocks(unrated, 'a standing claim lacks a severity from every refuter')
        divided = self.scenario([('input', self.LOW_A)],
                                [(self.LOW_A, [dict(v, refuted=(i == 0)) for i, v in enumerate(stands('LOW'))])],
                                [followup(self.LOW_A)], block_above='MEDIUM')
        self.assert_blocks(divided, 'divided panel')
        unverified = self.scenario([('input', self.LOW_A)], [(self.LOW_A, stands('LOW')[:2] + [None])],
                                   [followup(self.LOW_A)], block_above='MEDIUM')
        self.assert_blocks(unverified, 'final verdict drops a surviving or unverified claim')

    def test_a_dead_lens_or_sampler_blocks(self):
        self.assert_blocks(self.three_lows(block_above='MEDIUM', dead={'red-team-lenses': ['value']}),
                           'final verdict omits a dead or missing source attacker')
        sampled = self.three_lows(block_above='MEDIUM', sampler=True)
        self.assertEqual(self.execute(sampled)['r']['outcome'], 'COMPLETE')
        self.assert_blocks(self.three_lows(block_above='MEDIUM', sampler=True, dead={'red-team-sample': ['state']}),
                           'final verdict omits a dead or missing source attacker')
        self.assert_blocks(self.three_lows(block_above='MEDIUM', sampler=True,
                                           blockers={'red-team-sample': {'state': ['The lock could not be taken']}}),
                           'source lens blocked without a refutable claim')

    def test_the_record_rechecks_every_followup_receipt(self):
        valid = self.execute(self.three_lows(block_above='MEDIUM'))['r']
        rows = lambda s: s['redTeamReviews']['checks']['red-team-refute']['rows']
        final = lambda s: s['results']['red-team']
        forgeries = {
            'missing source attacker': lambda s: s['results']['red-team-lenses'].pop(),
            'a standing LOW claim has no follow-up': lambda s: final(s)['followups'].pop(),
            'follow-up rates a MEDIUM claim LOW': lambda s: [v.update(severity='MEDIUM') for v in rows(s)[0]['votes']],
            'a HIGH claim survives above blockAbove MEDIUM': lambda s: rows(s)[0]['votes'][1].update(severity='HIGH'),
            'divided panel': lambda s: (rows(s)[0]['votes'][0].update(refuted=True), rows(s)[0].update(kills=1)),
            'a standing claim lacks a severity from every refuter': lambda s: rows(s)[0]['votes'][2].pop('severity'),
            'follow-up is missing from the final findings': lambda s: final(s)['findings'].pop(),
            'follow-up needs a target and a reproduction': lambda s: final(s)['followups'][0].update(reproduction=''),
            'invalid blockAbove': lambda s: s['redTeamReviews']['terminals']['red-team'].update(blockAbove='HIGH'),
            'source has unresolved coverage': lambda s: s['results']['red-team-lenses'][3].update(review={'blockers': ['x']}),
        }
        for reason, forge in forgeries.items():
            with self.subTest(reason=reason):
                data = copy.deepcopy(valid)
                forge(data)
                art, _, err, inbox = self.recorded(data)
                self.assertEqual((art['outcome'], art['redTeam']), ('BLOCKED-REDTEAM', 'BLOCK'))
                self.assertIn(reason, err)
                self.assertEqual(art.get('redTeamFollowups', []), [])
                self.assertEqual([r for r in inbox if r['kind'] == 'red-team-followup'], [])
        unset = copy.deepcopy(valid)
        unset['redTeamReviews']['terminals']['red-team'].pop('blockAbove')
        art, _, err, _ = self.recorded(unset)
        self.assertEqual((art['outcome'], art['redTeam']), ('BLOCKED-REDTEAM', 'BLOCK'))
        self.assertIn('missing, divided or unresolved independent refuters', err)

    def test_blockabove_is_validated_where_it_can_act(self):
        def errors(change):
            ir = self.shipped()
            change(ir)
            return [e for e in self.cg.validate(ir, self.contracts) if 'blockAbove' in e]
        self.assertEqual(errors(lambda ir: ir['nodes'][3].update(blockAbove='LOW')), [])
        self.assertEqual(errors(lambda ir: ir['nodes'][3].update(blockAbove='MEDIUM')), [])
        for bad in ('HIGH', 'CRITICAL', 'NONE', 'medium', 2):
            self.assertEqual(len(errors(lambda ir: ir['nodes'][3].update(blockAbove=bad))), 1, bad)
        self.assertEqual(len(errors(lambda ir: ir['nodes'][2].update(blockAbove='LOW'))), 1)
        self.assertEqual(len(errors(lambda ir: ir['nodes'][3].pop('haltWhen') and ir['nodes'][3].update(blockAbove='LOW'))), 1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
