import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from time import time

KST = timezone(timedelta(hours=9))
UNIT = 1_000_000  # USD 백만분의 일


def now():
    return datetime.now(KST)


class Blocked(Exception):
    pass


class Store:
    def __init__(self, path):
        self.path = path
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

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        try:
            db.execute("PRAGMA cache_size=-512")
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def query(self, sql, *args):
        with self.connect() as db:
            return db.execute(sql, args).fetchall()

    def stats(self, db, month):
        limit, paused = db.execute("SELECT budget,paused FROM config").fetchone()
        total, held = db.execute(
            "SELECT coalesce(sum(amount),0),coalesce(sum(amount*pending),0) FROM costs WHERE month=?",
            (month,),
        ).fetchone()
        return limit, paused, total, held

    def report(self, month=None):
        with self.connect() as db:
            return self.stats(db, month or now().strftime("%Y-%m"))

    def reserve(self, key, uid, model, amount):
        with self.connect() as db:
            month = now().strftime("%Y-%m")
            limit, paused, total, _ = self.stats(db, month)
            if paused or amount <= 0 or (total + amount) * 100 > limit * 95:
                raise Blocked("유료 요청이 중지됐거나 남은 예산이 부족해.")
            if (
                model in {"gemini-4-carbon", "gemini-4-neon"}
                and (total + amount) * 100 > limit * 85
            ):
                raise Blocked("예산 85% 보호 기준으로 고비용 모델이 제한됐어.")
            try:
                db.execute(
                    "INSERT INTO costs VALUES(?,?,?,?,?,1,?)",
                    (key, month, uid, model, amount, int(time())),
                )
            except sqlite3.IntegrityError:
                raise Blocked("이미 처리한 요청이야.") from None

    def settle(self, key, amount):
        with self.connect() as db:
            if (
                amount < 0
                or db.execute(
                    "UPDATE costs SET amount=?,pending=0 WHERE request=? AND pending=1",
                    (amount, key),
                ).rowcount
                != 1
            ):
                raise ValueError("invalid settlement")

    def memories(self, guild, uid, shared):
        return self.query(
            "SELECT id,body FROM memory WHERE guild=? AND shared=? AND (shared=1 OR uid=?) ORDER BY id DESC LIMIT 20",
            guild,
            int(shared),
            uid,
        )

    def delete(self, guild, uid, entry, admin):
        return self.query(
            "DELETE FROM memory WHERE guild=? AND id=? AND (uid=? OR (shared=1 AND ?)) RETURNING id",
            guild,
            entry,
            uid,
            admin,
        )
