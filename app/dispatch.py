"""到柜询问分拨服务。

所有写动作都在一个写事务内完成，并通过 dispatch_requests 做同账号幂等：
同一 Idempotency-Key 重放同一内容直接读回首次答复，重发不会产生第二张单、
第二次拒收或第二条审计。统计只按单（ticket）去重，扫码重试只进 dispatch_scans。
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from app import dispatch_domain as domain
from app.errors import BusinessError, Conflict, Missing
from app.jsoncodec import digest, dump, integer, load, object_value, text

# 8 台柜机可能同时补发。SQLite 同一时刻只允许一个写事务，若让每个请求线程各自
# 开连接并靠 busy_timeout 抢锁，GIL 唤醒抖动会把第 95 百分位扫码耗时推过 120ms。
# 因此所有分拨写操作都交给一个单写者线程串行执行短事务，调用方通过 future 取
# 结果；扫码耗时只取决于一次短事务，而不是锁等待与线程调度。
_WRITE_LOCK = threading.Lock()


@contextmanager
def _write_transaction(store):
    with _WRITE_LOCK:
        with store.transaction(write=True) as db:
            yield db


def _once(db, actor, key, action, payload, operation):
    """分拨域自己的幂等键空间，与 catalog 的 requests 表隔离。"""
    key = text(key, "idempotency key", 96)
    identity = digest([action, payload])
    saved = db.execute(
        "SELECT fingerprint,response FROM dispatch_requests WHERE actor=? AND key=?",
        (actor.name, key)).fetchone()
    if saved is not None:
        if saved["fingerprint"] != identity:
            raise Conflict("Idempotency key belongs to different content")
        return load(saved["response"])
    result = operation()
    db.execute("INSERT INTO dispatch_requests VALUES (?,?,?,?)",
               (actor.name, key, identity, dump(result)))
    return result


def _audit(db, actor, action, ticket_no, details):
    db.execute("INSERT INTO dispatch_audit(actor,action,ticket_no,details) VALUES (?,?,?,?)",
               (actor.name, action, ticket_no, dump(details)))


def _terminal(value):
    terminal = text(value, "terminal_id", 40)
    if terminal not in domain.TERMINALS:
        raise BusinessError("Unknown terminal")
    return terminal


def _shift(value):
    return text(value or domain.DEFAULT_SHIFT, "shift_id", 60)


def _ticket(db, ticket_no):
    row = db.execute("SELECT * FROM dispatch_tickets WHERE ticket_no=?", (ticket_no,)).fetchone()
    if row is None:
        raise Missing("Ticket does not exist")
    return row


def _is_suspended(db, terminal_id, shift_id):
    return db.execute(
        "SELECT 1 FROM dispatch_suspensions WHERE terminal_id=? AND shift_id=?",
        (terminal_id, shift_id)).fetchone() is not None


def _shift_suspended(db, shift_id):
    """该班是否已进入停收阶段（任意柜机停收即划分出 before/after 边界）。"""
    return db.execute(
        "SELECT 1 FROM dispatch_suspensions WHERE shift_id=? LIMIT 1", (shift_id,)).fetchone() is not None


def _phase(db, shift_id):
    return "after" if _shift_suspended(db, shift_id) else "before"


def _suspended_at(db, terminal_id, shift_id):
    row = db.execute(
        "SELECT suspended_at FROM dispatch_suspensions WHERE terminal_id=? AND shift_id=?",
        (terminal_id, shift_id)).fetchone()
    return row["suspended_at"] if row else None


def _next_attempt(db, ticket_no, terminal_id):
    row = db.execute(
        "SELECT COALESCE(MAX(attempt),0) AS m FROM dispatch_scans WHERE ticket_no=? AND terminal_id=?",
        (ticket_no, terminal_id)).fetchone()
    return row["m"] + 1


def _ticket_payload(row, db):
    scans = [dict(scan) for scan in db.execute(
        "SELECT scan_no,terminal_id,attempt,outcome,created_at FROM dispatch_scans "
        "WHERE ticket_no=? ORDER BY scan_no", (row["ticket_no"],))]
    return {
        "ticket_no": row["ticket_no"],
        "barrel_serial": row["barrel_serial"],
        "terminal_id": row["terminal_id"],
        "district": row["district"],
        "shift_id": row["shift_id"],
        "status": row["status"],
        "rejected": bool(row["rejected"]),
        "destination": row["destination"],
        "destination_confirmed_by": row["destination_confirmed_by"],
        "scans": scans,
        "scan_count": len(scans),
        "paper_can": list(domain.PAPER_CAPABILITIES[row["status"]]),
    }


def _rate(numerator, denominator):
    return round(numerator / denominator, 6) if denominator else None


def _percent(numerator, denominator):
    # 1/34 = 0.02941176... -> "2.9412%"；50% 与 100% 同样按四位小数表达。
    if not denominator:
        return None
    return f"{round(numerator * 100 / denominator, 4):.4f}%"


class DispatchService:
    def __init__(self, store):
        self.store = store
        self.store.initialize()
        # 单写者：所有分拨写事务在同一后台线程顺序提交，避免多连接写竞争。
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="dispatch-writer")

    def _write(self, work):
        return self._writer.submit(work).result()

    # -- 到柜询问（开单 / 同号重发） ---------------------------------------
    def register_inquiry(self, actor, payload, key):
        actor.require("workflow")
        payload = object_value(payload, "inquiry payload")
        ticket_no = text(payload.get("ticket_no"), "ticket_no", 80)
        barrel = text(payload.get("barrel_serial"), "barrel_serial", 80)
        terminal_id = _terminal(payload.get("terminal_id"))
        shift_id = _shift(payload.get("shift_id"))

        def job():
            with _write_transaction(self.store) as db:
                def apply():
                    existing = db.execute(
                        "SELECT * FROM dispatch_tickets WHERE ticket_no=?", (ticket_no,)).fetchone()
                    if existing is not None:
                        # 同号重发：沿用原单号，只追加一次扫码，绝不另开新单。
                        if existing["barrel_serial"] != barrel or existing["terminal_id"] != terminal_id:
                            raise Conflict("Ticket number is already bound to another inquiry")
                        return self._record_retry(db, actor, existing, shift_id)
                    return self._open_ticket(db, actor, ticket_no, barrel, terminal_id, shift_id)

                return _once(db, actor, key, "register_inquiry", payload, apply)

        return self._write(job)

    def _open_ticket(self, db, actor, ticket_no, barrel, terminal_id, shift_id):
        district = domain.TERMINALS[terminal_id]["district"]
        suspended = _is_suspended(db, terminal_id, shift_id)
        phase = _phase(db, shift_id)
        status = domain.TICKET_CLOSED if suspended else domain.TICKET_OPEN
        seq = db.execute("SELECT COALESCE(MAX(created_seq),0)+1 AS s FROM dispatch_tickets").fetchone()["s"]
        db.execute(
            "INSERT INTO dispatch_tickets(ticket_no,barrel_serial,terminal_id,district,shift_id,"
            "status,phase,created_seq) VALUES (?,?,?,?,?,?,?,?)",
            (ticket_no, barrel, terminal_id, district, shift_id, status, phase, seq))
        outcome = domain.SCAN_TURNED_AWAY if suspended else domain.SCAN_DELIVERED
        db.execute(
            "INSERT INTO dispatch_scans(ticket_no,terminal_id,attempt,outcome,phase) VALUES (?,?,1,?,?)",
            (ticket_no, terminal_id, outcome, phase))
        _audit(db, actor, "register_inquiry", ticket_no,
               {"terminal_id": terminal_id, "outcome": outcome, "new_ticket": True,
                "turned_away": suspended})
        row = _ticket(db, ticket_no)
        response = {
            "ticket_no": ticket_no, "new_ticket": True,
            "inquiry_counted": not suspended,
            "status": status,
            "guidance": self._guidance(db, row, terminal_id, suspended, shift_id),
            "ticket": _ticket_payload(row, db),
        }
        if suspended:
            response["closed_terminal"] = terminal_id
        return response

    def _record_retry(self, db, actor, existing, shift_id):
        ticket_no = existing["ticket_no"]
        terminal_id = existing["terminal_id"]
        suspended = _is_suspended(db, terminal_id, shift_id)
        phase = _phase(db, shift_id)
        attempt = _next_attempt(db, ticket_no, terminal_id)
        outcome = domain.SCAN_TURNED_AWAY if suspended else domain.SCAN_RETRY
        db.execute(
            "INSERT INTO dispatch_scans(ticket_no,terminal_id,attempt,outcome,phase) VALUES (?,?,?,?,?)",
            (ticket_no, terminal_id, attempt, outcome, phase))
        _audit(db, actor, "register_inquiry", ticket_no,
               {"terminal_id": terminal_id, "attempt": attempt, "outcome": outcome,
                "new_ticket": False, "turned_away": suspended})
        row = _ticket(db, ticket_no)
        return {
            "ticket_no": ticket_no, "new_ticket": False,
            "inquiry_counted": False,
            "status": row["status"],
            "replayed": True, "attempt": attempt,
            "guidance": self._guidance(db, row, terminal_id, suspended, shift_id),
            "ticket": _ticket_payload(row, db),
        }

    def _guidance(self, db, row, terminal_id, suspended, shift_id):
        """停收生效后的答复不能再让司机去东码头交桶。"""
        if not suspended:
            return {"deliver_at": terminal_id, "allowed": True}
        return {
            "allowed": False,
            "closed_terminal": terminal_id,
            "message": f"{terminal_id} 已停收，请勿前往交桶",
            "alternatives": self._open_alternatives(db, shift_id, terminal_id),
        }

    def _open_alternatives(self, db, shift_id, exclude):
        result = []
        for terminal_id, info in domain.TERMINALS.items():
            if terminal_id == exclude or _is_suspended(db, terminal_id, shift_id):
                continue
            remaining = self._remaining_capacity(db, terminal_id, shift_id)
            if remaining > 0:
                result.append({"terminal_id": terminal_id, "district": info["district"],
                               "remaining_capacity": remaining})
        return result

    def _remaining_capacity(self, db, terminal_id, shift_id):
        capacity = domain.TERMINALS[terminal_id]["capacity"]
        used = db.execute(
            "SELECT COUNT(*) AS c FROM dispatch_tickets WHERE destination=? AND shift_id=?",
            (terminal_id, shift_id)).fetchone()["c"]
        return capacity - used

    # -- 停收 -------------------------------------------------------------
    def suspend_terminal(self, actor, payload, key):
        actor.require("edit")
        payload = object_value(payload, "suspension payload")
        terminal_id = _terminal(payload.get("terminal_id"))
        shift_id = _shift(payload.get("shift_id"))
        reason = text(payload.get("reason"), "reason", 200)

        def job():
            with _write_transaction(self.store) as db:
                def apply():
                    if _is_suspended(db, terminal_id, shift_id):
                        raise Conflict("Terminal is already suspended for this shift")
                    db.execute(
                        "INSERT INTO dispatch_suspensions(terminal_id,shift_id,reason,actor) "
                        "VALUES (?,?,?,?)", (terminal_id, shift_id, reason, actor.name))
                    # 停收只影响此后的新询问；停收前已开的真实单保持有效，仍计入当班分母。
                    _audit(db, actor, "suspend_terminal", None,
                           {"terminal_id": terminal_id, "shift_id": shift_id, "reason": reason})
                    return {"terminal_id": terminal_id, "shift_id": shift_id, "suspended": True,
                            "suspended_at": _suspended_at(db, terminal_id, shift_id),
                            "alternatives": self._open_alternatives(db, shift_id, terminal_id)}
                return _once(db, actor, key, "suspend_terminal", payload, apply)

        return self._write(job)

    # -- 拒收（含迟到补登，同记录重试不新增拒收） ---------------------------
    def record_rejection(self, actor, payload, key):
        actor.require("workflow")
        payload = object_value(payload, "rejection payload")
        ticket_no = text(payload.get("ticket_no"), "ticket_no", 80)
        shift_id = _shift(payload.get("shift_id"))

        def job():
            with _write_transaction(self.store) as db:
                def apply():
                    row = _ticket(db, ticket_no)
                    if row["shift_id"] != shift_id:
                        raise BusinessError("Ticket belongs to a different shift")
                    if row["status"] == domain.TICKET_CLOSED:
                        raise BusinessError("Ticket was turned away after suspension and is not an inquiry")
                    already = bool(row["rejected"])
                    if not already:
                        # 已确认改去向的单补登拒收时保留 rerouted 状态，确认的去向仍然有效。
                        new_status = (row["status"] if row["status"] == domain.TICKET_REROUTED
                                      else domain.TICKET_REJECTED)
                        db.execute(
                            "UPDATE dispatch_tickets SET rejected=1,status=?,"
                            "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE ticket_no=?",
                            (new_status, ticket_no))
                        db.execute(
                            "INSERT INTO dispatch_scans(ticket_no,terminal_id,attempt,outcome,phase) "
                            "VALUES (?,?,?,?,?)",
                            (ticket_no, row["terminal_id"],
                             _next_attempt(db, ticket_no, row["terminal_id"]), domain.SCAN_REJECTED,
                             _phase(db, shift_id)))
                    # 无论是否首次都幂等：同一拒收记录重试不新增拒收、不新增单。
                    _audit(db, actor, "record_rejection", ticket_no,
                           {"already_recorded": already, "terminal_id": row["terminal_id"]})
                    row = _ticket(db, ticket_no)
                    return {"ticket_no": ticket_no, "rejected": True,
                            "already_recorded": already, "status": row["status"],
                            "inquiry_counted": True,
                            "ticket": _ticket_payload(row, db)}
                return _once(db, actor, key, "record_rejection", payload, apply)

        return self._write(job)

    # -- 改去向（柜机确认 / 柜员确认，均沿用原单号） -------------------------
    def reroute(self, actor, payload, key):
        actor.require("workflow")
        payload = object_value(payload, "reroute payload")
        ticket_no = text(payload.get("ticket_no"), "ticket_no", 80)
        new_terminal = _terminal(payload.get("destination"))
        confirmed_by = text(payload.get("confirmed_by"), "confirmed_by", 20)
        shift_id = _shift(payload.get("shift_id"))
        if confirmed_by not in domain.CONFIRMATIONS:
            raise BusinessError("confirmed_by must be 'cabinet' or 'teller'")

        def job():
            with _write_transaction(self.store) as db:
                def apply():
                    row = _ticket(db, ticket_no)
                    if row["shift_id"] != shift_id:
                        raise BusinessError("Ticket belongs to a different shift")
                    if row["terminal_id"] == new_terminal:
                        raise BusinessError("New destination must differ from the original terminal")
                    if row["status"] == domain.TICKET_REROUTED:
                        raise Conflict("Ticket already has a confirmed destination")
                    if _is_suspended(db, new_terminal, shift_id):
                        raise BusinessError("Destination terminal is suspended")
                    remaining = self._remaining_capacity(db, new_terminal, shift_id)
                    if remaining <= 0:
                        raise BusinessError("Destination terminal has no remaining capacity")
                    db.execute(
                        "UPDATE dispatch_tickets SET status=?,destination=?,destination_confirmed_by=?,"
                        "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE ticket_no=?",
                        (domain.TICKET_REROUTED, new_terminal, confirmed_by, ticket_no))
                    # 改去向沿用原单号，不写入新单；只留审计，不算一次到柜询问。
                    _audit(db, actor, "reroute", ticket_no,
                           {"from": row["terminal_id"], "to": new_terminal,
                            "confirmed_by": confirmed_by, "new_inquiry": False})
                    row = _ticket(db, ticket_no)
                    return {"ticket_no": ticket_no, "new_inquiry": False,
                            "destination": new_terminal,
                            "destination_district": domain.TERMINALS[new_terminal]["district"],
                            "confirmed_by": confirmed_by,
                            "remaining_capacity": self._remaining_capacity(db, new_terminal, shift_id),
                            "ticket": _ticket_payload(row, db)}
                return _once(db, actor, key, "reroute", payload, apply)

        return self._write(job)

    # -- 同号查询：司机要看清新去向是否已确认、旧纸单还能办什么 ---------------
    def lookup_ticket(self, actor, ticket_no):
        actor.require("search")
        ticket_no = text(ticket_no, "ticket_no", 80)
        with self.store.transaction() as db:
            row = _ticket(db, ticket_no)
            payload = _ticket_payload(row, db)
            destination_confirmed = (
                row["status"] == domain.TICKET_REROUTED and row["destination"] is not None)
            response = {
                **payload,
                "destination_confirmed": destination_confirmed,
                "original_terminal": row["terminal_id"],
                "original_district": row["district"],
                "paper_can": list(domain.PAPER_CAPABILITIES[row["status"]]),
            }
            if destination_confirmed:
                response["destination_district"] = domain.TERMINALS[row["destination"]]["district"]
                response["remaining_capacity"] = self._remaining_capacity(
                    db, row["destination"], row["shift_id"])
            if _is_suspended(db, row["terminal_id"], row["shift_id"]):
                response["original_terminal_suspended"] = True
            return response

    # -- 当班统计：分拨员要看实际到柜询问的拒收率 ---------------------------
    def shift_stats(self, actor, shift_id):
        actor.require("search")
        shift_id = _shift(shift_id)
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT * FROM dispatch_tickets WHERE shift_id=? ORDER BY created_seq",
                (shift_id,)).fetchall()
            counted = [r for r in rows if r["status"] != domain.TICKET_CLOSED]
            total_scans = db.execute(
                "SELECT COUNT(*) AS c FROM dispatch_scans s JOIN dispatch_tickets t "
                "ON t.ticket_no=s.ticket_no WHERE t.shift_id=?", (shift_id,)).fetchone()["c"]
            boundary = self._suspension_boundary(db, shift_id)
            inquiries = len(counted)
            rejected = sum(1 for r in counted if r["rejected"])
            return {
                "shift_id": shift_id,
                "inquiries": inquiries,
                "rejected_inquiries": rejected,
                "rejection_rate": _rate(rejected, inquiries),
                "rejection_rate_percent": _percent(rejected, inquiries),
                "scan_attempts": total_scans,
                "tickets": [r["ticket_no"] for r in rows],
                "after_suspension": self._stats_segment(db, shift_id, boundary),
                "suspension_boundary": boundary,
            }

    def _suspension_boundary(self, db, shift_id):
        rows = db.execute(
            "SELECT terminal_id,suspended_at FROM dispatch_suspensions WHERE shift_id=? "
            "ORDER BY suspended_at", (shift_id,)).fetchall()
        return [dict(row) for row in rows]

    def _stats_segment(self, db, shift_id, boundary):
        """停收后的版本：停收之后没有任何新单（新询问被劝离、不计单），
        迟到拒收挂在停收前已开的旧单上，因此新单数恒为零、新增拒收也为零。"""
        if not boundary:
            return None
        new_tickets = db.execute(
            "SELECT COUNT(*) AS c FROM dispatch_tickets WHERE shift_id=? AND phase='after' "
            "AND status!=?", (shift_id, domain.TICKET_CLOSED)).fetchone()["c"]
        new_rejections = db.execute(
            "SELECT COUNT(*) AS c FROM dispatch_scans s JOIN dispatch_tickets t "
            "ON t.ticket_no=s.ticket_no WHERE t.shift_id=? AND s.outcome=? "
            "AND t.phase='after' AND t.status!=?",
            (shift_id, domain.SCAN_REJECTED, domain.TICKET_CLOSED)).fetchone()["c"]
        return {"new_inquiries": new_tickets, "new_rejections": new_rejections,
                "rejection_rate": _rate(new_rejections, new_tickets),
                "rejection_rate_percent": _percent(new_rejections, new_tickets)}

    def audit_trail(self, actor, after=0):
        actor.require("audit")
        integer(after, "after")
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT * FROM dispatch_audit WHERE event_no>? ORDER BY event_no LIMIT 100", (after,))
            return {"events": [{"event_no": r["event_no"], "actor": r["actor"], "action": r["action"],
                                "ticket_no": r["ticket_no"], "details": load(r["details"]),
                                "created_at": r["created_at"]} for r in rows]}
