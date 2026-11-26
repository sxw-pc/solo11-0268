import json
from pathlib import Path
import tempfile
import unittest

from resizecourt.store import connect, replay, run

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'thermal.json'


class CoolingTests(unittest.TestCase):
    def test_measured_heat_changes_the_actual_limit_decision(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'cooling.sqlite'
            db = connect(path)
            results = [run(db,item['command'],item['input']) for item in json.loads(FIXTURE.read_bytes())]
            self.assertEqual(results[0], {'decision':'cooling_within_limit','temperatures':[14,16,18],
                                         'peak':18,'actual_ticks':[]})
            self.assertEqual(results[2], {'decision':'cooling_limit_exceeded','temperatures':[20,22,24],
                                         'peak':24,'actual_ticks':[0]})
            self.assertEqual(results[3], {'decision':'power_tick_not_next'})
            self.assertEqual(results[5]['temperatures'], [20,18,20])
            db.close()
            self.assertTrue(replay(path)['verified'])
