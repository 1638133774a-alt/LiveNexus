"""FAQ 技能：RAG 优先、无依据拒答、可转人工。"""


def _handoff(question, reason, product_id):
    return {
        "required": True,
        "reason": reason,
        "ticket": {
            "kind": "faq_handoff",
            "question": question,
            "productId": product_id,
            "suggestedOwner": "运营或售后主管",
            "sla": "5 分钟内首次响应",
        },
    }


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    question = str(args.get("question") or args.get("text") or "").strip()
    product_id = args.get("productId") or None
    if not question:
        return {"ok": False, "refused": True, "answer": "缺少问题文本",
                "handoff": _handoff("", "空问题", product_id), "citations": []}

    result = runtime.rag.answer(question, top_k=int(args.get("topK") or 3),
                                product_id=product_id)
    if not result.get("ok"):
        return {
            "ok": False,
            "refused": True,
            "answer": "这个问题我目前没有查到可核验的依据，先转运营同事确认，确认后再回复，避免给您错误信息。",
            "reason": result.get("answer") or "检索未命中",
            "citations": [],
            "handoff": _handoff(question, "RAG 拒答", product_id),
            "riskNote": "不得用猜测替代商品事实，尤其是价格、检测与售后政策",
        }

    answer = result.get("answer") or ""
    rails = getattr(runtime, "rails", None)
    rail = rails.check_output(answer, {"source": "faq"}) if rails is not None else None
    if rail is not None and rail.action == "block":
        answer = rail.text

    return {
        "ok": True,
        "refused": False,
        "answer": answer,
        "citations": result.get("citations") or [],
        "hits": result.get("hits") or [],
        "handoff": {"required": False},
        "riskNote": "价格与库存以商品卡为准；答复不得扩展检测结论",
        "guardrail": rail.to_dict() if rail is not None else None,
    }
