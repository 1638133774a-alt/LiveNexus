"""主播副驾：只读侧屏、FAQ 模板、影子模式对比与自动复盘。"""
from __future__ import annotations

import threading
from collections import Counter
from typing import Optional

from .util import clamp, now_ms, round_to, uid

# 低风险 FAQ 知识库（检索+模板，禁止自由生成）
FAQ_KB = {
    "冲泡": {
        "keywords": ["怎么泡", "冲泡", "水温", "多少度", "几泡", "耐泡"],
        "template": "这款建议 {temp} 冲泡，茶水比 {ratio}，可冲泡 {brews}。前两泡快出汤，后面逐泡延长。",
        "fields": [], "risk": "low",
        "constants": {"temp": "85°C 左右", "ratio": "3g / 150ml", "brews": "4-5 泡"},
    },
    "发货": {
        "keywords": ["发货", "什么时候发", "几天到", "快递", "物流", "包邮"],
        "template": "今天下单 {cutoff} 前安排发货，默认 {carrier}，一般 {eta} 送达，偏远地区顺延 1-2 天。",
        "fields": [], "risk": "low", "constants": {"cutoff": "18:00", "carrier": "顺丰/中通随机", "eta": "2-3 天"},
    },
    "运费": {
        "keywords": ["运费", "邮费", "包邮", "免邮"],
        "template": "本场商品 {ship}。满 {threshold} 元包邮，未满收取 {fee} 元运费。",
        "fields": [], "risk": "low", "constants": {"ship": "全国包邮（偏远除外）", "threshold": "99", "fee": "8"},
    },
    "退换": {
        "keywords": ["七天", "无理由", "退货", "退款", "换货", "能退吗"],
        "template": "支持七天无理由退换（拆封影响二次销售除外），质量问题来回运费我们承担，{channel} 申请即可。",
        "fields": [], "risk": "low", "constants": {"channel": "订单页申请售后"},
    },
    "检测报告": {
        "keywords": ["检测", "报告", "农残", "质检", "证书", "正规"],
        "template": "每批次都有第三方检测报告，{origin}，直播间可查看 {doc}。需要的话我让场控把报告编号发到公屏。",
        "fields": [], "risk": "low",
        "constants": {"doc": "农残/理化检测报告", "origin": "来自核心产区"},
    },
    "保存": {
        "keywords": ["保存", "存放", "保质期", "多久", "受潮"],
        "template": "密封、避光、防潮常温保存，开封后建议 {window} 内喝完，冷藏更佳（绿茶）。",
        "fields": [], "risk": "low", "constants": {"window": "3 个月"},
    },
}

# 敏感话题：必须转人工，禁止模板化/自由生成
SENSITIVE_TOPICS = [
    "功效", "治病", "降血糖", "降血压", "治疗", "根治", "药效",
    "假一赔", "开发票", "投诉", "315", "监管", "罚款", "假货", "赔偿",
]

# 阶段话术脚本（未来 30 秒建议）
STAGE_SCRIPTS = {
    "prep": ["开场先报今日主推与价格锚点", "用 1 句话讲清产区差异", "提醒关注与福袋时间"],
    "ready": ["确认库存与优惠券已就位", "铺垫价格锚点：原价 → 直播价", "引导新客先点关注"],
    "live": ["用真实库存收口：还剩 XX 份", "回到冲泡演示，建立专业信任", "把异议转成卖点：贵→每泡成本"],
    "paused": ["暂停逼单，切回内容演示", "回答高优先级异议", "等待场控信号"],
    "ended": ["感谢并预告下一场", "引导关注避免流失", "复盘数据已生成，查看下一场计划"],
}


