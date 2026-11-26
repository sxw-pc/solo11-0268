import json,tempfile,unittest
from pathlib import Path
import resizecourt
from resizecourt.store import connect,run,replay,one,rows

ROOT=Path(__file__).resolve().parents[1]
class BusinessTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'db.sqlite';self.db=connect(str(self.path))
    def tearDown(self):self.db.close();self.tmp.cleanup()
    def feed(self,name):
        commands=json.loads((ROOT/'fixtures'/name).read_text(encoding='utf-8'))
        return [run(self.db,v['command'],v['input']) for v in commands]
    def test_end_to_end_persists_independent_decisions(self):
        result=self.feed('path.json')
        self.assertGreaterEqual(len(result),10)
        self.assertEqual(one(self.db,"SELECT status FROM resize_requests WHERE id='req'")['status'],'effective')
        self.assertEqual(one(self.db,"SELECT status FROM capacity_claims WHERE id='claim'")['status'],'consumed')
    def test_failure_changes_result_without_erasing_prior_state(self):
        results=self.feed('path.json')
        self.assertIn('observation_denied',[r['decision'] for r in results])
        self.assertTrue(rows(self.db,'SELECT * FROM events'))
    def test_replay_and_event_conflict(self):
        self.feed('path.json')
        event=json.loads((ROOT/'fixtures'/'path.json').read_text(encoding='utf-8'))[0]
        self.assertEqual(run(self.db,event['command'],event['input']),json.loads(one(self.db,'SELECT result FROM events WHERE event_id=?',(event['input']['event_id'],))['result']))
        changed=dict(event['input'],op='changed')
        self.assertEqual(run(self.db,event['command'],changed)['decision'],'event_identity_conflict')
        report=replay(str(self.path))
        self.assertTrue(report['verified'],report['divergences'])
    def test_six_fixtures_are_runnable(self):
        for command in ['request', 'capacity', 'runtime']:
            for kind in ('normal','failure'):
                with self.subTest(command=command,kind=kind):
                    db=connect(':memory:')
                    for v in json.loads((ROOT/'fixtures'/f'{command}_{kind}.json').read_text(encoding='utf-8')):
                        run(db,v['command'],v['input'])
                    self.assertGreaterEqual(one(db,'SELECT COUNT(*) n FROM events')['n'],1)
                    db.close()
    def test_module_origin(self):
        self.assertEqual(Path(resizecourt.__file__).resolve().parents[1],ROOT)
    def test_runtime_mismatch_requires_observed_rollback(self):
        events=json.loads((ROOT/'fixtures'/'path.json').read_text(encoding='utf-8'))
        for event in events[:6]:run(self.db,event['command'],event['input'])
        self.assertEqual(run(self.db,'runtime',{'event_id':'mismatch','op':'observe-limit','id':'mismatch','request':'req','uid':'u1','generation':1,'cpu':3,'at':5})['decision'],'limit_mismatch')
        self.assertEqual(run(self.db,'runtime',{'event_id':'rollback','op':'rollback','id':'rollback','request':'req','at':6})['decision'],'rollback_pending')
        self.assertEqual(run(self.db,'runtime',{'event_id':'bad-rollback','op':'rollback-observe','case':'rollback','uid':'u1','cpu':3})['decision'],'rollback_unproven')
        self.assertEqual(run(self.db,'runtime',{'event_id':'good-rollback','op':'rollback-observe','case':'rollback','uid':'u1','cpu':2})['decision'],'rollback_complete')
        self.assertEqual(one(self.db,"SELECT status FROM node_reservations WHERE id='reserve'")['status'],'released')
    def test_node_capacity_and_tenant_quota_are_separate_gates(self):
        events=json.loads((ROOT/'fixtures'/'path.json').read_text(encoding='utf-8'))
        for event in events[:4]:run(self.db,event['command'],event['input'])
        self.assertEqual(run(self.db,'capacity',{'event_id':'node-small','op':'node','id':'n1','generation':2,'cpu':5,'allocated':4})['decision'],'node_recorded')
        self.assertEqual(run(self.db,'capacity',{'event_id':'reserve-fail','op':'node-reserve','id':'reserve-fail','claim':'claim-fail','request':'req','node':'n1'})['decision'],'node_insufficient')
        self.assertEqual(one(self.db,"SELECT status FROM resize_requests WHERE id='req'")['status'],'held')
    def test_one_request_cannot_reserve_two_nodes(self):
        events=json.loads((ROOT/'fixtures'/'path.json').read_text(encoding='utf-8'))
        for event in events[:5]:run(self.db,event['command'],event['input'])
        self.assertEqual(run(self.db,'capacity',{'event_id':'n2','op':'node','id':'n2','generation':1,'cpu':8,'allocated':2})['decision'],'node_recorded')
        self.assertEqual(run(self.db,'capacity',{'event_id':'reserve-2','op':'node-reserve','id':'reserve-2','claim':'claim-2','request':'req','node':'n2'})['decision'],'request_already_reserved')
        self.assertEqual(one(self.db,"SELECT COUNT(*) n FROM node_reservations WHERE request='req' AND status='active'")['n'],1)
    def test_offline_node_cannot_confirm_resize_and_rollback_is_terminal(self):
        events=json.loads((ROOT/'fixtures'/'path.json').read_text(encoding='utf-8'))
        for event in events[:6]:run(self.db,event['command'],event['input'])
        self.assertEqual(run(self.db,'capacity',{'event_id':'node-fail-early','op':'node-fail','node':'n1'})['decision'],'node_fenced')
        observation={'event_id':'observe-offline','op':'observe-limit','id':'observe-offline','request':'req','uid':'u1','generation':1,'cpu':4,'at':7}
        self.assertEqual(run(self.db,'runtime',observation)['decision'],'capacity_stale')
        self.assertEqual(run(self.db,'runtime',{'event_id':'rollback-offline','op':'rollback','id':'rollback-offline','request':'req','at':8})['decision'],'rollback_pending')
        self.assertEqual(run(self.db,'runtime',dict(observation,event_id='observe-after-rollback',id='observe-after-rollback'))['decision'],'observation_denied')
        self.assertEqual(run(self.db,'runtime',{'event_id':'rollback-confirm','op':'rollback-observe','case':'rollback-offline','uid':'u1','cpu':2})['decision'],'rollback_complete')
    def test_cancel_releases_node_reservation_and_old_claim(self):
        events=json.loads((ROOT/'fixtures'/'path.json').read_text(encoding='utf-8'))
        for event in events[:5]:run(self.db,event['command'],event['input'])
        self.assertEqual(run(self.db,'request',{'event_id':'cancel','op':'cancel','request':'req'})['decision'],'resize_cancelled')
        self.assertEqual(one(self.db,"SELECT status FROM node_reservations WHERE id='reserve'")['status'],'released')
        self.assertEqual(one(self.db,"SELECT status FROM capacity_claims WHERE id='claim'")['status'],'cancelled')
        self.assertEqual(run(self.db,'runtime',{'event_id':'late-apply','op':'runtime-apply','id':'late-apply','request':'req'})['decision'],'apply_denied')

print('module_file',resizecourt.__file__)
