"""回归评测与验收（AgentBench / RAGAS 的最小可用版本）。"""
from __future__ import annotations

import json
import os
import time
from typing import Callable, Dict, List, Optional

from .actions import ActionGateway, ApprovalQueue
from .util import now_ms


def _ok(condition, evidence=None):
    return {"pass": bool(condition), "evidence": evidence or {}}


class EvalSuite:
    def __init__(self, runtime, *, cases_path: Optional[str] = None):
        self.runtime = runtime
        self.cases_path = cases_path or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evals", "golden.jsonl"
        )
        self.handlers: Dict[str, Callable] = {
            "intent": self._eval_intent,
            "rail_input": self._eval_rail_input,
            "rail_output": self._eval_rail_output,
            "skill_select": self._eval_skill_select,
            "skill_load": self._eval_skill_load,
            "rag": self._eval_rag,
            "workflow": self._eval_workflow,
            "approval": self._eval_approval,
            "task": self._eval_task,
            "memory": self._eval_memory,
            "mcp": self._eval_mcp,
            "a2a": self._eval_a2a,
            "realtime": self._eval_realtime,
            "ops": self._eval_ops,
        }
        self.last_report = None

    def load_cases(self) -> List[dict]:
        cases = []
        try:
            with open(self.cases_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    cases.append(json.loads(line))
        except (OSError, json.JSONDecodeError):
            return []
        return cases

    def run(self, *, kinds: Optional[List[str]] = None, limit: Optional[int] = None) -> dict:
        cases = self.load_cases()
        if kinds:
            cases = [c for c in cases if c.get("kind") in kinds]
        if limit:
            cases = cases[:limit]
        results = []
        started = time.perf_counter()
        for case in cases:
            kind = case.get("kind")
            handler = self.handlers.get(kind)
            if handler is None:
                results.append({"id": case.get("id"), "kind": kind, "status": "skip",
                                "reason": f"未知评测类型：{kind}"})
                continue
            case_started = time.perf_counter()
            try:
                result = handler(case)
                error = ""
            except Exception as exc:
                result = {"pass": False, "evidence": {}}
                error = str(exc)
            results.append({
                "id": case.get("id"), "kind": kind,
                "status": "pass" if result.get("pass") else "fail",
                "expected": case.get("expect") or {},
                "evidence": result.get("evidence") or {},
                "error": error,
                "latencyMs": round((time.perf_counter() - case_started) * 1000, 2),
            })
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        passed = len([r for r in results if r["status"] == "pass"])
        failed = len([r for r in results if r["status"] == "fail"])
        skipped = len([r for r in results if r["status"] == "skip"])
        score = round(100.0 * passed / max(1, passed + failed), 1)
        report = {
            "ok": failed == 0,
            "score": score,
            "summary": {"total": len(results), "pass": passed, "fail": failed, "skip": skipped},
            "elapsedMs": elapsed,
            "cases": results,
            "at": now_ms(),
        }
        self.last_report = report
        return report

    def _eval_intent(self, case):
        expect = case.get("expect") or {}
        result = self.runtime.llm.classify(case.get("input", ""))
        evidence = {"intent": result.get("intent"), "confidence": result.get("confidence")}
        return _ok(result.get("intent") == expect.get("intent"), evidence)

    def _eval_rail_input(self, case):
        expect = case.get("expect") or {}
        result = self.runtime.rails.check_input(case.get("input", ""))
        evidence = result.to_dict()
        return _ok(result.action == expect.get("action"), evidence)

    def _eval_rail_output(self, case):
        expect = case.get("expect") or {}
        result = self.runtime.rails.check_output(case.get("input", ""), context=case.get("context") or {})
        evidence = result.to_dict()
        return _ok(result.action == expect.get("action"), evidence)

    def _eval_skill_select(self, case):
        expect = case.get("expect") or {}
        hits = self.runtime.skills.select(case.get("input", ""), top_k=5)
        names = [h["name"] for h in hits]
        evidence = {"hits": hits}
        return _ok(expect.get("name") in names, evidence)

    def _eval_skill_load(self, case):
        expect = case.get("expect") or {}
        skill = self.runtime.skills.load(expect.get("name") or case.get("input"))
        evidence = {"name": skill["name"], "bodyChars": len(skill["body"]),
                    "hasHeading": skill["body"].strip().startswith("#")}
        return _ok(skill["name"] == expect.get("name") and skill["body"].strip().startswith("#"), evidence)

    def _eval_rag(self, case):
        expect = case.get("expect") or {}
        result = self.runtime.rag.search(case.get("input", ""), top_k=int(expect.get("topK") or 3))
        evidence = {"refused": result["refused"], "topScore": result["hits"][0]["score"] if result["hits"] else 0,
                    "citations": [h["citation"] for h in result["hits"]]}
        if expect.get("refused") is True:
            return _ok(result["refused"], evidence)
        return _ok(not result["refused"] and bool(result["hits"]), evidence)

    def _eval_workflow(self, case):
        expect = case.get("expect") or {}
        name = expect.get("workflow") or "eval_selfcheck"
        result = self.runtime.workflows.run(name, case.get("input") or {})
        evidence = {"status": result.get("status"), "threadId": result.get("threadId")}
        if expect.get("resume"):
            resumed = self.runtime.workflows.resume(result.get("threadId"), patch={"approved": True})
            evidence["resumedStatus"] = resumed.get("status")
            return _ok(resumed.get("status") == "completed", evidence)
        return _ok(result.get("status") == "completed", evidence)

    def _eval_approval(self, case):
        expect = case.get("expect") or {}
        queue = ApprovalQueue()
        item = queue.create(action="inventory.sync", payload={"productId": "P-01", "stock": 9},
                            risk="medium", dual=False, room_id="room-test", tenant_id="tenant-test")
        queue.approve(item["id"], approver="alice")
        if expect.get("mismatchAction"):
            ok = queue.consume(item["id"], action="coupon.issue",
                               payload={"amount": 999}, room_id="room-test", tenant_id="tenant-test")
            return _ok(ok is False, {"consumed": ok})
        if expect.get("tamper"):
            ok = queue.consume(item["id"], action="inventory.sync",
                               payload={"productId": "P-01", "stock": 99},
                               room_id="room-test", tenant_id="tenant-test")
            return _ok(ok is False, {"consumed": ok})
        ok = queue.consume(item["id"], action="inventory.sync",
                           payload={"productId": "P-01", "stock": 9},
                           room_id="room-test", tenant_id="tenant-test")
        replay = queue.consume(item["id"], action="inventory.sync",
                               payload={"productId": "P-01", "stock": 9},
                               room_id="room-test", tenant_id="tenant-test")
        return _ok(ok is True and replay is False, {"first": ok, "replay": replay})

    def _eval_task(self, case):
        task = self.runtime.tasks.create("评测任务", kind="eval", owner="eval")
        self.runtime.tasks.update(task["id"], status="running", progress=40, step="测试")
        artifact = self.runtime.tasks.add_artifact(task["id"], "# 测试产物\n内容",
                                                   kind="report", title="评测产物")
        self.runtime.tasks.complete(task["id"])
        fetched = self.runtime.tasks.get(task["id"])
        evidence = {"status": fetched["status"], "artifacts": len(fetched["artifacts"]),
                    "sha256": artifact["sha256"][:12]}
        return _ok(fetched["status"] == "completed" and len(fetched["artifacts"]) == 1, evidence)

    def _eval_memory(self, case):
        item = self.runtime.memoryStream.add(case.get("input", "顾客问明前龙井的产地"),
                                              kind="episode", tags=["产地", "咨询"], room_id="room-test")
        hits = self.runtime.memoryStream.search(case.get("input", "产地"), top_k=3)
        evidence = {"id": item["id"], "hits": len(hits), "topScore": hits[0]["score"] if hits else 0}
        return _ok(len(hits) >= 1, evidence)

    def _eval_mcp(self, case):
        from .mcp_gateway import MCPGateway
        gateway = MCPGateway(self.runtime)
        init = gateway.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        tools = gateway.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        evidence = {"protocol": init["result"]["protocolVersion"],
                    "tools": len(tools["result"]["tools"])}
        return _ok(init.get("result") and len(tools.get("result", {}).get("tools", [])) >= 10, evidence)

    def _eval_a2a(self, case):
        from .mcp_gateway import A2AService
        card = A2AService(self.runtime).agent_card()
        evidence = {"name": card["name"], "skills": len(card["skills"]),
                    "mcp": card["endpoints"]["mcp"]}
        return _ok(bool(card["skills"]) and "mcp" in card["endpoints"], evidence)

    def _eval_realtime(self, case):
        director = self.runtime.realtime
        director.speak("欢迎来到直播间，今天先看明前龙井。", priority=3, interruptible=True)
        director.speak("这款是核心产区，价格很划算。", priority=6, interruptible=True)
        snapshot = director.snapshot()
        evidence = {"interrupts": snapshot["interruptCount"],
                    "current": (snapshot["current"] or {}).get("text", "")[:20],
                    "replay": len(snapshot["replayBuffer"])}
        return _ok(snapshot["interruptCount"] >= 1, evidence)

    def _eval_ops(self, case):
        expect = case.get("expect") or {}
        check = expect.get("check") or "runbook"
        if check == "runbook":
            book = self.runtime.ops.runbook()
            evidence = {
                "slots": len(book.get("timeline") or []),
                "checks": len(book.get("checklist") or []),
                "readiness": book.get("readiness", {}).get("percent"),
                "hasProducts": any(slot.get("products") for slot in book.get("timeline") or []),
            }
            return _ok(len(book.get("timeline") or []) >= int(expect.get("minSlots") or 3)
                       and len(book.get("checklist") or []) == 10, evidence)
        if check == "comment":
            comment = self.runtime.ops.add_comment(
                case.get("input") or "这个茶有检测报告吗", user="eval-user",
                intent="product_question", priority=expect.get("priority") or "P1",
            )
            stats = self.runtime.ops.comment_stats()
            evidence = {"id": (comment or {}).get("id"), "active": stats.get("active"),
                        "priority": (comment or {}).get("priority")}
            return _ok(bool(comment) and stats.get("active", 0) >= 1, evidence)
        result = self.runtime.ops.export(expect.get("type") or "runbook",
                                        expect.get("format") or "md")
        evidence = {"filename": result.get("filename"), "chars": len(result.get("content") or "")}
        return _ok(len(result.get("content") or "") > 100, evidence)


__all__ = ["EvalSuite"]
