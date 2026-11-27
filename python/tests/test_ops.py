from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from python.zhibo.orchestrator import ZhiboRuntime
from python.zhibo.webhook import parse_platform_event


class OperationsWorkbenchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db_path = str(Path(self.tmp.name) / "ops-test.db")
        self.rt = ZhiboRuntime({
            "autoSimulate": False, "seed": True, "db_path": db_path,
            "session": {"durationMin": 90, "targetGmv": 80000},
        })
        self.rt.prepare()
        self.ops = self.rt.ops

    def tearDown(self):
        self.ops.close()
        self.tmp.cleanup()

    def test_runbook_has_timeline_and_checklist(self):
        book = self.ops.runbook()
        self.assertEqual(len(book["checklist"]), 10)
        self.assertGreaterEqual(len(book["timeline"]), 3)
        self.assertIn("readiness", book)
        self.assertTrue(any(slot["products"] for slot in book["timeline"]))

    def test_checklist_toggle_persists(self):
        book = self.ops.runbook()
        item = book["checklist"][0]
        result = self.ops.toggle_check(item["id"], "done")
        self.assertTrue(result["ok"])
        again = self.ops.runbook()
        self.assertEqual(again["checklist"][0]["status"], "done")

    def test_comment_queue_assign_reply_resolve(self):
        comment = self.ops.add_comment(
            "这个茶有检测报告吗，我过敏体质能喝吗", user="小北",
            intent="product_question", priority="P0", suggested_reply="",
            risk="low",
        )
        self.assertIsNotNone(comment)
        self.assertEqual(comment["priority"], "P0")
        self.assertEqual(self.ops.comment_stats()["active"], 1)
        self.assertTrue(self.ops.assign_comment(comment["id"], "客服小周")["ok"])
        draft = self.ops.reply_draft(comment["id"])
        self.assertTrue(draft["ok"])
        self.assertTrue(draft["draft"])
        self.assertTrue(self.ops.resolve_comment(comment["id"], reply=draft["draft"])["ok"])
        self.assertEqual(self.ops.comment_stats()["active"], 0)

    def test_comment_deduplicates_within_window(self):
        first = self.ops.add_comment("什么时候发货", user="阿青", intent="product_question", priority="P1")
        second = self.ops.add_comment("什么时候发货", user="阿青", intent="product_question", priority="P1")
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["id"], second["id"])

    def test_product_csv_import_preserves_llm(self):
        self.rt.llm.api_key = "test-key"
        self.rt.llm.base_url = "https://example.invalid/v1"
        self.rt.llm.model = "test-model"
        csv_text = (
            "商品编号,商品名称,售价,成本,底价,库存,品类,标签,规格,产地,商品故事,参数\n"
            "P-901,测试红茶,168,95,145,36,红茶,蜜香|试饮装,50g,福建,测试商品,冲泡=90度 3g\n"
            "P-902,测试茶器,238,120,199,8,茶器,手作|礼盒,1套,景德镇,测试故事,材质=白瓷\n"
        )
        result = self.ops.import_products_csv(csv_text)
        self.assertTrue(result["ok"])
        self.assertEqual(result["products"], 2)
        self.assertEqual(self.rt.llm.api_key, "test-key")
        self.assertEqual(self.rt.llm.model, "test-model")
        self.assertEqual(self.rt.products[0]["id"], "P-901")
        self.assertIn("product:P-901", self.rt.rag.documents)
        self.assertNotIn("product:P-01", self.rt.rag.documents)

    def test_commerce_events_update_metrics_and_stock(self):
        self.ops.set_data_mode("live", reset=True)
        before = next(p for p in self.rt.products if p["id"] == "P-01")["stock"]
        result = self.ops.record_commerce_event("order", {
            "orderId": "O-1001", "productId": "P-01", "quantity": 2, "amount": 598,
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["commerce"]["orders"], 1)
        self.assertEqual(result["commerce"]["itemsSold"], 2)
        self.assertAlmostEqual(result["commerce"]["gmv"], 598.0, places=2)
        replay = self.ops.record_commerce_event("order", {
            "orderId": "O-1001", "productId": "P-01", "quantity": 2, "amount": 598,
        })
        self.assertTrue(replay["duplicate"])
        self.assertAlmostEqual(replay["commerce"]["gmv"], 598.0, places=2)
        self.assertEqual(replay["commerce"]["orders"], 1)
        self.assertEqual(next(p for p in self.rt.products if p["id"] == "P-01")["stock"], before - 2)
        refund = self.ops.record_commerce_event("refund", {
            "productId": "P-01", "amount": 100,
        })
        self.assertAlmostEqual(refund["commerce"]["gmv"], 498.0, places=2)
        self.assertEqual(refund["commerce"]["refunds"], 1)

    def test_live_mode_does_not_seed_simulated_viewers_or_orders(self):
        self.ops.set_data_mode("live", reset=True)
        self.rt.startLive()
        self.assertEqual(self.rt.session["metrics"]["viewers"], 0)
        result = self.rt.ingestDanmaku("这个怎么买，我想下单", user="live-user", simulated=False)
        self.assertTrue(result.result(timeout=5))
        self.assertEqual(self.rt.session["metrics"]["orders"], 0)
        self.assertEqual(self.rt.session["metrics"]["gmv"], 0)

    def test_handover_and_export(self):
        self.ops.add_comment("这个价格太贵了", user="路人甲", intent="price_objection", priority="P1")
        handover = self.ops.create_handover(note="下一班重点盯库存", shift="晚班", by="tester")
        self.assertTrue(handover["ok"])
        self.assertIn("下一班重点盯库存", handover["markdown"])
        self.assertIn("待处理评论", handover["markdown"])
        result = self.ops.export("runbook", "md")
        self.assertIn("# 直播执行单", result["content"])
        comments = self.ops.export("comments", "csv")
        self.assertIn("这个价格太贵了", comments["content"])
        archive = self.ops.archive_session()
        self.assertTrue(archive["ok"])
        self.assertEqual(len(self.ops.list_archives()), 1)

    def test_webhook_order_payload_is_commerce_event(self):
        event = parse_platform_event({
            "event": "WebcastOrderMessage",
            "data": {"orderId": "O-1", "productId": "P-01", "quantity": 1,
                     "payAmount": 299, "userId": "u-1"},
        })
        self.assertEqual(event["kind"], "order")
        self.assertEqual(event["payload"]["productId"], "P-01")
        self.assertEqual(event["payload"]["amount"], 299)


if __name__ == "__main__":
    unittest.main()
