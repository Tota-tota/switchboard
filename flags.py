"""Persistent flag state and deterministic assignment."""
import hashlib
import json
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

ENVIRONMENTS = ('staging', 'production')
Environment = Literal['staging', 'production']
KEY = 'search-v2'
DEFAULT_PROJECT = 'bookstore'
DEMO_KEY = 'switchboard-local-demo-bookstore'


def bucket(environment: str, key: str, subject: str, project: str = DEFAULT_PROJECT) -> int:
    parts = [environment, key, subject]
    if project != DEFAULT_PROJECT:
        parts.insert(0, project)
    parts = json.dumps(parts, ensure_ascii=False).encode('utf-8')
    return int.from_bytes(hashlib.sha256(parts).digest()[:8], 'big') % 10_000


@dataclass(frozen=True)
class Flag:
    environment: str
    key: str
    rollout: int
    revision: int
    testers: tuple[str, ...] = ()
    project: str = DEFAULT_PROJECT

    def enabled(self, subject: str) -> bool:
        return subject in self.testers or bucket(self.environment, self.key, subject, self.project) < self.rollout * 100


class RevisionConflict(Exception):
    pass


class DuplicateName(Exception):
    pass


class InvalidSDKKey(Exception):
    pass


def key_digest(secret: str) -> str:
    return hashlib.sha256(secret.encode('utf-8')).hexdigest()


