from pathlib import Path
import json
import unittest

from resizecourt.store import connect, run, rows


class SlabResizeTests(unittest.TestCase):
    def test_live_extent_relocation_allows_real_tail_grant(self):
        db = connect(':memory:')
        self.addCleanup(db.close)
        fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'slab_resize.json'
        events = json.loads(fixture.read_text(encoding='utf-8'))
        result = {e['input']['event_id']: run(db, e['command'], e['input']) for e in events}
        self.assertEqual(result['ordinary-shrink']['decision'], 'shrink_order_opened')
        self.assertEqual(result['ordinary-shrink']['move'], 'A')
        self.assertEqual(result['ordinary-give']['decision'], 'tail_unavailable')
        # Advancing the planned order finishes B and the shrink.
        advanced = run(db, 'bankresize', {
            'event_id': 'ordinary-advance', 'op': 'advance',
            'bank': 'ordinary', 'order': 'ordinary-shrink'})
        self.assertEqual(advanced['decision'], 'shrink_order_completed')
        granted = run(db, 'bankresize', {
            'event_id': 'ordinary-give-retry', 'op': 'claim-tail',
            'bank': 'ordinary', 'id': 'ordinary-claim-retry',
            'start': 6, 'length': 3, 'consumer': 'next'})
        self.assertEqual(granted['decision'], 'tail_granted')
        self.assertEqual(result['manual-shrink'], {'decision': 'shrink_order_completed',
                                                   'order': 'manual-shrink',
                                                   'end_page': 6, 'step': 1, 'moves': ['B']})
        self.assertEqual(result['manual-read-A'], {'decision': 'extent_read', 'start': 0, 'data': ['a0','a1']})
        self.assertEqual(result['manual-read-B'], {'decision': 'extent_read', 'start': 3, 'data': ['b0','b1','b2']})
        self.assertEqual(result['manual-give']['decision'], 'tail_granted')
        self.assertEqual(result['leased-move-A']['decision'], 'move_denied')
        self.assertEqual(result['leased-shrink']['decision'], 'shrink_blocked')
        self.assertEqual(result['leased-give']['decision'], 'tail_unavailable')
        self.assertEqual(len(rows(db, 'SELECT * FROM tail_assignments')), 2)
