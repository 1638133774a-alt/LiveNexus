"""多租户/多房间/副驾/治理能力的单元测试。"""
import os
import tempfile
import unittest

os.environ.setdefault("ZHIBO_TEST_MODE", "1")

from zhibo.events import EventGateway, EventEnvelope, EVT_DANMAKU
from zhibo.async_llm import AsyncLLMExecutor, CircuitBreaker, CircuitState
from zhibo.actions import ActionGateway, ApprovalQueue
from zhibo.room import MultiRoomRuntime
from zhibo.copilot import CopilotEngine, FAQ_KB, SENSITIVE_TOPICS
from zhibo.persistence import Persistence


class EventGatewayTest(unittest.TestCase):
    def test_envelope_carries_tenant_room_platform(self):
        env = EventEnvelope(type_=EVT_DANMAKU, payload={"text": "hi"},
                            tenant_id="t1", room_id="room-9", platform="douyin")
        d = env.to_dict()
        self.assertEqual(d["tenantId"], "t1")
        self.assertEqual(d["roomId"], "room-9")
        self.assertEqual(d["platform"], "douyin")
        self.assertEqual(d["scope"], "t1/douyin/room-9")

    def test_emit_routes_by_type_and_room(self):
        g = EventGateway()
        seen = []
        g.subscribe(EVT_DANMAKU, lambda e: seen.append(("type", e.room_id)))
        g.subscribe_room("room-2", lambda e: seen.append(("room", e.room_id)))
        g.emit_text("你好", room_id="room-2")
        self.assertIn(("type", "room-2"), seen)
        self.assertIn(("room", "room-2"), seen)

    def test_subscriber_error_isolated(self):
        g = EventGateway()
        g.subscribe(EVT_DANMAKU, lambda e: (_ for _ in ()).throw(RuntimeError("boom")))
        g.subscribe(EVT_DANMAKU, lambda e: None)
        env = g.emit_text("x")
        self.assertIsNotNone(env)
        self.assertEqual(g.status()["counters"]["errors"], 1)


class AsyncLLMTest(unittest.TestCase):
    def test_cache_hit(self):
        from zhibo.llm import LocalLLM
        llm = LocalLLM({"products": [], "forceOffline": True})
        ex = AsyncLLMExecutor(max_workers=2, cache_size=10)
        try:
            ex.classify("太贵了", fallback=llm)
            ex.classify("太贵了", fallback=llm)
            s = ex.snapshot()
            self.assertEqual(s["cacheHits"], 1)
            self.assertEqual(s["cacheSize"], 1)
        finally:
            ex.shutdown(wait=False)

    def test_circuit_breaker_trips_and_rejects(self):
        cb = CircuitBreaker(failure_threshold=2, cooldown_s=100)
        self.assertEqual(cb.state, CircuitState.CLOSED)
        cb.on_failure("e1")
        cb.on_failure("e2")
        self.assertEqual(cb.state, CircuitState.OPEN)
        self.assertFalse(cb.allows())
        self.assertEqual(cb.snapshot()["totalRejected"], 1)


class ActionGovernanceTest(unittest.TestCase):
    def setUp(self):
        self.tmpdb = os.path.join(tempfile.gettempdir(), "zhibo_test_actions.db")
        if os.path.exists(self.tmpdb):
            os.remove(self.tmpdb)
        self.control = MultiRoomRuntime(emit=lambda *_: None, db_path=self.tmpdb)

    def tearDown(self):
        try:
            self.control.shared_llm_executor.shutdown(wait=False)
        except Exception:
            pass
        if os.path.exists(self.tmpdb):
            try:
                os.remove(self.tmpdb)
            except Exception:
                pass

    def test_shadow_and_idempotency(self):
        r1 = self.control.invokeAction("faq.auto_reply", {"question": "怎么泡"}, room_id="room-001")
        r2 = self.control.invokeAction("faq.auto_reply", {"question": "怎么泡"}, room_id="room-001")
        self.assertEqual(r1["status"], "shadowed")
        self.assertEqual(r2["status"], "duplicate")

    def test_price_floor_rejects(self):
        self.control.action_gateway.price_floor_map = {"P-02": 190}
        r = self.control.invokeAction("pricing.change", {"productId": "P-02", "price": 169},
                                      room_id="room-001", auto_approve=True)
        self.assertEqual(r["status"], "rejected")
        self.assertIn("价格红线", r["error"])

    def test_dual_approval_then_execute(self):
        r = self.control.invokeAction("product.publish", {"productId": "P-01"}, room_id="room-001")
        approval_id = r["result"]["approvalId"]
        self.assertTrue(r["result"]["dualRequired"])
        a1 = self.control.approveAction(approval_id, approver="alice", execute=False)
        self.assertEqual(a1["status"], "partial")
        a2 = self.control.approveAction(approval_id, approver="bob", execute=True)
        self.assertEqual(a2["status"], "approved")
        self.assertEqual(a2.get("execution", {}).get("status"), "executed")

    def test_receipt_persisted(self):
        self.control.invokeAction("faq.auto_reply", {"question": "发货"}, room_id="room-001")
        self.assertGreaterEqual(self.control.shared_persistence.snapshot()["actionReceipts"], 1)


