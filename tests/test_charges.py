import json
import tempfile
import unittest
from pathlib import Path

from resizecourt.store import connect, one, replay, run

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'charges.json'


class ChargeTests(unittest.TestCase):
    def test_post_rate_slices_and_reverse_without_deleting_charge(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / 'charges.sqlite')
            db = connect(path)
            items = json.loads(FIXTURE.read_bytes())
            results = [run(db, e['command'], e['input']) for e in items]
            self.assertEqual(results[7]['decision'], 'charge_denied')
            self.assertEqual(results[9]['decision'], 'tariff_gap')
            self.assertEqual(results[11], {'decision':'charge_posted','amount':26,'lines':[
                {'tariff':'old','from':8,'to':10,'amount':8},
                {'tariff':'new','from':10,'to':13,'amount':18},
            ]})
            self.assertEqual(results[12]['decision'], 'charge_conflict')
            self.assertEqual(results[13], {'decision':'charge_reversed','credit':-26})
            self.assertEqual(one(db, 'SELECT COUNT(*) n FROM resize_charges')['n'], 1)
            self.assertEqual(run(db,'charge',items[-1]['input']), results[-1])
            db.close()
            self.assertTrue(replay(path)['verified'])
