"""SQLite leases; request work always happens outside the write transaction."""
from backend.digests import json_digest
import json
import secrets
import sqlite3
import time
from pathlib import Path
from contextlib import closing


def digest(value: object) -> str:
    return json_digest(value, compact=True)


class TaskHistory:
    """Read successful task records without initializing storage."""
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def history(self, key: tuple[str, str, str, str]):
        if not self.path.exists():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='knowledge_tasks'").fetchone():
                return None
            row = db.execute("SELECT result FROM knowledge_tasks WHERE material=? AND input_hash=? AND stage=? AND contract=? AND state='succeeded'", key).fetchone()
            return json.loads(row[0]) if row else None


class Tasks(TaskHistory):
    def __init__(self, path: str | Path):
        self.path = Path(path)
        with self.connection() as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS knowledge_tasks(
                material TEXT, input_hash TEXT, stage TEXT, contract TEXT,
                state TEXT NOT NULL, token TEXT, expires REAL, result TEXT,
                PRIMARY KEY(material,input_hash,stage,contract))""")
            db.execute("""CREATE TABLE IF NOT EXISTS knowledge_attempts(
                token TEXT PRIMARY KEY, material TEXT, input_hash TEXT, stage TEXT, contract TEXT,
                started REAL, expires REAL, state TEXT, model TEXT, usage TEXT, error TEXT)""")

            db.execute("""CREATE TABLE IF NOT EXISTS knowledge_attempt_diagnostics(
                token TEXT PRIMARY KEY, diagnostics TEXT NOT NULL)""")

    def connection(self):
        return closing(sqlite3.connect(self.path, timeout=30))

    def claim(self, key: tuple[str, str, str, str], lease: float, now: float | None = None):
        with self.connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            # Lock contention can outlast a lease. Check the clock only after acquiring the write lock.
            now = time.time() if now is None else now
            row = db.execute('SELECT state,expires,result FROM knowledge_tasks WHERE material=? AND input_hash=? AND stage=? AND contract=?', key).fetchone()
            if row and row[0] == 'succeeded':
                return 'cached', json.loads(row[2])
            if row and row[0] == 'running' and row[1] > now:
                return 'skipped', None
            db.execute("UPDATE knowledge_attempts SET state='expired' WHERE material=? AND input_hash=? AND stage=? AND contract=? AND state='running'", key)
            token = secrets.token_hex(24)
            db.execute("""INSERT INTO knowledge_tasks VALUES(?,?,?,?,'running',?,?,NULL)
                ON CONFLICT(material,input_hash,stage,contract) DO UPDATE SET
                state='running',token=excluded.token,expires=excluded.expires,result=NULL""", (*key, token, now+lease))
            db.execute("INSERT INTO knowledge_attempts(token,material,input_hash,stage,contract,started,expires,state,model,usage,error) VALUES(?,?,?,?,?,?,?,'running',NULL,NULL,NULL)", (token, *key, now, now+lease))
            return 'claimed', token

    def finish(self, key: tuple[str, str, str, str], token: str, *, result: dict | None = None, model: str | None = None, usage: dict | None = None, error: str | None = None, diagnostics: dict | None = None, now: float | None = None) -> bool:
        state = 'failed' if error else 'succeeded'
        with self.connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            # Lock contention can outlast a lease. Check the clock only after acquiring the write lock.
            now = time.time() if now is None else now
            updated = db.execute("""UPDATE knowledge_tasks SET state=?,result=? WHERE material=? AND input_hash=?
                AND stage=? AND contract=? AND token=? AND state='running' AND expires>?""",
                (state, json.dumps(result) if result is not None else None, *key, token, now)).rowcount
            attempt_updated = db.execute("UPDATE knowledge_attempts SET state=?,model=?,usage=?,error=? WHERE token=? AND material=? AND input_hash=? AND stage=? AND contract=? AND state='running'",
                       (state if updated == 1 else 'discarded', model, json.dumps(usage) if usage else None, error, token, *key)).rowcount
            if attempt_updated == 1 and diagnostics is not None:
                db.execute("INSERT INTO knowledge_attempt_diagnostics VALUES(?,?)", (token, json.dumps(diagnostics)))
            return updated == 1

    def renew(self, key: tuple[str, str, str, str], token: str, lease: float) -> bool:
        with self.connection() as db, db:
            db.execute('BEGIN IMMEDIATE')
            now = time.time()
            changed = db.execute("""UPDATE knowledge_tasks SET expires=? WHERE material=? AND input_hash=?
                AND stage=? AND contract=? AND token=? AND state='running' AND expires>?""",
                (now+lease, *key, token, now)).rowcount
            if changed:
                db.execute("UPDATE knowledge_attempts SET expires=? WHERE token=? AND state='running'", (now+lease, token))
            return changed == 1
