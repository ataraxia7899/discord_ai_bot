import calendar
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import time

KST = timezone(timedelta(hours=9))
UNIT = 1_000_000  # USD 백만분의 일


def now():
    return datetime.now(KST)


class Blocked(Exception):
    pass


class Store:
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

    def reserve(self, key, uid, model, amount, feature="chat"):
        with self.connect() as db:
            day = now().date().isoformat()
            month = day[:7]

            def setting(k, default):
                row = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
                return row[0] if row else default

            if setting("off:" + feature, "0") == "1":
                raise Blocked("관리자가 이 기능을 꺼 뒀어.")
            if feature in ("image", "research"):
                used, count = db.execute(
                    """SELECT coalesce(sum(amount),0),coalesce(sum(day=? AND uid=? AND success!=0),0)
                FROM costs JOIN calls USING(request) WHERE feature=? AND month=?""",
                    (day, uid, feature, month),
                ).fetchone()
                if count >= int(
                    setting("daily:" + feature, 2 if feature == "image" else 1)
                ):
                    raise Blocked(
                        "오늘 이용 횟수를 다 썼어. 한국 시간 자정에 다시 가능해."
                    )
                if used + amount > int(setting("cap:" + feature, 2 * UNIT)):
                    raise Blocked("이번 달 기능별 예산이 부족해.")
            limit, paused, total, _ = self.stats(db, month)
            if paused or amount <= 0 or (total + amount) * 100 > limit * 95:
                raise Blocked("유료 요청이 중지됐거나 남은 예산이 부족해.")
            if (
                feature in ("image", "research")
                or model in {"gemini-4-carbon", "gemini-4-neon"}
            ) and (total + amount) * 100 > limit * 85:
                raise Blocked("예산 85% 보호 기준으로 고비용 모델이 제한됐어.")
            try:
                db.execute(
                    "INSERT INTO costs VALUES(?,?,?,?,?,1,?)",
                    (key, month, uid, model, amount, int(time())),
                )
                db.execute("INSERT INTO calls VALUES(?,?,?,-1,0)", (key, feature, day))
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

    def setting(self, k, default=""):
        rows = self.query("SELECT v FROM settings WHERE k=?", k)
        return rows[0][0] if rows else default

    def put(self, k, v):
        self.query("INSERT OR REPLACE INTO settings VALUES(?,?)", k, str(v))

    def report_text(self, month, user=None):
        with self.connect() as db:
            limit, paused, total, held = self.stats(db, month)
            group = db.execute(
                """SELECT feature,model,count(*),sum(amount),sum(success=0),avg(ms)
            FROM costs JOIN calls USING(request) WHERE month=? AND (? IS NULL OR uid=?)
            GROUP BY feature,model ORDER BY sum(amount) DESC""",
                (month, user, user),
            ).fetchall()
        today = now()
        forecast = (
            total * calendar.monthrange(today.year, today.month)[1] / today.day
            if month == today.strftime("%Y-%m")
            else total
        )
        lines = [
            f"**{month} · 전체 예산 ${limit / UNIT:.2f}**",
            f"누적 ${total / UNIT:.4f} (미정산 ${held / UNIT:.4f} 포함) · 월말 예상 ${forecast / UNIT:.2f}",
        ]
        for feature, model, n, amount, fail, ms in group:
            lines.append(
                f"{feature} · {model} · {n}회 · ${amount / UNIT:.4f} · 실패 {fail} · 평균 {ms:.0f}ms"
            )
        return "\n".join(lines)[:1900]

    def remember(self, g, u, body, shared=False, kind="manual", days=0):
        with self.connect() as db:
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

    def delivered(self, idx):
        with self.connect() as db:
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
