"""Persistent flag state and deterministic assignment."""
import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

ENVIRONMENTS = ('staging', 'production')
Environment = Literal['staging', 'production']
KEY = 'search-v2'


def bucket(environment: str, key: str, subject: str) -> int:
    parts = json.dumps([environment, key, subject], ensure_ascii=False).encode('utf-8')
    return int.from_bytes(hashlib.sha256(parts).digest()[:8], 'big') % 10_000


@dataclass(frozen=True)
class Flag:
    environment: str
    key: str
    rollout: int
    revision: int
    testers: tuple[str, ...] = ()

    def enabled(self, subject: str) -> bool:
        return subject in self.testers or bucket(self.environment, self.key, subject) < self.rollout * 100


class RevisionConflict(Exception):
    pass


class Repository:
    def __init__(self, path: Path):
        self.path = path

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def initialize(self):
        with closing(self.connect()) as db, db:
            db.execute('PRAGMA journal_mode = WAL')
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS revisions (
                environment TEXT NOT NULL, key TEXT NOT NULL, revision INTEGER NOT NULL,
                rollout INTEGER NOT NULL CHECK (rollout BETWEEN 0 AND 100),
                actor TEXT NOT NULL, reason TEXT NOT NULL,
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY(environment, key, revision)
            )''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(revisions)')}
            if 'testers' not in columns:
                db.execute("ALTER TABLE revisions ADD COLUMN testers TEXT NOT NULL DEFAULT '[]'")
            db.executemany('''INSERT OR IGNORE INTO revisions
                (environment, key, revision, rollout, actor, reason) VALUES (?, ?, 1, 0, 'system', 'initial')''',
                           [(env, KEY) for env in ENVIRONMENTS])

    def history(self, environment: str, limit: int = 20):
        with closing(self.connect()) as db:
            rows = db.execute('''SELECT * FROM revisions WHERE environment = ? AND key = ?
                ORDER BY revision DESC LIMIT ?''', (environment, KEY, limit))
            return [dict(row) | {'testers': json.loads(row['testers'])} for row in rows]

    def current(self, environment: str) -> Flag:
        row = self.history(environment, 1)[0]
        return Flag(row['environment'], row['key'], row['rollout'], row['revision'], tuple(row['testers']))

    def change(self, environment, rollout, expected_revision, actor, *, testers=(), rollback_to=None):
        testers = tuple(sorted(set(testers)))
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            latest = db.execute('''SELECT revision, rollout, testers FROM revisions
                WHERE environment = ? AND key = ? ORDER BY revision DESC LIMIT 1''',
                                (environment, KEY)).fetchone()
            if latest['revision'] != expected_revision:
                raise RevisionConflict
            reason = 'publish'
            if rollback_to is not None:
                previous = db.execute('''SELECT rollout, testers FROM revisions
                    WHERE environment = ? AND key = ? AND revision = ? AND revision < ?''',
                                      (environment, KEY, rollback_to, expected_revision)).fetchone()
                if previous is None:
                    raise LookupError('Choose an earlier revision in this environment')
                rollout = previous['rollout']
                testers = tuple(json.loads(previous['testers']))
                reason = f'rollback to r{rollback_to}'
            if rollout == latest['rollout'] and testers == tuple(json.loads(latest['testers'])) and rollback_to is None:
                return Flag(environment, KEY, rollout, expected_revision, testers)
            revision = expected_revision + 1
            db.execute('''INSERT INTO revisions (environment, key, revision, rollout, actor, reason, testers)
                VALUES (?, ?, ?, ?, ?, ?, ?)''',
                       (environment, KEY, revision, rollout, actor, reason, json.dumps(testers)))
        return Flag(environment, KEY, rollout, revision, testers)
