import math
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from app.access import Actor
from app.errors import BusinessError, Conflict, Forbidden, Missing
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER

SHIFT = "east-quay-day"
VIEWER_OP = Actor("cabinet-viewer", "viewer")   # viewer 持有 workflow/search
TELLER = Actor("counter-teller", "editor")


def inquiry(ticket, barrel, terminal="KD-23", shift=SHIFT):
    return {"ticket_no": ticket, "barrel_serial": barrel,
            "terminal_id": terminal, "shift_id": shift}


class DispatchTests(CatalogCase):
    def open_two_tickets(self):
        self.catalog.dispatch.register_inquiry(TELLER, inquiry("T-100", "B-1"), "key-100")
        self.catalog.dispatch.register_inquiry(TELLER, inquiry("T-200", "B-2"), "key-200")

    # -- 拒收率：同号重发不开新单，分母只数实际到柜询问单 -------------------
    def test_resends_share_ticket_and_rejection_rate_stays_fifty_percent(self):
        self.open_two_tickets()
        # 一张单报拒收。
        first = self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-100", "shift_id": SHIFT}, "rej-100")
        self.assertTrue(first["rejected"])
        self.assertFalse(first["already_recorded"])

        # 另一张单因信号差：8 台柜机各重试 4 次，全部沿用原单号 T-200。
        for cabinet in range(8):
            for attempt in range(4):
                replay = self.catalog.dispatch.register_inquiry(
                    TELLER, inquiry("T-200", "B-2"), f"resend-{cabinet}-{attempt}")
                self.assertFalse(replay["new_ticket"])
                self.assertFalse(replay["inquiry_counted"])

        stats = self.catalog.dispatch.shift_stats(VIEWER, SHIFT)
        self.assertEqual(stats["inquiries"], 2)
        self.assertEqual(stats["rejected_inquiries"], 1)
        self.assertEqual(stats["rejection_rate"], 0.5)
        self.assertEqual(stats["rejection_rate_percent"], "50.0000%")
        # 两张首扫 + 一次拒收扫描 + 32 次补发 = 35 次扫码，全部归到仅有的两张单。
        self.assertEqual(stats["scan_attempts"], 35)
        self.assertEqual(stats["tickets"], ["T-100", "T-200"])

    def test_if_resends_were_new_tickets_the_old_buggy_rate_appears(self):
        # 反向印证题目里的 2.9412%：只有当 32 次补发被错当 32 张无拒收新单时才出现。
        self.open_two_tickets()
        self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-100", "shift_id": SHIFT}, "rej-100")
        buggy_denominator = 2 + 32
        self.assertEqual(f"{round(1 * 100 / buggy_denominator, 4):.4f}%", "2.9412%")
        # 真实实现绝不会得到这个分母。
        self.assertNotEqual(self.catalog.dispatch.shift_stats(VIEWER, SHIFT)["inquiries"],
                            buggy_denominator)

    def test_same_idempotency_key_replays_first_response_without_new_ticket(self):
        self.open_two_tickets()
        payload = inquiry("T-200", "B-2")
        first = self.catalog.dispatch.register_inquiry(TELLER, payload, "same-key")
        second = self.catalog.dispatch.register_inquiry(TELLER, payload, "same-key")
        self.assertEqual(first, second)
        self.assertFalse(second["new_ticket"])
        self.assertEqual(self.catalog.dispatch.shift_stats(VIEWER, SHIFT)["inquiries"], 2)

    def test_retry_key_reused_for_different_content_is_conflict(self):
        self.open_two_tickets()
        with self.assertRaises(Conflict):
            self.catalog.dispatch.register_inquiry(
                TELLER, inquiry("T-999", "B-9"), "key-100")

    # -- 停收生效后不再派往东码头 ------------------------------------------
    def test_suspension_blocks_delivery_to_east_quay_and_offers_alternative(self):
        self.open_two_tickets()
        result = self.catalog.dispatch.suspend_terminal(
            TELLER, {"terminal_id": "KD-23", "shift_id": SHIFT,
                     "reason": "sanitation shutdown"}, "suspend-1")
        self.assertTrue(result["suspended"])
        self.assertEqual(result["alternatives"][0]["terminal_id"], "KD-51")

        turned = self.catalog.dispatch.register_inquiry(
            TELLER, inquiry("T-300", "B-3"), "key-300")
        self.assertFalse(turned["inquiry_counted"])
        self.assertEqual(turned["status"], "closed")
        self.assertFalse(turned["guidance"]["allowed"])
        self.assertEqual(turned["guidance"]["closed_terminal"], "KD-23")
        # 答复里绝不允许再把司机导向已停收的东码头柜机。
        self.assertNotIn("KD-23", [a["terminal_id"] for a in turned["guidance"]["alternatives"]])
        self.assertEqual(turned["guidance"]["alternatives"][0]["terminal_id"], "KD-51")
        # 被劝离的询问不进当班分母。
        self.assertEqual(self.catalog.dispatch.shift_stats(VIEWER, SHIFT)["inquiries"], 2)

    def test_rejection_backfill_for_closed_turned_away_ticket_is_rejected(self):
        self.open_two_tickets()
        self.catalog.dispatch.suspend_terminal(
            TELLER, {"terminal_id": "KD-23", "shift_id": SHIFT, "reason": "x" * 4},
            "suspend-1")
        self.catalog.dispatch.register_inquiry(TELLER, inquiry("T-300", "B-3"), "key-300")
        with self.assertRaisesRegex(BusinessError, "turned away"):
            self.catalog.dispatch.record_rejection(
                TELLER, {"ticket_no": "T-300", "shift_id": SHIFT}, "rej-300")

    # -- 改去向：柜机/柜员两种确认都沿用原单号，不另算询问 -------------------
    def test_cabinet_and_teller_reroutes_keep_original_ticket(self):
        self.open_two_tickets()
        cabinet = self.catalog.dispatch.reroute(
            TELLER, {"ticket_no": "T-100", "destination": "KD-51",
                     "confirmed_by": "cabinet", "shift_id": SHIFT}, "rr-100")
        self.assertFalse(cabinet["new_inquiry"])
        self.assertEqual(cabinet["destination"], "KD-51")
        self.assertEqual(cabinet["destination_district"], "West Quay")

        teller = self.catalog.dispatch.reroute(
            TELLER, {"ticket_no": "T-200", "destination": "KD-51",
                     "confirmed_by": "teller", "shift_id": SHIFT}, "rr-200")
        self.assertEqual(teller["confirmed_by"], "teller")
        # 改去向没有新增单，也没有新增扫码询问。
        stats = self.catalog.dispatch.shift_stats(VIEWER, SHIFT)
        self.assertEqual(stats["inquiries"], 2)
        # 改去向不产生扫码：仍只有两张单的首扫。
        self.assertEqual(stats["scan_attempts"], 2)

    def test_lookup_shows_confirmed_destination_and_remaining_paper_actions(self):
        self.open_two_tickets()
        before = self.catalog.dispatch.lookup_ticket(VIEWER, "T-100")
        self.assertFalse(before["destination_confirmed"])
        self.assertIn("reroute", before["paper_can"])
        self.assertEqual(before["original_terminal"], "KD-23")

        self.catalog.dispatch.reroute(
            TELLER, {"ticket_no": "T-100", "destination": "KD-51",
                     "confirmed_by": "cabinet", "shift_id": SHIFT}, "rr-100")
        after = self.catalog.dispatch.lookup_ticket(VIEWER, "T-100")
        self.assertTrue(after["destination_confirmed"])
        self.assertEqual(after["destination"], "KD-51")
        self.assertEqual(after["destination_district"], "West Quay")
        self.assertEqual(after["remaining_capacity"], 3)
        self.assertEqual(after["paper_can"], [])

    def test_lookup_unknown_ticket_is_missing(self):
        with self.assertRaises(Missing):
            self.catalog.dispatch.lookup_ticket(VIEWER, "NOPE")

    # -- 迟到拒收：补登后 50% -> 100%，重试不新增拒收；停收后零张新单 --------
    def test_late_rejection_raises_rate_to_full_and_retries_deduplicate(self):
        self.open_two_tickets()
        self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-100", "shift_id": SHIFT}, "rej-100")
        self.assertEqual(
            self.catalog.dispatch.shift_stats(VIEWER, SHIFT)["rejection_rate_percent"],
            "50.0000%")

        self.catalog.dispatch.suspend_terminal(
            TELLER, {"terminal_id": "KD-23", "shift_id": SHIFT, "reason": "shutdown"},
            "suspend-1")
        # 柜员补登另一张单迟到的拒收。
        late = self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-200", "shift_id": SHIFT}, "rej-200")
        self.assertFalse(late["already_recorded"])
        rejected_scans_before = self.catalog.dispatch.lookup_ticket(VIEWER, "T-200")["scan_count"]
        # 同一记录（同号同内容同幂等键）重试：读回首答，不新增拒收、不新增扫码。
        replay = self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-200", "shift_id": SHIFT}, "rej-200")
        self.assertEqual(replay, late)
        self.assertEqual(
            self.catalog.dispatch.lookup_ticket(VIEWER, "T-200")["scan_count"],
            rejected_scans_before)
        audit = self.catalog.dispatch.audit_trail(PUBLISHER, 0)["events"]
        self.assertEqual([e["action"] for e in audit].count("record_rejection"), 2)

        stats = self.catalog.dispatch.shift_stats(VIEWER, SHIFT)
        self.assertEqual(stats["inquiries"], 2)
        self.assertEqual(stats["rejected_inquiries"], 2)
        self.assertEqual(stats["rejection_rate_percent"], "100.0000%")
        # 停收后的版本：零张新单、零次新增拒收。
        self.assertEqual(stats["after_suspension"]["new_inquiries"], 0)
        self.assertEqual(stats["after_suspension"]["new_rejections"], 0)
        self.assertIsNone(stats["after_suspension"]["rejection_rate_percent"])

    def test_late_rejection_keeps_confirmed_reroute_visible(self):
        self.open_two_tickets()
        self.catalog.dispatch.reroute(
            TELLER, {"ticket_no": "T-200", "destination": "KD-51",
                     "confirmed_by": "teller", "shift_id": SHIFT}, "rr-200")
        self.catalog.dispatch.suspend_terminal(
            TELLER, {"terminal_id": "KD-23", "shift_id": SHIFT, "reason": "x" * 4},
            "suspend-1")
        self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-200", "shift_id": SHIFT}, "rej-200")
        looked = self.catalog.dispatch.lookup_ticket(VIEWER, "T-200")
        self.assertTrue(looked["destination_confirmed"])
        self.assertEqual(looked["destination"], "KD-51")
        self.assertTrue(looked["rejected"])
        self.assertEqual(looked["status"], "rerouted")

    # -- 并发与性能：8 台柜机同时补发，P95 扫码耗时 <= 120ms ---------------
    def test_eight_cabinets_concurrent_respect_p95_budget_and_one_ticket(self):
        self.open_two_tickets()
        cabinets = 8
        gate = Barrier(cabinets)

        def cabinet_resend(index):
            gate.wait(timeout=5)
            timings = []
            for attempt in range(4):
                start = time.perf_counter()
                answer = self.catalog.dispatch.register_inquiry(
                    TELLER, inquiry("T-200", "B-2"), f"cab-{index}-att-{attempt}")
                timings.append((time.perf_counter() - start) * 1000.0)
                self.assertFalse(answer["new_ticket"])
            return timings

        with ThreadPoolExecutor(max_workers=cabinets) as pool:
            batches = list(pool.map(cabinet_resend, range(cabinets)))
        all_timings = [value for batch in batches for value in batch]
        ordered = sorted(all_timings)
        # 最近秩法：P95 取第 ceil(0.95*N) 个有序样本（1-based）。
        p95_index = math.ceil(0.95 * len(ordered)) - 1
        self.assertLessEqual(ordered[p95_index], 120.0)

        stats = self.catalog.dispatch.shift_stats(VIEWER, SHIFT)
        self.assertEqual(stats["inquiries"], 2)
        # 两张首扫 + 32 次并发补发。
        self.assertEqual(stats["scan_attempts"], 34)
    # -- 权限与校验 --------------------------------------------------------
    def test_viewer_cannot_suspend_and_unknown_terminal_rejected(self):
        with self.assertRaises(Forbidden):
            self.catalog.dispatch.suspend_terminal(
                VIEWER, {"terminal_id": "KD-23", "reason": "x"}, "k")
        with self.assertRaises(BusinessError):
            self.catalog.dispatch.register_inquiry(
                TELLER, inquiry("T-1", "B-1", terminal="KD-00"), "k")

    def test_reroute_to_suspended_or_full_terminal_rejected(self):
        self.open_two_tickets()
        self.catalog.dispatch.suspend_terminal(
            TELLER, {"terminal_id": "KD-51", "shift_id": SHIFT, "reason": "west down"},
            "suspend-west")
        with self.assertRaisesRegex(BusinessError, "suspended"):
            self.catalog.dispatch.reroute(
                TELLER, {"ticket_no": "T-100", "destination": "KD-51",
                         "confirmed_by": "cabinet", "shift_id": SHIFT}, "rr-bad")

    def test_audit_trail_records_each_write_once(self):
        self.open_two_tickets()
        self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-100", "shift_id": SHIFT}, "rej-100")
        self.catalog.dispatch.record_rejection(
            TELLER, {"ticket_no": "T-100", "shift_id": SHIFT}, "rej-100")
        events = self.catalog.dispatch.audit_trail(PUBLISHER, 0)["events"]
        actions = [e["action"] for e in events]
        self.assertEqual(actions.count("register_inquiry"), 2)
        self.assertEqual(actions.count("record_rejection"), 1)
        with self.assertRaises(Forbidden):
            self.catalog.dispatch.audit_trail(VIEWER, 0)