class Repository:
    def __init__(self, path: Path):
        self.path = path

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        return db

    def initialize(self, *, demo_key=False):
        with closing(self.connect()) as db, db:
            db.execute('PRAGMA journal_mode = WAL')
            db.execute('BEGIN IMMEDIATE')
            old_columns = {row['name'] for row in db.execute('PRAGMA table_info(revisions)')}
            migrate = bool(old_columns and 'project' not in old_columns)
            if migrate:
                db.execute('ALTER TABLE revisions RENAME TO legacy_revisions')
            db.execute('CREATE TABLE IF NOT EXISTS projects (slug TEXT PRIMARY KEY)')
            db.execute('''CREATE TABLE IF NOT EXISTS flags (
                project TEXT NOT NULL REFERENCES projects(slug), key TEXT NOT NULL,
                PRIMARY KEY(project, key))''')
            db.execute('''CREATE TABLE IF NOT EXISTS revisions (
                project TEXT NOT NULL, environment TEXT NOT NULL, key TEXT NOT NULL, revision INTEGER NOT NULL,
                rollout INTEGER NOT NULL CHECK (rollout BETWEEN 0 AND 100),
                actor TEXT NOT NULL, reason TEXT NOT NULL, testers TEXT NOT NULL DEFAULT '[]',
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                PRIMARY KEY(project, environment, key, revision),
                FOREIGN KEY(project, key) REFERENCES flags(project, key)
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS sdk_keys (
                id TEXT PRIMARY KEY, project TEXT NOT NULL REFERENCES projects(slug),
                label TEXT NOT NULL, digest TEXT NOT NULL UNIQUE,
                created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                revoked TEXT)''')
            db.execute('INSERT OR IGNORE INTO projects VALUES (?)', (DEFAULT_PROJECT,))
            self.seed_flag(db, DEFAULT_PROJECT, KEY)
            if migrate:
                testers = 'testers' if 'testers' in old_columns else "'[]'"
                db.execute('''INSERT OR REPLACE INTO revisions
                    (project, environment, key, revision, rollout, actor, reason, created, testers)
                    SELECT ?, environment, key, revision, rollout, actor, reason, created, ''' + testers +
                           ' FROM legacy_revisions', (DEFAULT_PROJECT,))
            if demo_key:
                db.execute('''INSERT OR IGNORE INTO sdk_keys (id, project, label, digest)
                    VALUES ('demo', ?, 'Local demo', ?)''', (DEFAULT_PROJECT, key_digest(DEMO_KEY)))

    @staticmethod
    def seed_flag(db, project, key):
        db.execute('INSERT OR IGNORE INTO flags VALUES (?, ?)', (project, key))
        db.executemany('''INSERT OR IGNORE INTO revisions
            (project, environment, key, revision, rollout, actor, reason) VALUES (?, ?, ?, 1, 0, 'system', 'initial')''',
                       [(project, env, key) for env in ENVIRONMENTS])

    def projects(self):
        with closing(self.connect()) as db:
            return [row['slug'] for row in db.execute('SELECT slug FROM projects ORDER BY slug')]

    def create_project(self, project):
        with closing(self.connect()) as db, db:
            if db.execute('INSERT OR IGNORE INTO projects VALUES (?)', (project,)).rowcount != 1:
                raise DuplicateName

    @staticmethod
    def require_project(db, project):
        if db.execute('SELECT 1 FROM projects WHERE slug = ?', (project,)).fetchone() is None:
            raise LookupError('Project not found')

    def flags(self, project):
        with closing(self.connect()) as db:
            self.require_project(db, project)
            return [row['key'] for row in db.execute('SELECT key FROM flags WHERE project = ? ORDER BY key', (project,))]

    def create_flag(self, project, key):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.require_project(db, project)
            if db.execute('SELECT 1 FROM flags WHERE project = ? AND key = ?', (project, key)).fetchone():
                raise DuplicateName
            self.seed_flag(db, project, key)

    def create_sdk_key(self, project, label):
        token = 'sb_' + secrets.token_urlsafe(32)
        key_id = uuid4().hex
        with closing(self.connect()) as db, db:
            self.require_project(db, project)
            db.execute('INSERT INTO sdk_keys (id, project, label, digest) VALUES (?, ?, ?, ?)',
                       (key_id, project, label, key_digest(token)))
        return {'id': key_id, 'label': label, 'project': project, 'token': token}

    def sdk_keys(self, project):
        with closing(self.connect()) as db:
            self.require_project(db, project)
            return [dict(row) for row in db.execute('''SELECT id, label, created, revoked FROM sdk_keys
                WHERE project = ? ORDER BY created DESC, id''', (project,))]

    def revoke_sdk_key(self, project, key_id):
        with closing(self.connect()) as db, db:
            if db.execute('''UPDATE sdk_keys SET revoked = coalesce(revoked, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                WHERE project = ? AND id = ?''', (project, key_id)).rowcount != 1:
                raise LookupError('SDK key not found')

    def sdk_snapshot(self, project, environment, key, token, *, demo_key=False):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN')
            grant = db.execute('''SELECT id FROM sdk_keys
                WHERE project = ? AND digest = ? AND revoked IS NULL''', (project, key_digest(token))).fetchone()
            if grant is None or (grant['id'] == 'demo' and not demo_key):
                raise InvalidSDKKey
            return self.read_flag(db, project, environment, key)

    def history(self, environment: str, limit: int = 20, *, project=DEFAULT_PROJECT, key=KEY):
        with closing(self.connect()) as db:
            rows = db.execute('''SELECT * FROM revisions WHERE project = ? AND environment = ? AND key = ?
                ORDER BY revision DESC LIMIT ?''', (project, environment, key, limit)).fetchall()
            if not rows:
                raise LookupError('Flag not found')
            return [dict(row) | {'testers': json.loads(row['testers'])} for row in rows]

    @staticmethod
    def read_flag(db, project, environment, key):
        row = db.execute('''SELECT rollout, revision, testers FROM revisions
            WHERE project = ? AND environment = ? AND key = ? ORDER BY revision DESC LIMIT 1''',
                         (project, environment, key)).fetchone()
        if row is None:
            raise LookupError('Flag not found')
        return Flag(environment, key, row['rollout'], row['revision'], tuple(json.loads(row['testers'])), project)

    def current(self, environment: str, *, project=DEFAULT_PROJECT, key=KEY) -> Flag:
        with closing(self.connect()) as db:
            return self.read_flag(db, project, environment, key)

    def change(self, environment, rollout, expected_revision, actor, *, testers=(), rollback_to=None,
               project=DEFAULT_PROJECT, key=KEY):
        testers = tuple(sorted(set(testers)))
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            latest = db.execute('''SELECT revision, rollout, testers FROM revisions
                WHERE project = ? AND environment = ? AND key = ? ORDER BY revision DESC LIMIT 1''',
                                (project, environment, key)).fetchone()
            if latest is None:
                raise LookupError('Flag not found')
            if latest['revision'] != expected_revision:
                raise RevisionConflict
            reason = 'publish'
            if rollback_to is not None:
                previous = db.execute('''SELECT rollout, testers FROM revisions
                    WHERE project = ? AND environment = ? AND key = ? AND revision = ? AND revision < ?''',
                                      (project, environment, key, rollback_to, expected_revision)).fetchone()
                if previous is None:
                    raise LookupError('Choose an earlier revision in this environment')
                rollout = previous['rollout']
                testers = tuple(json.loads(previous['testers']))
                reason = f'rollback to r{rollback_to}'
            if rollout == latest['rollout'] and testers == tuple(json.loads(latest['testers'])) and rollback_to is None:
                return Flag(environment, key, rollout, expected_revision, testers, project)
            revision = expected_revision + 1
            db.execute('''INSERT INTO revisions (project, environment, key, revision, rollout, actor, reason, testers)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                       (project, environment, key, revision, rollout, actor, reason, json.dumps(testers)))
        return Flag(environment, key, rollout, revision, testers, project)
