import sqlite3
from contextlib import contextmanager
from pathlib import Path
from time import time

from .ledger import KST as KST
from .ledger import UNIT as UNIT
from .ledger import Blocked as Blocked
from .ledger import Ledger
from .ledger import now as now
from .privacy import confidential, device_slot


class Store(Ledger):
    def __init__(self, path):
        self.path = Path(path)
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, budget INTEGER, paused INTEGER);
            INSERT OR IGNORE INTO config VALUES(1,10000000,0);
            CREATE TABLE IF NOT EXISTS costs(
              request TEXT PRIMARY KEY, month TEXT, uid INTEGER, model TEXT,
              amount INTEGER, pending INTEGER, created INTEGER);
            CREATE INDEX IF NOT EXISTS billing ON costs(month);
            CREATE TABLE IF NOT EXISTS memory(
              id INTEGER PRIMARY KEY, guild INTEGER, uid INTEGER, shared INTEGER, body TEXT);
            CREATE TABLE IF NOT EXISTS reminders(
              id INTEGER PRIMARY KEY,guild INTEGER,channel INTEGER,uid INTEGER, stamp INTEGER,body TEXT);
            CREATE INDEX IF NOT EXISTS alarm ON reminders(stamp);
            """)

            db.executescript(Path(__file__).with_name("schema.sql").read_text())
            if db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[
                0
            ]:
                db.executescript(Path(__file__).with_name("fts.sql").read_text())

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        try:
            db.execute("PRAGMA cache_size=-512")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def query(self, sql, *args):
        with self.connect() as db:
            return db.execute(sql, args).fetchall()

    def memories(self, guild, uid, shared):
        rows = self.query(
            "SELECT id,body FROM live_memory WHERE guild=? AND shared=? AND (shared=1 OR uid=?) ORDER BY id DESC LIMIT 20",
            guild,
            int(shared),
            uid,
        )

        return [
            (idx, "[민감정보 숨김]" if confidential(text) else text)
            for idx, text in rows
        ]

    def delete(self, guild, uid, entry, admin):
        return self.query(
            "DELETE FROM memory WHERE guild=? AND id=? AND (uid=? OR (shared=1 AND ?)) RETURNING id",
            guild,
            entry,
            uid,
            admin,
        )

    def setting(self, k, default=""):
        rows = self.query("SELECT v FROM settings WHERE k=?", k)
        return rows[0][0] if rows else default

    def put(self, k, v):
        self.query("INSERT OR REPLACE INTO settings VALUES(?,?)", k, str(v))

    def remember(self, g, u, body, shared=False, kind="manual", days=0):
        if confidential(body):
            raise Blocked("민감한 정보는 저장할 수 없어.")
        with self.connect() as db:
            if kind.startswith("device:") and not shared:
                rows = db.execute(
                    """SELECT id,body FROM live_memory JOIN expiry USING(id)
                WHERE guild=? AND uid=? AND shared=0 AND kind IN (?, 'auto') ORDER BY id DESC""",
                    (g, u, kind),
                ).fetchall()
                matching = [
                    (idx, old_body)
                    for idx, old_body in rows
                    if device_slot(old_body) == kind
                ]
                if matching:
                    idx, previous = matching[0]
                    if previous != body:
                        db.execute("UPDATE memory SET body=? WHERE id=?", (body, idx))
                    db.execute(
                        "UPDATE expiry SET kind=?,until_ts=0 WHERE id=?", (kind, idx)
                    )
                    db.executemany(
                        "DELETE FROM memory WHERE id=?",
                        [(old_id,) for old_id, _ in matching[1:]],
                    )
                    return idx
            old = db.execute(
                "SELECT id FROM memory WHERE guild=? AND uid=? AND body=? AND shared=?",
                (g, u, body, shared),
            ).fetchone()
            if old:
                if days:
                    db.execute(
                        "UPDATE expiry SET until_ts=? WHERE id=? AND kind=?",
                        (int(time()) + days * 86400, old[0], kind),
                    )
                elif kind == "manual":
                    db.execute(
                        "UPDATE expiry SET until_ts=0,kind='manual' WHERE id=?",
                        (old[0],),
                    )
                return old[0]
            idx = db.execute(
                "INSERT INTO memory(guild,uid,shared,body) VALUES(?,?,?,?)",
                (g, u, shared, body),
            ).lastrowid
            db.execute(
                "INSERT INTO expiry VALUES(?,?,?)",
                (idx, int(time()) + days * 86400 if days else 0, kind),
            )
            if shared:
                db.execute(
                    "INSERT INTO audit VALUES(?,?,?,'등록',?)", (g, idx, u, int(time()))
                )
            return idx

    def purge(self):
        stamp = int(time())
        with self.connect() as db:
            db.execute("DELETE FROM digest WHERE expires<=?", (stamp,))
            db.execute(
                "DELETE FROM reminders WHERE id IN (SELECT id FROM alarm_retry WHERE attempts>=6 AND next_try<?)",
                (stamp - 7 * 86400,),
            )
            db.execute("DELETE FROM turns WHERE stamp<?", (stamp - 30 * 86400,))
            db.execute(
                "UPDATE costs SET uid=0 WHERE created<? AND uid!=0",
                (stamp - 90 * 86400,),
            )
            db.execute(
                "DELETE FROM memory WHERE id IN (SELECT id FROM expiry WHERE until_ts BETWEEN 1 AND ?)",
                (stamp,),
            )
            for g, u in db.execute(
                "SELECT g,u FROM departed WHERE stamp<?", (stamp - 90 * 86400,)
            ).fetchall():
                db.execute("DELETE FROM memory WHERE guild=? AND uid=?", (g, u))
                db.execute("DELETE FROM turns WHERE g=? AND u=?", (g, u))
                db.execute("DELETE FROM digest WHERE g=? AND u=?", (g, u))
                db.execute("DELETE FROM reminders WHERE guild=? AND uid=?", (g, u))
                db.execute("DELETE FROM audit WHERE g=? AND actor=?", (g, u))
                db.execute("DELETE FROM settings WHERE k=?", (f"style:{g}:{u}",))
                db.execute("DELETE FROM departed WHERE g=? AND u=?", (g, u))
                db.execute("INSERT INTO erasures(stamp) VALUES(?)", (stamp,))

    def schedule(self, g, c, u, stamp, title, period):
        with self.connect() as db:
            idx = db.execute(
                "INSERT INTO reminders(guild,channel,uid,stamp,body) VALUES(?,?,?,?,?)",
                (g, c, u, stamp, title),
            ).lastrowid
            if period:
                db.execute("INSERT INTO repeats VALUES(?,?)", (idx, period))
            return idx

    def due(self):
        stamp = int(time())
        return self.query(
            """SELECT r.* FROM reminders r LEFT JOIN alarm_retry a USING(id)
            WHERE stamp<=? AND coalesce(next_try,0)<=? AND coalesce(attempts,0)<6
            ORDER BY coalesce(attempts,0),stamp,id LIMIT 10""",
            stamp,
            stamp,
        )

    def defer_alarm(self, idx, stamp):
        with self.connect() as db:
            row = db.execute(
                """SELECT coalesce(attempts,0) FROM reminders LEFT JOIN alarm_retry USING(id)
                WHERE id=? AND stamp=?""",
                (idx, stamp),
            ).fetchone()
            if not row:
                return
            tries = row[0] + 1
            db.execute(
                "INSERT OR REPLACE INTO alarm_retry VALUES(?,?,?)",
                (idx, tries, int(time()) + 60 * 2 ** (tries - 1)),
            )
            return tries

    def delivered(self, idx, expected=None):
        with self.connect() as db:
            if (
                expected is not None
                and not db.execute(
                    "SELECT 1 FROM reminders WHERE id=? AND stamp=?", (idx, expected)
                ).fetchone()
            ):
                return
            row = db.execute(
                "SELECT period,stamp FROM repeats JOIN reminders USING(id) WHERE id=?",
                (idx,),
            ).fetchone()
            if row:
                period, stamp = row
                db.execute(
                    "UPDATE reminders SET stamp=? WHERE id=?",
                    (stamp + period * max(1, (int(time()) - stamp) // period + 1), idx),
                )
            else:
                db.execute("DELETE FROM reminders WHERE id=?", (idx,))