class CopilotEngine:
    """副驾引擎：绑定一个房间（runtime），产出侧屏数据。"""

    def __init__(self, runtime, *, action_gateway=None, emit=None):
        self.runtime = runtime
        self.action_gateway = action_gateway
        self.emit = emit if callable(emit) else (lambda *_: None)
        self._lock = threading.RLock()
        self.suggestions = []       # 影子模式建议日志
        self.adoption_stats = {"shown": 0, "adopted": 0, "dismissed": 0}
        self.faq_hits = Counter()

    def retrieve_faq(self, question):
        """检索低风险 FAQ 模板；返回 None 表示需转人工。"""
        text = str(question or "")
        if any(topic in text for topic in SENSITIVE_TOPICS):
            return {"category": "sensitive", "needs_human": True,
                    "reason": "命中敏感话题，禁止模板化回复", "template": None}
        best, best_score = None, 0
        for category, entry in FAQ_KB.items():
            score = sum(1 for kw in entry["keywords"] if kw in text)
            if score > best_score:
                best, best_score = category, score
        if best is None or best_score == 0:
            return {"category": "unknown", "needs_human": True,
                    "reason": "未命中低风险 FAQ，建议转人工", "template": None}
        entry = FAQ_KB[best]
        self.faq_hits[best] += 1
        product = self._focus_product(text)
        values = dict(entry.get("constants") or {})
        for field in entry.get("fields", []):
            if product and field in (product.get("params") or {}):
                values[field] = product["params"][field]
        try:
            rendered = entry["template"].format(**values)
        except (KeyError, ValueError):
            rendered = entry["template"]
        return {
            "category": best, "risk": entry["risk"], "needs_human": False,
            "template": rendered, "productId": product.get("id") if product else None,
            "freeform": False, "source": "faq-template",
        }

    def _focus_product(self, text):
        products = self.runtime.products
        for product in products:
            if product.get("name") in text or any(
                tag in text for tag in (product.get("tags") or [])[:2]
            ):
                return product
        plan = self.runtime.session.get("plan") or {}
        hero_id = plan.get("heroId")
        return next((p for p in products if p.get("id") == hero_id), products[0] if products else None)

    def sidecar(self):
        """生成主播侧屏数据（只读，不产生写动作）。"""
        runtime = self.runtime
        session = runtime.session
        stage = session.get("stage", "prep")
        plan = session.get("plan") or {}
        product = self._focus_product("")
        recent = session.get("danmaku", [])[-30:]

        # 异议聚类
        objections = Counter()
        for item in recent:
            text = item.get("text", "")
            if any(kw in text for kw in ["贵", "便宜", "值吗", "价格"]):
                objections["价格异议"] += 1
            if any(kw in text for kw in ["真的", "假", "检测", "农残"]):
                objections["信任质疑"] += 1
            if any(kw in text for kw in ["怎么泡", "多少度", "冲泡", "保存"]):
                objections["产品疑问"] += 1
            if any(kw in text for kw in ["发货", "运费", "快递", "退"]):
                objections["物流售后"] += 1

        # 违规风险扫描：复用 Guardrails
        risk_lines = []
        for item in recent[-8:]:
            inspection = runtime.guardrails.inspect_script(item.get("text", ""), product)
            violations = inspection.get("violations") or []
            if violations:
                risk_lines.append({
                    "text": item.get("text", "")[:40],
                    "reasons": [v.get("message") for v in violations][:2],
                })

        # 价格锚点
        price_anchor = {}
        if product:
            price = product.get("price")
            floor = product.get("floor")
            params = product.get("params") or {}
            brew_line = str(params.get("冲泡", ""))
            import re
            nums = re.findall(r"(\d+(?:\.\d+)?)\s*g", brew_line, flags=re.I)
            per_cup = None
            if nums and price:
                grams = float(nums[0])
                cups = 5  # 默认耐泡次数
                per_cup = round_to(float(price) / (grams * cups) * 3, 1)  # 每 3g 一泡
            price_anchor = {
                "productId": product.get("id"),
                "name": product.get("name"),
                "listPrice": price,
                "floorPrice": floor,
                "livePrice": price,
                "perBrew": per_cup,
                "margin": round_to((product.get("price", 0) - product.get("cost", 0)) / max(product.get("price", 1), 1), 3),
                "note": f"守住底价 ¥{floor}，不可低于此价；用每泡成本化解价格异议",
            }

        # 话术风格（Bandit 推荐）
        context = "讲解" if stage == "live" else "引流"
        try:
            style = runtime.bandit.choose(context)["arm"]
        except Exception:
            style = "专业型"

        card = {
            "id": uid("SIDE"),
            "roomId": runtime.room_id,
            "tenantId": runtime.tenant_id,
            "platform": runtime.platform,
            "stage": stage,
            "at": now_ms(),
            "next30s": STAGE_SCRIPTS.get(stage, STAGE_SCRIPTS["live"])[:3],
            "priceAnchor": price_anchor,
            "inventory": {"productId": product.get("id") if product else None,
                          "stock": product.get("stock") if product else 0,
                          "source": "product-catalog"},
            "objections": [{"label": k, "count": v} for k, v in objections.most_common(4)],
            "riskLines": risk_lines[:4],
            "style": style,
            "facts": {
                "origin": product.get("origin") if product else None,
                "params": product.get("params") if product else {},
                "story": (product.get("story") if product else "")[:60],
                "source": "product-catalog / 事实参数交给 AI",
            },
            "humanNote": "口感、故事与情绪留给真人；AI 只负责记忆、计算与提醒",
            "readOnly": True,
        }
        # 影子模式：记录一次建议展示
        with self._lock:
            self.adoption_stats["shown"] += 1
            self.suggestions.insert(0, {
                "id": card["id"], "type": "sidecar", "at": card["at"],
                "roomId": card["roomId"], "data": card,
                "adopted": None,
            })
            del self.suggestions[200:]
        self.emit("copilot.sidecar", card)
        return card

    def answer_with_action(self, question):
        """检索 FAQ；低风险走模板动作，敏感转人工工单。影子模式下只记录。"""
        faq = self.retrieve_faq(question)
        if faq["needs_human"]:
            if self.action_gateway:
                receipt = self.action_gateway.invoke(
                    "ticket.escalate",
                    {"question": question, "reason": faq["reason"], "priority": "high"},
                    room_id=self.runtime.room_id, tenant_id=self.runtime.tenant_id,
                    platform=self.runtime.platform, actor="copilot",
                )
                return {"faq": faq, "action": "ticket.escalate", "receipt": receipt}
            return {"faq": faq, "action": "ticket.escalate", "receipt": None}
        if self.action_gateway:
            receipt = self.action_gateway.invoke(
                "faq.auto_reply",
                {"question": question, "template": faq["template"]},
                room_id=self.runtime.room_id, tenant_id=self.runtime.tenant_id,
                platform=self.runtime.platform, actor="copilot",
            )
            return {"faq": faq, "action": "faq.auto_reply", "receipt": receipt}
        return {"faq": faq, "action": "faq.auto_reply", "receipt": None}

    def record_adoption(self, suggestion_id, *, adopted, human_action=None, note="", latency_ms=None):
        """记录人工对 AI 建议的判断（采纳/否决），用于影子模式对比。"""
        with self._lock:
            for suggestion in self.suggestions:
                if suggestion["id"] == suggestion_id:
                    suggestion["adopted"] = bool(adopted)
                    suggestion["humanAction"] = human_action
                    suggestion["note"] = note
                    suggestion["humanLatencyMs"] = latency_ms
                    self.adoption_stats["adopted" if adopted else "dismissed"] += 1
                    break
        if self.action_gateway:
            self.action_gateway.record_human_decision(
                suggestion_id, adopted=adopted,
                human_action=human_action, note=note, latency_ms=latency_ms,
            )
        return {"ok": True, "suggestionId": suggestion_id, "adopted": bool(adopted)}

    def shadow_report(self, limit=100):
        """影子模式对比报告：AI 建议采纳率、动作层对比与响应时延。"""
        with self._lock:
            rows = self.suggestions[:limit]
            stats = dict(self.adoption_stats)
        decided = [r for r in rows if r.get("adopted") is not None]
        action_compare = self.action_gateway.shadow_compare(limit) if self.action_gateway else {}
        return {
            "sidecar": {
                "shown": stats["shown"], "adopted": stats["adopted"],
                "dismissed": stats["dismissed"],
                "adoptionRate": round_to(stats["adopted"] / len(decided), 4) if decided else None,
                "decided": len(decided),
            },
            "actions": action_compare,
            "faqHits": dict(self.faq_hits),
            "note": "影子模式：AI 建议只记录不执行；采集合法数据后再评估是否放开受控写入",
        }

    def next_show_plan(self):
        """基于本场数据生成下一场排期/脚本/货盘（复用观澜复盘骨架）。"""
        runtime = self.runtime
        review = runtime.latestReview or {}
        metrics = runtime.session.get("metrics") or {}
        objections = Counter()
        for item in runtime.session.get("danmaku", []):
            text = item.get("text", "")
            if "贵" in text or "价格" in text:
                objections["价格"] += 1
            if "冲泡" in text or "怎么泡" in text:
                objections["冲泡"] += 1
        # 货盘：延续主推 + 高毛利承接
        products = sorted(runtime.products, key=lambda p: p.get("score", 0), reverse=True)[:3]
        plan = {
            "id": uid("PLAN"),
            "generatedAt": now_ms(),
            "roomId": runtime.room_id,
            "schedule": {"suggestedSlot": "周五 20:00", "durationMin": 90,
                         "basis": "按本场停留与转化高峰时段推断"},
            "script": [
                "开场：产区与检测报告建立信任（事实交给 AI 卡）",
                "中段：冲泡演示 + 每泡成本化解价格异议",
                "收口：真实库存 + 限时权益，守住底价",
            ],
            "assortment": [
                {"id": p["id"], "name": p["name"], "price": p["price"],
                 "role": "主推" if i == 0 else ("利润承接" if i == 1 else "引流")}
                for i, p in enumerate(products)
            ],
            "improvements": [
                f"价格异议出现 {objections.get('价格', 0)} 次：下场前置每泡成本话术卡",
                f"冲泡疑问 {objections.get('冲泡', 0)} 次：开场即演示冲泡，减少重复解释",
            ],
            "causalLesson": (review.get("lessons") or [])[:2],
            "metricsSnapshot": {"gmv": metrics.get("gmv"), "cvr": metrics.get("cvr"),
                                "sentiment": metrics.get("sentiment")},
        }
        return plan

    def snapshot(self):
        return {
            "mode": "shadow",
            "suggestions": len(self.suggestions),
            "adoptionStats": dict(self.adoption_stats),
            "faqHits": dict(self.faq_hits),
            "sidecarReady": True,
        }


__all__ = ["CopilotEngine", "FAQ_KB", "SENSITIVE_TOPICS"]