class MultiRoomTest(unittest.TestCase):
    def setUp(self):
        self.tmpdb = os.path.join(tempfile.gettempdir(), "zhibo_test_rooms.db")
        if os.path.exists(self.tmpdb):
            os.remove(self.tmpdb)
        self.control = MultiRoomRuntime(emit=lambda *_: None, seed=False, db_path=self.tmpdb)

    def tearDown(self):
        try:
            self.control.shared_llm_executor.shutdown(wait=False)
        except Exception:
            pass
        if os.path.exists(self.tmpdb):
            try:
                os.remove(self.tmpdb)
            except Exception:
                pass

    def test_room_isolation(self):
        self.control.createRoom("room-002", platform="douyin")
        r1 = self.control.getRoom("room-001")
        r2 = self.control.getRoom("room-002")
        self.assertIsNot(r1.runtime, r2.runtime)
        self.assertIsNot(r1.lock, r2.lock)
        self.assertIsNot(r1.bus, r2.bus)

    def test_gateway_routes_to_correct_room(self):
        self.control.createRoom("room-002")
        # 两个房间都开播
        for rid in ("room-001", "room-002"):
            rt = self.control.getRoom(rid).runtime
            rt.prepare()
            rt.startLive()
        # 只给 room-002 发事件
        self.control.emit_text("room2 专属弹幕", room_id="room-002")
        c1 = self.control.getRoom("room-001").runtime.session["comments"]
        c2 = self.control.getRoom("room-002").runtime.session["comments"]
        self.assertEqual(c1, 0)
        self.assertEqual(c2, 1)

    def test_switch_and_remove(self):
        self.control.createRoom("room-002")
        self.control.createRoom("room-003")
        self.control.switchRoom("room-002")
        self.assertEqual(self.control.active_room_id, "room-002")
        self.assertTrue(self.control.removeRoom("room-003"))
        self.assertNotIn("room-003", self.control.rooms)
        with self.assertRaises(RuntimeError):
            self.control.removeRoom("room-001")

    def test_ab_experiment(self):
        self.control.createRoom("room-002")
        exp = self.control.createAB(experiment_id="AB-X", room_a="room-001", room_b="room-002")
        self.assertEqual(exp["roomA"], "room-001")
        self.assertEqual(len(self.control.listAB()), 1)


class CopilotTest(unittest.TestCase):
    def setUp(self):
        self.tmpdb = os.path.join(tempfile.gettempdir(), "zhibo_test_copilot.db")
        if os.path.exists(self.tmpdb):
            os.remove(self.tmpdb)
        self.control = MultiRoomRuntime(emit=lambda *_: None, seed=False, db_path=self.tmpdb)

    def tearDown(self):
        try:
            self.control.shared_llm_executor.shutdown(wait=False)
        except Exception:
            pass
        if os.path.exists(self.tmpdb):
            try:
                os.remove(self.tmpdb)
            except Exception:
                pass

    def test_sidecar_readonly(self):
        card = self.control.sidecar("room-001")
        self.assertTrue(card["readOnly"])
        self.assertTrue(card["next30s"])
        self.assertIn("floorPrice", card["priceAnchor"])

    def test_faq_template_not_freeform(self):
        faq = self.control.getRoom("room-001").copilot.retrieve_faq("怎么冲泡")
        self.assertEqual(faq["category"], "冲泡")
        self.assertFalse(faq["needs_human"])
        self.assertFalse(faq["freeform"])
        self.assertNotIn("{", faq["template"])

    def test_sensitive_to_human(self):
        faq = self.control.getRoom("room-001").copilot.retrieve_faq("能降血糖吗")
        self.assertTrue(faq["needs_human"])

    def test_shadow_adoption(self):
        card = self.control.sidecar("room-001")
        self.control.recordAdoption(card["id"], adopted=True, room_id="room-001")
        report = self.control.shadowReport("room-001")
        self.assertEqual(report["sidecar"]["adopted"], 1)
        self.assertEqual(report["sidecar"]["adoptionRate"], 1.0)


class PersistenceMultiTenantTest(unittest.TestCase):
    def test_columns_and_rooms(self):
        tmpdb = os.path.join(tempfile.gettempdir(), "zhibo_test_persist.db")
        if os.path.exists(tmpdb):
            os.remove(tmpdb)
        p = Persistence(db_path=tmpdb)
        p.upsert_session({"id": "S-1", "roomId": "room-7", "tenantId": "t-A", "platform": "douyin", "stage": "live"})
        self.assertEqual(p.list_rooms()[0]["roomId"], "room-7")
        self.assertTrue(p.snapshot()["multiTenant"])
        os.remove(tmpdb)


if __name__ == "__main__":
    unittest.main(verbosity=2)
