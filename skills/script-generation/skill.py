"""话术生成技能：调用统一工具层，保证与主流程使用同一套护栏和模型路由。"""


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    products = list(getattr(runtime, "products", []) or [])
    product_id = args.get("productId")
    if not product_id and products:
        product_id = products[0].get("id")

    payload = {
        "intent": args.get("intent") or "product_question",
        "productId": product_id,
        "style": args.get("style") or "",
        "stage": args.get("stage") or "讲解",
        "reason": args.get("reason") or "",
    }
    result = runtime.callTool("script.compose", payload, {"traceId": args.get("traceId")})
    if isinstance(result, dict) and isinstance(result.get("result"), dict):
        result = result["result"]
    text = result.get("finalText") or result.get("text") or ""
    guard = result.get("guardrail") or {}

    return {
        "ok": True,
        "productId": result.get("productId") or product_id,
        "text": text,
        "rawText": result.get("text") or "",
        "emotion": result.get("emotion") or "warm",
        "gesture": result.get("gesture") or "自然看向镜头",
        "style": result.get("style") or payload["style"],
        "styleSource": result.get("styleSource") or "工具层",
        "guardrail": guard,
        "guardPass": bool(guard.get("pass", True)),
        "finalText": text,
        "note": "口播稿仍需主播或运营在开播前人工复核，尤其是价格、库存与检测表述",
    }
