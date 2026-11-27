"""平台动作工具层：写动作的幂等键、回执、审批闸门与影子模式。"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from typing import Callable, Dict, Optional

from .mcp import MCPRegistry, ToolError
from .util import now_ms, uid

APPROVAL_TTL_MS = 30 * 60 * 1000


def _canonical_payload(action, payload, *, room_id=None, tenant_id=None):
    core = {k: v for k, v in dict(payload or {}).items()
            if k not in ("approvalId", "idempotencyKey", "idempotency_key", "nonce", "at")}
    return json.dumps(
        {"action": action, "roomId": room_id or "", "tenantId": tenant_id or "", "payload": core},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    )


def _payload_hash(action, payload, *, room_id=None, tenant_id=None):
    return hashlib.sha256(_canonical_payload(action, payload, room_id=room_id, tenant_id=tenant_id)
                          .encode("utf-8")).hexdigest()[:32]

# 动作风险分级：与 MCPRegistry.riskLevel 对齐
WRITE_ACTIONS = {
    "faq.auto_reply": {"risk": "low", "approval": False, "dual": False,
                       "desc": "低风险 FAQ 模板自动回复（冲泡/发货/运费/退换/检测报告）"},
    "ticket.escalate": {"risk": "low", "approval": False, "dual": False,
                        "desc": "敏感问题转人工工单"},
    "inventory.sync": {"risk": "medium", "approval": True, "dual": False,
                       "desc": "从平台/ERP 同步库存（以平台为准）"},
    "coupon.issue": {"risk": "high", "approval": True, "dual": False,
                     "desc": "发放优惠券（价格底线 + 预算上限 + 审批）"},
    "pricing.change": {"risk": "critical", "approval": True, "dual": True,
                       "desc": "修改价格（红线，双人审批）"},
    "product.publish": {"risk": "high", "approval": True, "dual": True,
                        "desc": "发布/上下架商品（双人审批）"},
}


def _stable_key(*parts) -> str:
    raw = "|".join(str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class ActionReceipt:
    """动作回执：一次执行的不可变结果记录。"""

    def __init__(self, action=None, key=None, status=None, *, result=None, mode="execute",
                 room_id=None, tenant_id=None, platform=None, approver=None, error=None):
        self.id = uid("RCP")
        self.action = action
        self.idempotency_key = key
        self.status = status           # executed / shadowed / rejected / duplicate / failed
        self.result = result
        self.mode = mode               # execute / shadow
        self.room_id = room_id
        self.tenant_id = tenant_id
        self.platform = platform
        self.approver = approver
        self.error = error
        self.at = now_ms()

    def to_dict(self):
        return {
            "id": self.id, "action": self.action,
            "idempotencyKey": self.idempotency_key, "status": self.status,
            "result": self.result, "mode": self.mode,
            "roomId": self.room_id, "tenantId": self.tenant_id, "platform": self.platform,
            "approver": self.approver, "error": self.error, "at": self.at,
        }


class ApprovalQueue:
    """审批队列：支持双人审批与影子模式。"""

    def __init__(self, *, emit=None):
        self._lock = threading.RLock()
        self.emit = emit if callable(emit) else (lambda *_: None)
        self.items = {}  # approvalId -> item
        self.history = []

    def create(self, *, action, payload, risk, dual=False, room_id=None,
               tenant_id=None, platform=None, reason="", nonce=None,
               expires_in_ms=APPROVAL_TTL_MS):
        approval_id = uid("APR")
        item = {
            "id": approval_id, "action": action, "payload": dict(payload or {}),
            "payloadHash": _payload_hash(action, payload, room_id=room_id, tenant_id=tenant_id),
            "risk": risk, "dualRequired": bool(dual),
            "approvals": [], "status": "pending", "roomId": room_id,
            "tenantId": tenant_id, "platform": platform,
            "reason": reason, "createdAt": now_ms(),
            "expiresAt": now_ms() + int(expires_in_ms or APPROVAL_TTL_MS),
            "usedAt": None, "usedBy": "", "nonce": nonce or uid("NON"),
        }
        with self._lock:
            self.items[approval_id] = item
        self.emit("approval.created", dict(item))
        return item

    def approve(self, approval_id, *, approver="operator", note=""):
        with self._lock:
            item = self.items.get(approval_id)
            if not item:
                raise ToolError(f"审批单不存在：{approval_id}")
            if item.get("usedAt"):
                return dict(item)
            if item.get("expiresAt") and now_ms() > item["expiresAt"]:
                item["status"] = "expired"
                return dict(item)
            if item["status"] not in ("pending", "partial"):
                return dict(item)  # approved / rejected 不可再改
            if approver in item["approvals"]:
                return dict(item)  # 同一人不可重复审批
            item["approvals"].append(approver)
            needed = 2 if item.get("dualRequired") else 1
            if len(item["approvals"]) >= needed:
                item["status"] = "approved"
                item["approvedAt"] = now_ms()
            else:
                item["status"] = "partial"
            result = dict(item)
        self.emit("approval.updated", result)
        return result

    def reject(self, approval_id, *, approver="operator", note=""):
        with self._lock:
            item = self.items.get(approval_id)
            if not item:
                raise ToolError(f"审批单不存在：{approval_id}")
            item["status"] = "rejected"
            item["rejectNote"] = note
            item["rejectedBy"] = approver
            result = dict(item)
        self.emit("approval.updated", result)
        return result

    def get(self, approval_id):
        with self._lock:
            item = self.items.get(approval_id)
            return dict(item) if item else None

    def is_approved(self, approval_id):
        item = self.get(approval_id)
        return bool(item and item["status"] == "approved" and not item.get("usedAt")
                    and not (item.get("expiresAt") and now_ms() > item["expiresAt"]))

    def consume(self, approval_id, *, action, payload, room_id=None, tenant_id=None) -> bool:
        """原子消费审批：动作、房间、租户、载荷哈希、双人、时效全部匹配才放行。"""
        with self._lock:
            item = self.items.get(approval_id)
            if not item:
                return False
            if item.get("usedAt"):
                return False
            if item.get("expiresAt") and now_ms() > item["expiresAt"]:
                item["status"] = "expired"
                return False
            if item["status"] != "approved":
                return False
            if str(item.get("action")) != str(action):
                return False
            if room_id and item.get("roomId") and str(item["roomId"]) != str(room_id):
                return False
            if tenant_id and item.get("tenantId") and str(item["tenantId"]) != str(tenant_id):
                return False
            expected_hash = _payload_hash(action, payload, room_id=room_id or item.get("roomId"),
                                          tenant_id=tenant_id or item.get("tenantId"))
            if item.get("payloadHash") != expected_hash:
                return False
            needed = 2 if item.get("dualRequired") else 1
            if len(item.get("approvals") or []) < needed:
                return False
            item["usedAt"] = now_ms()
            item["usedBy"] = ",".join(item.get("approvals") or [])
            item["status"] = "consumed"
            result = dict(item)
        self.emit("approval.consumed", result)
        return True

    def is_usable(self, approval_id, *, action, payload, room_id=None, tenant_id=None) -> bool:
        item = self.get(approval_id)
        if not item or item.get("usedAt") or item["status"] != "approved":
            return False
        if item.get("expiresAt") and now_ms() > item["expiresAt"]:
            return False
        if str(item.get("action")) != str(action):
            return False
        if room_id and item.get("roomId") and str(item["roomId"]) != str(room_id):
            return False
        if tenant_id and item.get("tenantId") and str(item["tenantId"]) != str(tenant_id):
            return False
        return item.get("payloadHash") == _payload_hash(
            action, payload, room_id=room_id or item.get("roomId"),
            tenant_id=tenant_id or item.get("tenantId"),
        )

    def list(self, *, room_id=None, status=None, limit=50):
        with self._lock:
            rows = [dict(i) for i in self.items.values()]
        if room_id:
            rows = [i for i in rows if i.get("roomId") == room_id]
        if status:
            rows = [i for i in rows if i.get("status") == status]
        return sorted(rows, key=lambda r: r["createdAt"], reverse=True)[:limit]

    def snapshot(self):
        rows = self.list(limit=200)
        return {
            "total": len(rows),
            "pending": len([r for r in rows if r["status"] == "pending"]),
            "partial": len([r for r in rows if r["status"] == "partial"]),
            "approved": len([r for r in rows if r["status"] == "approved"]),
            "rejected": len([r for r in rows if r["status"] == "rejected"]),
            "items": rows[:20],
        }


class ActionGateway:
    """动作治理网关：幂等、回执、影子模式与审批闸门。"""

    def __init__(self, *, registry: MCPRegistry, approvals: ApprovalQueue,
                 mode="shadow", emit=None, budget_cap=None, price_floor_map=None,
                 allow_auto_approve=None):
        self.registry = registry
        self.approvals = approvals
        self.mode = str(mode or "shadow")  # shadow / execute
        self.emit = emit if callable(emit) else (lambda *_: None)
        self.budget_cap = 5000.0 if budget_cap is None else float(budget_cap)
        self.price_floor_map = price_floor_map or {}
        self._lock = threading.RLock()
        self._receipts: Dict[str, ActionReceipt] = {}
        self._key_index: Dict[str, str] = {}  # idempotency_key -> receipt id
        self._spend = 0.0
        self._shadow_log = []
        if allow_auto_approve is None:
            allow_auto_approve = bool(os.environ.get("ZHIBO_TEST_MODE")
                                      or os.environ.get("PYTEST_CURRENT_TEST"))
        self.allow_auto_approve = bool(allow_auto_approve)

    def set_mode(self, mode):
        self.mode = "execute" if str(mode) == "execute" else "shadow"
        return self.mode

    def _make_key(self, action, payload, *, room_id, tenant_id):
        explicit = payload.get("idempotencyKey") or payload.get("idempotency_key")
        if explicit:
            return str(explicit)
        core = {k: v for k, v in payload.items()
                if k not in ("idempotencyKey", "idempotency_key", "approvalId", "nonce", "at")}
        return _stable_key(tenant_id, room_id, action, core)

    def _check_budget(self, action, payload):
        if self.budget_cap is None:
            return True, ""
        amount = float(payload.get("amount", 0) or 0)
        qty = float(payload.get("quantity", 1) or 1)
        cost = amount * qty if action in ("coupon.issue",) else amount
        if self._spend + cost > float(self.budget_cap):
            return False, f"预算超限：已用 ¥{self._spend:.0f} + 本次 ¥{cost:.0f} > 上限 ¥{float(self.budget_cap):.0f}"
        return True, ""

    def _check_price_floor(self, action, payload):
        if action != "pricing.change":
            return True, ""
        pid = str(payload.get("productId", ""))
        price = float(payload.get("price", 0) or 0)
        floor = self.price_floor_map.get(pid)
        if floor is not None and price < float(floor):
            return False, f"价格红线：¥{price} 低于 {pid} 底价 ¥{floor}"
        return True, ""

    def invoke(self, action, payload=None, *, room_id=None, tenant_id=None,
               platform=None, actor="ai", auto_approve=False):
        """统一动作执行入口。"""
        payload = dict(payload or {})
        key = self._make_key(action, payload, room_id=room_id or "", tenant_id=tenant_id or "")
        meta = WRITE_ACTIONS.get(action, {"risk": "low", "approval": False, "dual": False})

        with self._lock:
            # 1) 幂等：重复键直接返回首次回执
            if key in self._key_index:
                prior = self._receipts[self._key_index[key]]
                dup = ActionReceipt(
                    action=action, key=key, status="duplicate", result=prior.to_dict(),
                    mode=self.mode, room_id=room_id, tenant_id=tenant_id, platform=platform,
                )
                self.emit("action.duplicate", dup.to_dict())
                return dup.to_dict()

            # 2) 预算与价格红线
            ok, reason = self._check_budget(action, payload)
            if not ok:
                rcpt = ActionReceipt(action, key, "rejected", room_id=room_id,
                                     tenant_id=tenant_id, platform=platform, error=reason)
                self._store(key, rcpt)
                return rcpt.to_dict()
            ok, reason = self._check_price_floor(action, payload)
            if not ok:
                rcpt = ActionReceipt(action, key, "rejected", room_id=room_id,
                                     tenant_id=tenant_id, platform=platform, error=reason)
                self._store(key, rcpt)
                return rcpt.to_dict()

            # 3) 审批闸门：动作、房间、租户、参数哈希全部绑定，且只能消费一次
            approval_id = payload.get("approvalId")
            approval_record = None
            if meta["approval"] and not (auto_approve and self.allow_auto_approve):
                if not approval_id:
                    approval = self.approvals.create(
                        action=action, payload=payload, risk=meta["risk"], dual=meta["dual"],
                        room_id=room_id, tenant_id=tenant_id, platform=platform,
                        reason=f"{actor} 请求执行 {action}，需审批",
                    )
                    rcpt = ActionReceipt(
                        action, key, "pending_approval",
                        result={"approvalId": approval["id"], "dualRequired": meta["dual"],
                                "payload": payload, "actor": actor},
                        mode=self.mode, room_id=room_id, tenant_id=tenant_id,
                        platform=platform,
                    )
                    self._store(key, rcpt)
                    return rcpt.to_dict()
                if not self.approvals.consume(
                    approval_id, action=action, payload=payload,
                    room_id=room_id, tenant_id=tenant_id,
                ):
                    rcpt = ActionReceipt(
                        action, key, "rejected", room_id=room_id,
                        tenant_id=tenant_id, platform=platform,
                        error="审批无效：动作/参数/房间不匹配，已过期或已被使用",
                    )
                    self._store(key, rcpt)
                    self.emit("action.rejected", rcpt.to_dict())
                    return rcpt.to_dict()
                approval_record = self.approvals.get(approval_id)
            elif meta["approval"] and auto_approve:
                if not self.allow_auto_approve:
                    rcpt = ActionReceipt(
                        action, key, "rejected", room_id=room_id,
                        tenant_id=tenant_id, platform=platform,
                        error="自动放行仅限测试环境；生产环境必须走真实审批",
                    )
                    self._store(key, rcpt)
                    return rcpt.to_dict()
                approval_record = {"id": "AUTO", "approvals": ["auto-test"], "status": "approved"}

            # 4) 影子模式：只记录不执行，产出 shadowed 回执
            if self.mode == "shadow":
                shadow = {
                    "action": action, "payload": payload, "key": key,
                    "risk": meta["risk"], "actor": actor, "at": now_ms(),
                    "roomId": room_id, "tenantId": tenant_id, "platform": platform,
                    "wouldExecute": True, "humanDecision": None, "adopted": None,
                }
                self._shadow_log.insert(0, shadow)
                del self._shadow_log[500:]
                rcpt = ActionReceipt(
                    action, key, "shadowed", result=shadow, mode="shadow",
                    room_id=room_id, tenant_id=tenant_id, platform=platform,
                    approver=approval_id,
                )
                self._store(key, rcpt)
                self.emit("action.shadowed", rcpt.to_dict())
                return rcpt.to_dict()

            # 5) 真正执行：审批已在 ActionGateway 层完成，直接调 handler，
            #    避免 registry.call 重复校验 runtime 内部的旧审批字典。
            try:
                entry = self.registry.get(action)
                if entry is None:
                    raise ToolError(f"工具未注册：{action}")
                ctx = {"approvalId": approval_id, "silent": True,
                       "roomId": room_id, "tenantId": tenant_id,
                       "platform": platform, "spec": entry.spec}
                handler_result = entry.handler(payload, ctx)
                result = {"ok": True, "result": handler_result, "tool": action}
                if action in ("coupon.issue",):
                    self._spend += float(payload.get("amount", 0) or 0) * float(payload.get("quantity", 1) or 1)
                rcpt = ActionReceipt(
                    action, key, "executed", result=result, mode="execute",
                    room_id=room_id, tenant_id=tenant_id, platform=platform,
                    approver=approval_id,
                )
            except Exception as error:
                rcpt = ActionReceipt(
                    action, key, "failed", mode="execute", room_id=room_id,
                    tenant_id=tenant_id, platform=platform, error=str(error),
                )
            self._store(key, rcpt)
            self.emit("action.executed", rcpt.to_dict())
            return rcpt.to_dict()

    def _store(self, key, rcpt):
        self._receipts[rcpt.id] = rcpt
        self._key_index[key] = rcpt.id

    def execute_approved(self, approval_id):
        """审批通过后执行挂起的动作：释放原幂等键并以审批 ID 作为新键执行。"""
        pending = None
        with self._lock:
            for rcpt in self._receipts.values():
                if (rcpt.status == "pending_approval" and rcpt.result
                        and isinstance(rcpt.result, dict)
                        and rcpt.result.get("approvalId") == approval_id):
                    pending = rcpt
                    break
            if pending is None:
                return {"ok": False, "reason": "no_pending_action"}
            # 标记为执行中，防止重复调用 execute_approved 造成重复执行
            pending.status = "executing"
            # 释放挂起时占用的幂等键
            self._key_index.pop(pending.idempotency_key, None)
            payload = dict(pending.result.get("payload") or {})
            action = pending.action
            room_id, tenant_id, platform = pending.room_id, pending.tenant_id, pending.platform
        payload["approvalId"] = approval_id
        # 临时切到 execute 模式（保留原模式）
        original_mode = self.mode
        self.mode = "execute"
        try:
            result = self.invoke(
                action, payload, room_id=room_id, tenant_id=tenant_id,
                platform=platform, actor="human-approved", auto_approve=False,
            )
            pending.status = "executed" if result.get("status") == "executed" else result.get("status")
            pending.result = {**(pending.result or {}), "execution": result}
            return result
        except Exception as error:
            pending.status = "failed"
            pending.error = str(error)
            return {"ok": False, "status": "failed", "error": str(error)}
        finally:
            self.mode = original_mode

    def record_human_decision(self, receipt_id, *, adopted, human_action=None, note="", latency_ms=None):
        """记录人工判断，用于影子模式对比（AI 建议 vs 人工决策）。"""
        rcpt = self._receipts.get(receipt_id)
        if not rcpt:
            return None
        for shadow in self._shadow_log:
            if shadow.get("key") == rcpt.idempotency_key:
                shadow["humanDecision"] = human_action or ("adopt" if adopted else "reject")
                shadow["adopted"] = bool(adopted)
                shadow["note"] = note
                shadow["humanLatencyMs"] = latency_ms
                break
        return {"ok": True, "receiptId": receipt_id, "adopted": bool(adopted)}

    def shadow_compare(self, limit=100):
        """影子模式对比统计：采纳率、按动作分布、响应时延。"""
        rows = self._shadow_log[:limit]
        decided = [r for r in rows if r.get("adopted") is not None]
        adopted = [r for r in decided if r.get("adopted")]
        by_action = {}
        for r in rows:
            a = r.get("action", "unknown")
            by_action.setdefault(a, {"total": 0, "decided": 0, "adopted": 0})
            by_action[a]["total"] += 1
            if r.get("adopted") is not None:
                by_action[a]["decided"] += 1
                if r.get("adopted"):
                    by_action[a]["adopted"] += 1
        latencies = [r["humanLatencyMs"] for r in decided if r.get("humanLatencyMs") is not None]
        return {
            "shadowCount": len(rows),
            "decidedCount": len(decided),
            "adoptedCount": len(adopted),
            "adoptionRate": round(len(adopted) / len(decided), 4) if decided else None,
            "avgHumanLatencyMs": round(sum(latencies) / len(latencies), 1) if latencies else None,
            "byAction": by_action,
            "rows": rows[:20],
        }

    def get_receipt(self, receipt_id=None, *, idempotency_key=None):
        if receipt_id:
            rcpt = self._receipts.get(receipt_id)
            return rcpt.to_dict() if rcpt else None
        if idempotency_key:
            rid = self._key_index.get(idempotency_key)
            return self._receipts[rid].to_dict() if rid else None
        return None

    def snapshot(self):
        with self._lock:
            statuses = {}
            for rcpt in self._receipts.values():
                statuses[rcpt.status] = statuses.get(rcpt.status, 0) + 1
            return {
                "mode": self.mode,
                "receipts": len(self._receipts),
                "statuses": statuses,
                "spend": round(self._spend, 2),
                "budgetCap": self.budget_cap,
                "shadow": self.shadow_compare(),
                "actions": sorted(WRITE_ACTIONS.keys()),
            }


def register_platform_actions(registry: MCPRegistry, runtime, *, faq_kb=None):
    """把新增的平台动作工具注册进 MCPRegistry（复用现有 riskLevel/审批闸门）。"""
    products = runtime.products

    def _find(product_id):
        return next((p for p in products if str(p.get("id")) == str(product_id)), None)

    def faq_reply(args=None, ctx=None):
        args = args or {}
        question = str(args.get("question", ""))
        hits = (faq_kb or {}).get("hits") or []
        return {
            "ok": True, "question": question,
            "template": hits[0] if hits else "该问题建议使用标准话术卡，转人工复核后再发送。",
            "source": "faq-template", "freeform": False,
            "roomId": ctx.get("roomId") if ctx else None,
        }

    def ticket_escalate(args=None, ctx=None):
        args = args or {}
        ticket = {
            "id": uid("TKT"), "question": str(args.get("question", "")),
            "reason": str(args.get("reason", "敏感问题转人工")),
            "priority": str(args.get("priority", "high")),
            "roomId": ctx.get("roomId") if ctx else None,
            "createdAt": now_ms(), "status": "open",
        }
        runtime.humanQueue.insert(0, ticket)
        del runtime.humanQueue[50:]
        return ticket

    def inventory_sync(args=None, ctx=None):
        args = args or {}
        product_id = args.get("productId")
        product = _find(product_id)
        new_stock = args.get("stock", product.get("stock") if product else 0)
        if product is not None:
            product["stock"] = new_stock
        return {
            "ok": True, "productId": product_id, "stock": new_stock,
            "source": str(args.get("source", "platform")),
            "synchronizedAt": now_ms(),
        }

    def product_publish(args=None, ctx=None):
        args = args or {}
        return {
            "ok": True, "productId": args.get("productId"),
            "action": str(args.get("action", "publish")),
            "platform": str(args.get("platform", ctx.get("platform", "simulation") if ctx else "simulation")),
            "publishedAt": now_ms(), "simulation": True,
        }

    def schema(props, required=None):
        return {"type": "object", "properties": props, "required": required or []}

    specs = [
        ("faq.auto_reply", "低风险 FAQ 模板自动回复", "客服", "low", faq_reply,
         schema({"question": {"type": "string", "description": "用户问题"}}, ["question"]), False),
        ("ticket.escalate", "敏感问题转人工工单", "客服", "low", ticket_escalate,
         schema({"question": {"type": "string"}, "reason": {"type": "string"}, "priority": {"type": "string"}}, ["question"]), False),
        ("inventory.sync", "从平台/ERP 同步库存", "商品", "medium", inventory_sync,
         schema({"productId": {"type": "string"}, "stock": {"type": "number"}, "source": {"type": "string"}}, ["productId", "stock"]), True),
        ("product.publish", "发布/上下架商品（双人审批）", "商品", "high", product_publish,
         schema({"productId": {"type": "string"}, "action": {"type": "string"}, "platform": {"type": "string"}}, ["productId"]), True),
    ]
    for name, desc, category, risk, handler, parameters, requires_approval in specs:
        if registry.get(name):
            continue
        registry.register(
            {
                "name": name, "description": desc, "category": category,
                "riskLevel": risk, "source": "platform-action",
                "requiresApproval": requires_approval, "parameters": parameters,
            },
            handler,
        )
    return registry


__all__ = [
    "ActionGateway", "ApprovalQueue", "ActionReceipt", "WRITE_ACTIONS",
    "register_platform_actions",
]
