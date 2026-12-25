import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from flags import KEY, Flag, Repository, RevisionConflict, bucket
from sdk import Client


class FlagTests(unittest.TestCase):
    def test_membership_is_stable_and_only_expands(self):
        subjects = [f'user-{index}' for index in range(1000)]
        def cohort(percent):
            flag = Flag('production', KEY, percent, 1)
            return {subject for subject in subjects if flag.enabled(subject)}
        self.assertTrue(cohort(10) < cohort(40))
        self.assertEqual(len(cohort(100)), len(subjects))
        self.assertEqual(cohort(0), set())
        self.assertEqual(bucket('production', KEY, 'customer-42'), 7999)

    def test_revisions_environments_and_competing_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Repository(Path(directory) / 'test.sqlite3')
            db.initialize()
            def update(percent):
                try:
                    return db.change('production', percent, 1, 'test')
                except RevisionConflict:
                    return None
            with ThreadPoolExecutor(max_workers=2) as executor:
                changes = [change for change in executor.map(update, [25, 75]) if change]
            self.assertEqual(len(changes), 1)
            self.assertEqual(db.current('staging').rollout, 0)
            rollback = db.change('production', None, 2, 'test', rollback_to=1)
            self.assertEqual((rollback.rollout, rollback.revision), (0, 3))
            self.assertEqual(Repository(db.path).history('production')[0]['reason'], 'rollback to r1')

    def test_sdk_fresh_stale_and_safe_default(self):
        now = 0
        online = True
        calls = 0
        def fetch(environment, key):
            nonlocal calls
            calls += 1
            if not online:
                raise OSError('Unavailable')
            return dict(project='bookstore', environment=environment, key=key, rollout=100, revision=2)
        client = Client('http://unused', ttl=2, stale_for=10, clock=lambda: now, fetch=fetch)
        self.assertEqual(client.evaluate('production', 'u').source, 'live')
        online = False
        self.assertEqual(client.evaluate('production', 'u').source, 'fresh-cache')
        now = 4
        failure = client.evaluate('production', 'u')
        self.assertTrue(failure.enabled)
        self.assertEqual(failure.source, 'stale-cache')
        for _ in range(100):
            self.assertEqual(client.evaluate('production', 'u').source, 'stale-cache')
        self.assertEqual(calls, 2)
        self.assertFalse(client.evaluate('staging', 'u').enabled)
        now = 11
        self.assertEqual(client.evaluate('production', 'u').source, 'default')
        self.assertFalse(client.evaluate('production', 'u').enabled)

    def test_test_cohort_is_versioned_and_restored(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Repository(Path(directory) / 'test.sqlite3')
            db.initialize()
            flag = db.change('staging', 0, 1, 'test', testers=['qa-01', 'qa-01'])
            self.assertEqual(flag.testers, ('qa-01',))
            self.assertEqual(flag.revision, 2)
            self.assertTrue(flag.enabled('qa-01'))
            self.assertFalse(flag.enabled('visitor'))
            self.assertFalse(db.current('production').enabled('qa-01'))
            db.change('staging', 25, 2, 'test')
            restored = db.change('staging', None, 3, 'test', rollback_to=2)
            self.assertEqual((restored.rollout, restored.testers), (0, ('qa-01',)))


if __name__ == '__main__':
    unittest.main()
