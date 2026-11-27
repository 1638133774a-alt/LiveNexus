"""选品技能的可执行实现：只做确定性计算，不直接执行改价、发券等高风险动作。"""


def _margin(product):
    price = float(product.get("price") or 0)
    cost = float(product.get("cost") or 0)
    return (price - cost) / price if price else 0.0


def _inventory(product):
    inventory = product.get("inventory")
    if isinstance(inventory, dict):
        return int(inventory.get("available") or inventory.get("stock") or 0)
    return int(product.get("stock") or 0)


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    limit = int(args.get("limit") or 6)
    budget = float(args.get("budget") or 0)
    category = str(args.get("category") or "").strip()
    products = list(getattr(runtime, "products", []) or [])

    scored = []
    for product in products:
        if category and product.get("category") != category:
            continue
        price = float(product.get("price") or 0)
        if budget and price > budget:
            continue
        margin = _margin(product)
        demand = product.get("demand") or {}
        cvr = float(demand.get("cvr") or 0)
        search_index = float(demand.get("searchIndex") or 0)
        stock = _inventory(product)
        refund = float(demand.get("returnRate") or 0)
        composite = (
            0.35 * min(margin / 0.60, 1.0) * 100
            + 0.25 * min(search_index / 100.0, 1.0) * 100
            + 0.20 * min(cvr / 0.20, 1.0) * 100
            + 0.10 * min(stock / 120.0, 1.0) * 100
            + 0.10 * max(0.0, 1.0 - refund / 0.30) * 100
        )
        scored.append({
            "productId": product.get("id"), "name": product.get("name"),
            "category": product.get("category"), "price": price,
            "margin": round(margin, 4), "stock": stock,
            "refundRate": refund, "composite": round(composite, 2),
            "demand": demand,
        })

    scored.sort(key=lambda row: row["composite"], reverse=True)
    selected = scored[:limit]
    hero = next((row for row in selected if row["margin"] >= 0.35), selected[0] if selected else None)
    profit = next((row for row in selected if row["margin"] >= 0.45), None)
    entry = min(selected, key=lambda row: row["price"]) if selected else None

    risks = []
    for row in selected:
        if row["stock"] < 40:
            risks.append(f"{row['name']} 库存仅 {row['stock']}，建议限购或改预售")
        if row["refundRate"] >= 0.12:
            risks.append(f"{row['name']} 退款率 {row['refundRate']:.0%}，讲解需降低预期")
    if not risks:
        risks.append("当前货盘未发现硬性库存或退款风险，仍需开播前复核资质与价格")

    rationale = []
    if entry:
        rationale.append(f"引流款选 {entry['name']}，价格带最低，负责降低首单门槛")
    if hero:
        rationale.append(f"主推款选 {hero['name']}，综合分 {hero['composite']}，承接主流量")
    if profit:
        rationale.append(f"利润款选 {profit['name']}，毛利率 {profit['margin']:.0%}，负责抬客单")

    return {
        "ok": True,
        "goal": args.get("goal") or "",
        "hero": hero,
        "profit": profit,
        "entry": entry,
        "ranking": selected,
        "rationale": rationale,
        "riskNote": "；".join(risks),
        "dataNote": "选品结论基于演示商品池与模拟需求数据，生产环境需接入真实库存、退款与资质系统",
    }
