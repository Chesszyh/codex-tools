import csv
import gzip
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import retention
from monitor import Session, Store, stamp
from test_monitor import START, ITEM_DONE, BOUNDARY, usage


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.store = Store(self.path)
        self.addCleanup(self.store.con.close)
        self.now = 10 * 86400
        self.cutoff = self.now - 3 * 86400

    def request(self, start, log_id):
        session = Session('abc', 'Synthetic', None, seeded=True)
        session.log(log_id, start, START)
        session.log(log_id + 1, start + 10, ITEM_DONE)
        session.log(log_id + 2, start + 11, BOUNDARY)
        session.event(usage(start + 11, 100))
        return session.collect(0)[0]

    def observe(self, when, status, elapsed):
        self.store.observe(dict(now=when, sessions=[dict(
            thread_id='abc', status=status, request_started=None, elapsed_seconds=elapsed,
            last_request_tps=None, recent_request_tps=None, window_tps=0)]))

    def test_expired_rows_are_summarized_once_and_boundary_is_retained(self):
        old = self.request(self.cutoff - 20, 1)
        boundary = self.request(self.cutoff - 10, 10)
        self.store.add([old, boundary])
        self.observe(self.cutoff - 1, '生成中', 12)
        self.observe(self.cutoff, '空闲', None)
        (self.path / 'observations.csv').write_text('legacy duplicate')
        result = self.store.maintain(self.now)
        self.assertEqual((result['requests_removed'], result['observations_removed']), (1, 1))
        self.assertEqual(self.store.history(), [boundary])
        summary = self.store.con.execute('SELECT * FROM request_daily').fetchone()
        self.assertEqual((summary['request_count'], summary['output_tokens'], summary['duration_seconds']), (1, 100, 10))
        self.assertEqual(summary['output_tokens'] / summary['duration_seconds'], 10)
        self.assertFalse((self.path / 'observations.csv').exists())
        with gzip.open(self.path / 'observations.csv.gz', 'rt') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['observed_at'], stamp(self.cutoff))
        self.assertEqual(self.store.add([old]), 0)
        self.store.maintain(self.now + retention.MAINTENANCE_SECONDS)
        self.assertEqual(self.store.con.execute('SELECT sum(request_count) FROM request_daily').fetchone()[0], 2)
        self.assertEqual(self.store.con.execute('SELECT sum(sample_count) FROM observation_daily').fetchone()[0], 2)

    def test_restart_does_not_aggregate_the_same_rows_again(self):
        self.store.add([self.request(self.cutoff - 20, 1)])
        self.store.maintain(self.now)
        other = Store(self.path)
        try:
            other.maintain(self.now)
            self.assertEqual(other.con.execute('SELECT sum(request_count) FROM request_daily').fetchone()[0], 1)
        finally:
            other.con.close()

    def test_failed_delete_rolls_back_summary_and_preserves_raw_data(self):
        self.store.add([self.request(self.cutoff - 20, 1)])
        self.store.con.executescript("""CREATE TRIGGER reject_delete BEFORE DELETE ON requests
            BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.maintain(self.now)
        self.assertEqual(self.store.con.execute('SELECT count(*) FROM requests').fetchone()[0], 1)
        self.assertEqual(self.store.con.execute('SELECT count(*) FROM request_daily').fetchone()[0], 0)

    def test_failed_compression_keeps_previous_export_and_legacy_csv(self):
        path = self.path / 'observations.csv.gz'
        path.write_bytes(b'previous export')
        legacy = self.path / 'observations.csv'
        legacy.write_text('legacy')
        with patch('retention.gzip.open', side_effect=OSError('synthetic disk failure')):
            with self.assertRaises(OSError):
                self.store.maintain(self.now)
        self.assertEqual(path.read_bytes(), b'previous export')
        self.assertTrue(legacy.exists())
        self.assertIsNone(self.store.last_maintenance)


if __name__ == '__main__':
    unittest.main()
