import json
import tempfile
import unittest
from pathlib import Path

from resizecourt.store import connect, one, replay, run

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'allocation.json'


class AllocationTests(unittest.TestCase):
    def test_adoption_frees_the_double_charge_and_replays(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'node.sqlite')
            db = connect(path)
            events = json.loads(FIXTURE.read_text())
            results = [run(db, item['command'], item['input']) for item in events]
            self.assertEqual(results[-5:], [
                {'decision': 'sample_unproven', 'request': 'next'},
                {'decision': 'sample_reconciled', 'adopted': ['req']},
                {'decision': 'sample_lost_adoption'},
                {'decision': 'node_reserved', 'remaining': 0},
                {'decision': 'apply_dispatched'},
            ])
            self.assertEqual(one(db, "SELECT status FROM node_reservations WHERE id='reserve'")['status'], 'adopted')
            self.assertEqual(run(db, events[-4]['command'], events[-4]['input']), results[-4])
            db.close()
            self.assertTrue(replay(path)['verified'])

    def test_capacity_change_invalidates_pending_claim(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        events = json.loads(FIXTURE.read_text())
        for item in events[:6]:
            run(db, item['command'], item['input'])
        result = run(db, 'capacity', dict(event_id='s', op='allocation-sample', node='n1', generation=2, cpu=8, allocated=4, included=[]))
        self.assertEqual(result['decision'], 'sample_reconciled')
        self.assertEqual(one(db, "SELECT status FROM capacity_claims WHERE id='claim'")['status'], 'review')
        self.assertEqual(run(db, 'runtime', events[6]['input'])['decision'], 'capacity_stale')
