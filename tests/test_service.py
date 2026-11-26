import json
from pathlib import Path
import tempfile
import unittest

from resizecourt.store import connect, replay, run

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'service.json'


class ServiceTrialTests(unittest.TestCase):
    def test_trial_uses_matched_runtime_and_preserves_unfinished_jobs(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'trial.sqlite'
            db = connect(path)
            events = json.loads(FIXTURE.read_bytes())
            results = [run(db, item['command'], item['input']) for item in events]
            self.assertEqual([r['decision'] for r in results[-3:]],
                             ['trial_unobserved', 'resize_effective', 'trial_recorded'])
            self.assertEqual([(j['job'], j['old_finish'], j['new_finish']) for j in results[-1]['jobs']],
                             [('A', 2, 1), ('B', None, 2), ('C', None, None)])
            self.assertEqual(run(db, 'service', events[-1]['input']), results[-1])
            db.close()
            self.assertTrue(replay(path)['verified'])

    def test_invalid_trace_does_not_consume_the_trial(self):
        db = connect(':memory:')
        events = json.loads(FIXTURE.read_bytes())
        for item in events[:-1]:
            run(db, item['command'], item['input'])
        good = events[-1]['input']
        bad = {**good, 'event_id': 'bad', 'jobs': good['jobs'] + [good['jobs'][0]]}
        self.assertEqual(run(db, 'service', bad), {'decision': 'trial_invalid'})
        self.assertEqual(run(db, 'service', good)['decision'], 'trial_recorded')
        db.close()
