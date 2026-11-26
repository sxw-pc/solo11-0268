import json
import tempfile
import unittest
from pathlib import Path

from resizecourt.store import connect, one, replay, run

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'workload.json'


class WorkloadTests(unittest.TestCase):
    def test_only_real_probe_work_allows_effective_observation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'workload.sqlite')
            db = connect(path)
            results = [run(db, row['command'], row['input']) for row in json.loads(FIXTURE.read_bytes())]
            self.assertEqual(results[-4:], [
                {'decision': 'workload_unproven'},
                {'decision': 'workload_shortfall', 'completed': 4, 'pending': 4},
                {'decision': 'workload_proved', 'completed': 7, 'pending': 1},
                {'decision': 'resize_effective'},
            ])
            self.assertEqual(one(db, 'SELECT COUNT(*) n FROM workload_proofs')['n'], 1)
            db.close()
            self.assertTrue(replay(path)['verified'])

    def test_profile_is_immutable_after_dispatch(self):
        items = json.loads(FIXTURE.read_bytes())
        db = connect(':memory:')
        self.addCleanup(db.close)
        for item in items[:7]:
            run(db, item['command'], item['input'])
        changed = dict(items[4]['input'], event_id='change-profile', required=1)
        self.assertEqual(run(db, 'request', changed), {'decision': 'workload_profile_denied'})
