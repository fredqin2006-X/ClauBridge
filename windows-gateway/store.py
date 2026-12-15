"""Per-user Windows secret storage and local accounting. Never persist payloads."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
import pywintypes
import win32crypt


APP = 'ClauBridge'
# Keep the existing credential store and workspace key paths across the rename.
DATA = Path(os.environ['LOCALAPPDATA']) / 'SafeCodeFaithfulTest'


def seal(value):
    return win32crypt.CryptProtectData(value.encode(), APP, None, None, None, 1)


def open_secret(blob):
    return win32crypt.CryptUnprotectData(blob, None, None, None, 1)[1].decode()


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def midnight():
    return int(time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1)))


class Store:
    def __init__(self, folder=DATA):
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / 'desktop.sqlite3'
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS config (name TEXT PRIMARY KEY, data BLOB);
                CREATE TABLE IF NOT EXISTS keys (
                    id INTEGER PRIMARY KEY, name TEXT, hash BLOB UNIQUE, secret BLOB,
                    hint TEXT, enabled INTEGER, daily INTEGER, created INTEGER);
                CREATE TABLE IF NOT EXISTS log (
                    id INTEGER PRIMARY KEY, kid INTEGER, at INTEGER, code INTEGER, ms INTEGER,
                    input INTEGER, output INTEGER, cache INTEGER);
                CREATE INDEX IF NOT EXISTS recent ON log(at);
                CREATE INDEX IF NOT EXISTS by_key ON log(kid, at);
                CREATE TABLE IF NOT EXISTS continuity (scope BLOB PRIMARY KEY, proof BLOB NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            # Old logs only recorded combined cache tokens. Keep their split unknown.
            columns = {r['name'] for r in db.execute('PRAGMA table_info(log)')}
            if 'cache_write' not in columns:
                db.execute('ALTER TABLE log ADD COLUMN cache_write INTEGER')
            if 'thinking' not in columns:
                db.execute('ALTER TABLE log ADD COLUMN thinking INTEGER')
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                # An empty key list after first use is intentional, even with a legacy client.key.
                if not db.execute("SELECT 1 FROM keys").fetchone():
                    legacy = folder / 'client.key'
                    key = legacy.read_text(encoding='ascii').strip() if legacy.exists() else secrets.token_urlsafe(32)
                    if len(key) != 43 or not key.isascii():
                        raise ValueError('client.key 格式异常')
                    self._insert(db, 'CC Switch' if legacy.exists() else '默认密钥', key, 0)
                db.execute("PRAGMA user_version=1")
            db.execute("UPDATE log SET kid=NULL WHERE kid IN (SELECT id FROM keys WHERE secret IS NULL)")
            db.execute("DELETE FROM keys WHERE secret IS NULL")

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def save(self, profile):
        if profile.get('kind') != 'vps' or not profile.get('key'):
            raise ValueError('Expected a VPS workspace profile')
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO config VALUES('ssh',?)", (seal(json.dumps(profile)),))

    def effort_cap(self):
        with self.db() as db:
            row = db.execute("SELECT data FROM config WHERE name='effort-cap'").fetchone()
        return row[0] if row and row[0] in ('low', 'medium', 'high') else None

    def set_effort_cap(self, value):
        if value not in (None, 'low', 'medium', 'high'):
            raise ValueError('Unsupported effort limit')
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO config VALUES('effort-cap',?)", (value,))

    def read_continuity(self, scope):
        try:
            with self.db() as db:
                row = db.execute('SELECT proof FROM continuity WHERE scope=?', (scope,)).fetchone()
            return open_secret(row[0]) if row else None
        except (sqlite3.Error, pywintypes.error, UnicodeError):
            return None

    def save_continuity(self, scope, proof):
        # This cache is optional. Its failure must not interrupt an accepted turn.
        try:
            with self.db() as db:
                db.execute('INSERT OR REPLACE INTO continuity VALUES(?,?)', (scope, seal(proof)))
                db.execute('DELETE FROM continuity WHERE rowid IN '
                           '(SELECT rowid FROM continuity ORDER BY rowid DESC LIMIT -1 OFFSET 256)')
        except (sqlite3.Error, pywintypes.error):
            pass

    def profile(self, name='ssh'):
        with self.db() as db:
            row = db.execute("SELECT data FROM config WHERE name=?", (name,)).fetchone()
            if row:
                profile = json.loads(open_secret(row[0]))
                if name != 'ssh' or (profile.get('kind') == 'vps' and profile.get('key')):
                    return profile

    def save_vps_login(self, profile):
        with self.db() as db:
            if profile is None:
                db.execute("DELETE FROM config WHERE name='vps-login'")
            else:
                db.execute("INSERT OR REPLACE INTO config VALUES('vps-login',?)", (seal(json.dumps(profile)),))

    @staticmethod
    def _insert(db, name, key, daily):
        db.execute("INSERT INTO keys(name,hash,secret,hint,enabled,daily,created) VALUES(?,?,?,?,1,?,?)",
                   (name, digest(key), seal(key), key[:4] + ' ... ' + key[-4:], daily, int(time.time())))

    def issue(self, name, daily=0):
        if not name.strip() or daily < 0:
            raise ValueError('密钥名称或限额无效')
        key = secrets.token_urlsafe(32)
        with self.db() as db:
            self._insert(db, name.strip(), key, daily)
        return key

    def change(self, kid, name, daily, enabled):
        if not name.strip() or daily < 0:
            raise ValueError('密钥名称或限额无效')
        with self.db() as db:
            db.execute("UPDATE keys SET name=?,daily=?,enabled=? WHERE id=? AND secret IS NOT NULL",
                       (name.strip(), daily, int(enabled), kid))

    def revoke(self, kid):
        with self.db() as db:
            # SQLite can reuse the last rowid. Never charge a replacement key for old requests.
            db.execute("UPDATE log SET kid=NULL WHERE kid=?", (kid,))
            db.execute("DELETE FROM keys WHERE id=?", (kid,))

    def secret(self, kid):
        with self.db() as db:
            row = db.execute("SELECT secret FROM keys WHERE id=?", (kid,)).fetchone()
            return open_secret(row[0]) if row and row[0] else None

    def keys(self):
        with self.db() as db:
            return db.execute("""SELECT k.id,k.name,k.hint,k.enabled,k.daily,k.created,
                                 max(l.at) last,
                                 count(CASE WHEN l.at>=? THEN 1 END) used
                                 FROM keys k LEFT JOIN log l ON k.id=l.kid GROUP BY k.id
                                 ORDER BY k.id DESC""", (midnight(),)).fetchall()

    def admit(self, token, charge=True):
        if not token or len(token) != 43:
            return 401, None
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,daily FROM keys WHERE enabled=1 AND hash=?", (digest(token),)).fetchone()
            if not row:
                return 401, None
            if not charge:
                return 200, None
            kid, cap = row
            if cap and db.execute("SELECT count(*) FROM log WHERE kid=? AND at>=?",
                                  (kid, midnight())).fetchone()[0] >= cap:
                return 429, None
            now = int(time.time())
            ticket = db.execute("INSERT INTO log(kid,at,code,ms,input,output,cache) VALUES(?,?,0,0,0,0,0)",
                                (kid, now)).lastrowid
            if ticket % 256 == 0:
                db.execute('DELETE FROM log WHERE at<?', (now - 30*86400,))
            return 200, ticket

    def finish(self, ticket, code, elapsed, usage):
        if ticket:
            written = usage.get('cache_creation_input_tokens', 0)
            output = usage.get('output_tokens', 0)
            thinking = usage.get('thinking_tokens')
            with self.db() as db:
                db.execute("UPDATE log SET code=?,ms=?,input=?,output=?,cache=?,cache_write=?,thinking=? WHERE id=?",
                           (code, elapsed, usage.get('input_tokens', 0), output,
                            usage.get('cache_read_input_tokens', 0) + written, written,
                            thinking if thinking is not None and thinking <= output else None, ticket))

    def metrics(self, since, width):
        with self.db() as db:
            totals = db.execute("""SELECT count(*) n, coalesce(sum(code BETWEEN 200 AND 299),0) ok,
                                   coalesce(sum(input),0) i, coalesce(sum(output),0) o, coalesce(sum(cache),0) c,
                                   coalesce(sum(cache-cache_write),0) cache_read, coalesce(sum(cache_write),0) cache_write,
                                   sum(thinking) thinking,
                                   coalesce(avg(CASE WHEN code=200 THEN ms END),0) ms
                                   FROM log WHERE at>=?""", (since,)).fetchone()
            bars = db.execute("""SELECT cast((at-?)/? AS INTEGER),count(*),sum(code>=400)
                                 FROM log WHERE at>=? GROUP BY 1""", (since, width, since)).fetchall()
            recent = db.execute("""SELECT coalesce(k.name,'已删除密钥') name,l.* FROM log l LEFT JOIN keys k ON k.id=l.kid
                                   ORDER BY l.id DESC LIMIT 50""").fetchall()
        return totals, bars, recent
