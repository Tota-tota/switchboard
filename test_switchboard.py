import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError

from flags import KEY, Flag, InvalidSDKKey, Repository, RevisionConflict, bucket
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

    def test_project_key_isolation_and_no_plaintext_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Repository(Path(directory) / 'test.sqlite3')
            db.initialize()
            db.create_project('catalog')
            db.create_flag('catalog', KEY)
            db.create_flag('catalog', 'checkout')
            db.change('production', 100, 1, 'test', project='catalog')
            key = db.create_sdk_key('catalog', 'backend')
            self.assertTrue(db.sdk_snapshot('catalog', 'production', KEY, key['token']).enabled('user'))
            self.assertEqual(db.sdk_snapshot('catalog', 'production', 'checkout', key['token']).rollout, 0)
            self.assertEqual(db.current('production').rollout, 0)
            with self.assertRaises(InvalidSDKKey):
                db.sdk_snapshot('bookstore', 'production', KEY, key['token'])
            with self.assertRaises(LookupError):
                db.revoke_sdk_key('bookstore', key['id'])
            self.assertNotIn(key['token'].encode(), db.path.read_bytes())
            db.revoke_sdk_key('catalog', key['id'])
            with self.assertRaises(InvalidSDKKey):
                db.sdk_snapshot('catalog', 'production', KEY, key['token'])

    def test_legacy_migration_preserves_revisions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.sqlite3'
            conn = sqlite3.connect(path)
            with conn:
                conn.execute('''CREATE TABLE revisions (environment TEXT, key TEXT, revision INTEGER,
                    rollout INTEGER, actor TEXT, reason TEXT, created TEXT, testers TEXT)''')
                conn.execute('INSERT INTO revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                             ('production', KEY, 9, 40, 'operator', 'publish', '2026-12-25T00:00:00Z', '["qa-01"]'))
            conn.close()
            db = Repository(path)
            db.initialize()
            self.assertEqual(db.current('production').revision, 9)
            self.assertEqual(db.current('production').testers, ('qa-01',))
            db.change('production', 70, 9, 'test')
            db.initialize()
            self.assertEqual(db.current('production').revision, 10)

    def test_sdk_revocation_discards_other_cached_flags(self):
        now = 0
        permitted = True
        def fetch(environment, key):
            if not permitted:
                raise HTTPError('http://example.invalid', 401, 'Denied', {}, None)
            return dict(project='bookstore', environment=environment, key=key, rollout=100, revision=1)
        client = Client('http://unused', clock=lambda: now, fetch=fetch)
        self.assertTrue(client.evaluate('production', 'user').enabled)
        now = 1
        self.assertTrue(client.evaluate('production', 'user', key='checkout').enabled)
        now = 2.1
        permitted = False
        self.assertFalse(client.evaluate('production', 'user').enabled)
        self.assertFalse(client.evaluate('production', 'user', key='checkout').enabled)


if __name__ == '__main__':
    unittest.main()
