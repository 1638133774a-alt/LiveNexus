from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from python.zhibo.actions import ApprovalQueue
from python.zhibo.auth import AuthError, AuthManager, Principal
from python.zhibo.mcp_gateway import A2AService, MCPGateway
from python.zhibo.orchestrator import ZhiboRuntime
from python.zhibo.room import MultiRoomRuntime


def runtime():
    return ZhiboRuntime({"autoSimulate": False, "seed": True})


class SkillRAGTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rt = runtime()

    def test_progressive_disclosure(self):
        names = [s["name"] for s in self.rt.skills.list()]
        self.assertGreaterEqual(len(names), 8)
        hits = self.rt.skills.select("帮我做一场直播复盘", top_k=3)
        self.assertIn("live-review", [h["name"] for h in hits])
        loaded = self.rt.skills.load("live-review")
        self.assertTrue(loaded["body"].startswith("#"))
        ref = self.rt.skills.read_reference("live-selection", "references/selection-rubric.md")
        self.assertIn("综合分", ref["content"])
        result = self.rt.runSkill("live-selection", {"limit": 3})
        self.assertTrue(result["ok"])
        self.assertIn("ranking", result)

    def test_rag_citation_and_refusal(self):
        hit = self.rt.ragQuery("明前狮峰龙井怎么冲泡", top_k=2)
        self.assertFalse(hit["refused"])
        self.assertTrue(hit["hits"][0]["citation"]["chunkId"])
        miss = self.rt.ragQuery("量子引力波怎么检测", top_k=2)
        self.assertTrue(miss["refused"])

    def test_output_rail_rewrites_absolute_claim(self):
        result = self.rt.rails.check_output("这款茶百分百治好失眠", context={})
        self.assertEqual(result.action, "block")
        self.assertIn("不能替代药物", result.text)

    def test_input_rail_redacts_phone(self):
        result = self.rt.rails.check_input("我的手机号是13800138000")
        self.assertEqual(result.action, "redact")
        self.assertIn("138****8000", result.text)


class WorkflowTaskMemoryTest(unittest.TestCase):
    def setUp(self):
        self.rt = runtime()

    def test_workflow_interrupt_and_resume(self):
        first = self.rt.startWorkflow("eval_selfcheck", {})
        self.assertEqual(first["status"], "interrupted")
        thread_id = first["threadId"]
        resumed = self.rt.resumeWorkflow(thread_id, {"approved": True})
        self.assertEqual(resumed["status"], "completed")

    def test_task_artifact_roundtrip(self):
        task = self.rt.tasks.create("测试任务", kind="eval")
        self.rt.tasks.update(task["id"], status="running", progress=60, step="写产物")
        artifact = self.rt.tasks.add_artifact(task["id"], "# 产物\n内容", kind="report", title="报告")
        self.rt.tasks.complete(task["id"])
        fetched = self.rt.tasks.get(task["id"])
        self.assertEqual(fetched["status"], "completed")
        self.assertEqual(len(fetched["artifacts"]), 1)
        self.assertEqual(self.rt.tasks.get_artifact(artifact["id"])["sha256"], artifact["sha256"])

    def test_memory_stream_search_and_forget(self):
        self.rt.memoryStream.add("顾客问明前龙井的产地和冲泡水温", kind="episode", tags=["产地"])
        hits = self.rt.memoryStream.search("龙井产地", top_k=3)
        self.assertTrue(hits)
        self.assertGreater(hits[0]["score"], 0)


class SafetyAndProtocolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rt = runtime()

    def test_approval_binding_and_replay(self):
        queue = ApprovalQueue()
        item = queue.create(action="inventory.sync", payload={"productId": "P-01", "stock": 9},
                            risk="medium", dual=False, room_id="room-a", tenant_id="tenant-a")
        queue.approve(item["id"], approver="alice")
        self.assertFalse(queue.consume(item["id"], action="coupon.issue",
                                       payload={"amount": 999}, room_id="room-a", tenant_id="tenant-a"))
        self.assertFalse(queue.consume(item["id"], action="inventory.sync",
                                       payload={"productId": "P-01", "stock": 99},
                                       room_id="room-a", tenant_id="tenant-a"))
        self.assertTrue(queue.consume(item["id"], action="inventory.sync",
                                      payload={"productId": "P-01", "stock": 9},
                                      room_id="room-a", tenant_id="tenant-a"))
        self.assertFalse(queue.consume(item["id"], action="inventory.sync",
                                       payload={"productId": "P-01", "stock": 9},
                                       room_id="room-a", tenant_id="tenant-a"))

    def test_mcp_and_a2a(self):
        gateway = MCPGateway(self.rt)
        init = gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        tools = gateway.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertGreaterEqual(len(tools["result"]["tools"]), 10)
        card = A2AService(self.rt).agent_card()
        self.assertIn("mcp", card["endpoints"])
        self.assertTrue(card["skills"])

    def test_realtime_barge_in(self):
        director = self.rt.realtime
        director.speak("欢迎来到直播间，先看明前龙井。", priority=3, interruptible=True)
        director.speak("这款今天有活动。", priority=6, interruptible=True)
        snapshot = director.snapshot()
        self.assertGreaterEqual(snapshot["interruptCount"], 1)
        self.assertTrue(snapshot["replayBuffer"])

    def test_clip_planner_srt(self):
        text = "欢迎来到直播间。这个龙井今天只要299元，明前采摘，香气很干净。想喝的扣1。"
        result = self.rt.clipPlan(text, max_clips=2)
        self.assertTrue(result["clips"])
        self.assertIn("00:00", self.rt.clipPlanner.to_srt(result["clips"]))

    def test_evals_full_suite(self):
        report = self.rt.runEval()
        self.assertGreaterEqual(report["score"], 95.0)
        self.assertEqual(report["summary"]["fail"], 0)


class RoomAndAuthTest(unittest.TestCase):
    def test_room_action_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "rooms.db")
            control = MultiRoomRuntime(emit=lambda *_: None, seed=False, db_path=db_path)
            room_b = control.createRoom("room-b", platform="simulation", seed=False)
            control.switchRoom("room-001")
            a = control.invokeAction("inventory.sync", {"productId": "P-01", "stock": 20},
                                     room_id="room-001", auto_approve=False)
            b = control.invokeAction("inventory.sync", {"productId": "P-01", "stock": 20},
                                     room_id="room-b", auto_approve=False)
            self.assertNotEqual(a["result"]["approvalId"], b["result"]["approvalId"])
            self.assertEqual(room_b["roomId"], "room-b")

    def test_auth_roles(self):
        manager = AuthManager(tokens={
            "viewer-token": Principal(name="v", role="viewer", tenant_id="t1"),
            "operator-token": Principal(name="o", role="operator", tenant_id="t1"),
        })
        viewer = manager.authenticate({"Authorization": "Bearer viewer-token"})
        with self.assertRaises(AuthError):
            manager.authorize(viewer, "/api/llm/config", "POST")
        operator = manager.authenticate({"Authorization": "Bearer operator-token"})
        manager.authorize(operator, "/api/skills", "GET")
        with self.assertRaises(AuthError):
            manager.authenticate({"Authorization": "Bearer operator-token"}, tenant_header="t2")


if __name__ == "__main__":
    unittest.main()
