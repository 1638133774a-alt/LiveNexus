"""真实数据接入能力的单元测试（标准库 unittest，零第三方依赖）。"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.dirname(HERE)
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

from zhibo.ingest import detect_format, normalize_event, parse_events  # noqa: E402
from zhibo.webhook import SignatureVerifier, WebhookReceiver, parse_platform_event  # noqa: E402
from zhibo.export import build_report  # noqa: E402
from zhibo.persistence import Persistence  # noqa: E402
from zhibo.orchestrator import ZhiboRuntime  # noqa: E402


class IngestTest(unittest.TestCase):
    def test_detect_format(self):
        self.assertEqual(detect_format("text,user\na,b"), "csv")
        self.assertEqual(detect_format('[{"text":"a"}]'), "json")
        self.assertEqual(detect_format('{"text":"a"}\n{"text":"b"}'), "jsonl")

    def test_csv_import_chinese_columns(self):
        content = "弹幕,昵称,时间\n这个茶好喝吗,茶友,2026-11-21 20:15:00\n有优惠吗,新客,2026-11-21 20:16:00"
        result = parse_events(content)
        self.assertTrue(result["ok"])
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["events"][0]["user"], "茶友")
        self.assertEqual(result["events"][0]["text"], "这个茶好喝吗")

    def test_jsonl_import(self):
        content = '\n'.join([
            '{"content":"太贵了","nickname":"价格党","timestamp":1763743200000}',
            '{"content":"想要链接","nickname":"买家"}',
        ])
        result = parse_events(content)
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["format"], "jsonl")

    def test_normalize_gift_event(self):
        event = normalize_event({"event": "gift", "giftName": "小心心", "nickname": "粉丝"}, source="test")
        self.assertIsNotNone(event)
        self.assertIn("小心心", event["text"])


class WebhookTest(unittest.TestCase):
    def test_signature_token_mode(self):
        verifier = SignatureVerifier(secret="abc", mode="token")
        import hashlib
        body = '{"b":2,"a":1}'
        # 参数按 key 排序拼接 a=1(值1), b=2(值2) -> "12"
        expected = hashlib.sha256(("abc" + "12").encode("utf-8")).hexdigest()
        ok, _ = verifier.verify({"X-Signature": expected}, body, {"a": 1, "b": 2})
        self.assertTrue(ok)
        bad, _ = verifier.verify({"X-Signature": "wrong"}, body, {"a": 1, "b": 2})
        self.assertFalse(bad)

    def test_parse_platform_chat(self):
        event = parse_platform_event({
            "event": "WebcastChatMessage",
            "data": {"content": "这是真茶吗", "user": {"nickname": "直播间用户"}},
        })
        self.assertEqual(event["kind"], "comment")
        self.assertEqual(event["text"], "这是真茶吗")
        self.assertEqual(event["user"], "直播间用户")

    def test_receiver_end_to_end(self):
        runtime = ZhiboRuntime(emit=lambda *_: None, seed=False, auto_simulate=False)
        received = []
        receiver = WebhookReceiver(
            SignatureVerifier(mode="none"),
            delivery=lambda ev: received.append(ev) or "ok",
        )
        result = receiver.handle(
            headers={},
            raw_body='{"event":"WebcastChatMessage","content":"测试弹幕","nickname":"测试用户"}',
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(len(received), 1)


class ExportTest(unittest.TestCase):
    def test_markdown_report(self):
        report = build_report(
            {"kpis": {"gmv": 80000}, "causal": {"att": 0.014, "pValue": 0.004}, "lessons": ["测试教训"]},
            {"title": "测试场次", "stage": "reviewed"},
            [{"agent": "selector", "action": "生成方案", "risk": "low", "status": "executed"}],
            fmt="markdown",
        )
        self.assertEqual(report["format"], "markdown")
        self.assertIn("测试场次", report["content"])
        self.assertIn("因果归因", report["content"])

    def test_json_report(self):
        report = build_report({}, {}, [], fmt="json")
        self.assertEqual(report["format"], "json")
        self.assertIn("generatedAt", report["content"])


class PersistenceTest(unittest.TestCase):
    def test_episodes_and_profiles_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "test.db")
            store = Persistence(db_path=db)
            store.save_episode({"id": "E1", "title": "学习案例", "text": "内容", "lessons": ["L1"], "tags": ["T"], "createdAt": 1})
            store.save_profile("u1", {"interactionCount": 5})
            episodes = store.list_episodes()
            profiles = store.list_profiles()
            self.assertEqual(len(episodes), 1)
            self.assertEqual(episodes[0]["title"], "学习案例")
            self.assertEqual(profiles[0]["data"]["interactionCount"], 5)
            snap = store.snapshot()
            self.assertEqual(snap["episodes"], 1)
            self.assertEqual(snap["profiles"], 1)


class RuntimeIntegrationTest(unittest.TestCase):
    def test_import_and_tts_control(self):
        runtime = ZhiboRuntime(emit=lambda *_: None, seed=False, auto_simulate=False)
        result = runtime.importData("text,user\n你好,茶友\n贵吗,新客")
        self.assertEqual(result["imported"], 2)
        # 仅解析预览不切换来源；回放/注入时才切换
        self.assertEqual(runtime.ingestSource, "simulation")
        self.assertEqual(runtime.ingestStats["import"], 2)
        tts_status = runtime.ttsControl("status")
        self.assertIn("backend", tts_status)
        status = runtime.statusIntegration()
        self.assertEqual(status["ingestStats"]["import"], 2)

    def test_import_products(self):
        runtime = ZhiboRuntime(emit=lambda *_: None, seed=False, auto_simulate=False)
        result = runtime.importProducts([
            {"id": "P-01", "name": "真实商品", "price": 199, "stock": 50, "floor": 169}
        ])
        self.assertEqual(result["count"], 1)
        self.assertEqual(runtime.products[0]["name"], "真实商品")


if __name__ == "__main__":
    unittest.main(verbosity=2)
