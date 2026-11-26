import json
from pathlib import Path
import tempfile
import unittest

from resizecourt.store import connect, one, replay, run

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'offers.json'


class OfferTests(unittest.TestCase):
    def test_tariff_coverage_and_purchase_balance(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'offers.sqlite'
            db = connect(path)
            events = json.loads(FIXTURE.read_bytes())
            results = [run(db, item['command'], item['input']) for item in events]
            self.assertEqual(results[2], {'decision': 'offer_tariff_gap'})
            self.assertEqual(results[4]['amount'], 12)
            self.assertEqual(results[5]['amount'], 6)
            self.assertEqual(results[6], {'decision': 'offer_purchase_denied'})
            self.assertEqual(results[7], {'decision': 'offer_bought', 'spent': 12, 'balance': 4})
            self.assertEqual(results[8], {'decision': 'offer_insufficient_balance'})
            self.assertEqual(run(db, 'offers', events[7]['input']), results[7])
            self.assertEqual(one(db, 'SELECT balance FROM offer_budgets'), {'balance': 4})
            db.close()
            self.assertTrue(replay(path)['verified'])
