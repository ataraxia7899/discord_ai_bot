"""비용 기록과 전체 예산, 사용자별 이용권을 하나의 SQLite 트랜잭션으로 관리한다."""

import calendar
import sqlite3
from datetime import datetime, timedelta, timezone
from time import time

KST = timezone(timedelta(hours=9))
UNIT = 1_000_000  # USD 백만분의 일


def now():
    return datetime.now(KST)


class Blocked(Exception):
    pass


class Ledger:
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

    def reserve(self, key, uid, model, amount, feature="chat", guild=None):
        with self.connect() as db:
            day = now().date().isoformat()
            month = day[:7]

            def setting(k, default):
                row = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
                return row[0] if row else default

            if guild is not None and (
                setting(f"guild:{guild}", "1") == "0"
                or db.execute(
                    "SELECT 1 FROM bans WHERE g=? AND u=?", (guild, uid)
                ).fetchone()
            ):
                raise Blocked("사용 권한이 변경됐어.")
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
                db.execute(
                    "INSERT INTO billing_scope(request,guild) VALUES(?,?)", (key, guild)
                )
                db.execute("INSERT INTO calls VALUES(?,?,?,-1,0)", (key, feature, day))
            except sqlite3.IntegrityError:
                raise Blocked("이미 처리한 요청이야.") from None

    def settle(self, key, amount):
        self.finish(key, amount, True, 0)

    def report_text(self, month, user=None, guild=None):
        scope = "FROM costs LEFT JOIN billing_scope USING(request) LEFT JOIN calls USING(request) WHERE month=? AND (? IS NULL OR guild=?) AND (? IS NULL OR uid=?)"
        args = (month, guild, guild, user, user)
        with self.connect() as db:
            limit = db.execute("SELECT budget FROM config").fetchone()[0]
            total, held = db.execute(
                "SELECT coalesce(sum(amount),0),coalesce(sum(amount*pending),0) "
                + scope,
                args,
            ).fetchone()
            over = db.execute(
                "SELECT coalesce(sum(actual-estimated),0) "
                + scope.replace(
                    "FROM costs", "FROM costs JOIN cost_overrun USING(request)"
                ),
                args,
            ).fetchone()[0]
            group = db.execute(
                "SELECT coalesce(feature,'legacy'),model,count(*),sum(amount),coalesce(sum(success=0),0),coalesce(avg(ms),0) "
                + scope
                + " GROUP BY feature,model ORDER BY sum(amount) DESC",
                args,
            ).fetchall()
        today = now()
        forecast = (
            total * calendar.monthrange(today.year, today.month)[1] / today.day
            if month == today.strftime("%Y-%m")
            else total
        )
        label = "이 서버" if guild is not None else f"전체 예산 ${limit / UNIT:.2f}"
        if user is not None:
            label += " · 선택한 사용자"
        lines = [
            f"**{month} · {label}**",
            f"누적 ${total / UNIT:.4f} (미정산 ${held / UNIT:.4f} 포함) · 월말 예상 ${forecast / UNIT:.2f}",
        ]
        if over:
            lines.append(f"예약액을 넘긴 비용 ${over / UNIT:.6f} (위 누적에 포함)")
        for feature, model, n, amount, fail, ms in group:
            lines.append(
                f"{feature} · {model} · {n}회 · ${amount / UNIT:.4f} · 실패 {fail} · 평균 {ms:.0f}ms"
            )
        return "\n".join(lines)[:1900]

    def finish(self, key, amount, ok, ms):
        # 사용량이 확인되지 않은 호출은 미정산으로 남기고 이용 횟수만 반환한다.
        with self.connect() as db:
            if amount is not None:
                db.execute(
                    """INSERT INTO cost_overrun(request,estimated,actual)
                    SELECT request,amount,? FROM costs WHERE request=? AND pending=1 AND amount<?""",
                    (amount, key, amount),
                )
                if (
                    amount < 0
                    or db.execute(
                        "UPDATE costs SET amount=?,pending=0 WHERE request=? AND pending=1",
                        (amount, key),
                    ).rowcount
                    != 1
                ):
                    raise ValueError("invalid settlement")
            db.execute(
                "UPDATE calls SET success=?,ms=? WHERE request=?", (int(ok), ms, key)
            )

    def pending(self):
        return self.query(
            """SELECT request,month,model,amount FROM costs
           WHERE pending=1 AND created<=? ORDER BY created,request LIMIT 15""",
            int(time()) - 900,
        )

    def reconcile(self, key, amount):
        with self.connect() as db:
            row = db.execute(
                "SELECT amount FROM costs WHERE request=? AND pending=1 AND created<=?",
                (key, int(time()) - 900),
            ).fetchone()
            if not row or amount < 0:
                raise Blocked(
                    "15분 이상 지난 미정산 요청의 번호와 실제 비용을 확인해줘."
                )
            db.execute(
                "UPDATE costs SET amount=?,pending=0 WHERE request=?", (amount, key)
            )
            db.execute(
                "UPDATE calls SET success=0 WHERE request=? AND success=-1", (key,)
            )
            db.execute(
                "INSERT INTO reconciliation VALUES(?,?,?,?)",
                (key, row[0], amount, int(time())),
            )

    def verify_hold(self, key, *, attachments=True):
        with self.connect() as db:
            row = db.execute(
                """SELECT month,day,feature,guild,uid FROM costs JOIN calls USING(request)
             JOIN billing_scope USING(request) WHERE request=? AND pending=1""",
                (key,),
            ).fetchone()
            if not row or row[1] != now().date().isoformat():
                raise Blocked("예약 기한이 지났어. 다시 요청해줘.")
            month, _, feature, guild, uid = row
            limit, paused, total, _ = self.stats(db, month)
            if feature in ("image", "research"):
                cap = db.execute(
                    "SELECT v FROM settings WHERE k=?", ("cap:" + feature,)
                ).fetchone()
                used = db.execute(
                    "SELECT sum(amount) FROM costs JOIN calls USING(request) WHERE month=? AND feature=?",
                    (month, feature),
                ).fetchone()[0]
                if (
                    used > (int(cap[0]) if cap else 2 * UNIT)
                    or total * 100 > 85 * limit
                ):
                    raise Blocked("기능별 한도 또는 예산이 변경됐어.")
            changed = db.execute(
                "SELECT 1 FROM settings WHERE k IN (?, ?) AND v='1'",
                ("off:" + feature, "off:analysis" if attachments else None),
            ).fetchone()
            banned = db.execute(
                "SELECT 1 FROM bans WHERE g=? AND u=?", (guild, uid)
            ).fetchone()
            removed = db.execute(
                "SELECT 1 FROM settings WHERE k=? AND v='0'", (f"guild:{guild}",)
            ).fetchone()
            if paused or changed or banned or removed or total * 100 > 95 * limit:
                raise Blocked("요청 처리 중 권한 또는 예산이 변경됐어.")
