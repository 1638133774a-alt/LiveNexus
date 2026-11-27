"""流量诊断技能：四段漏斗的确定性判断，不依赖外部平台接口。"""


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    metrics = runtime.getMetrics() if hasattr(runtime, "getMetrics") else {}
    viewers = _num(metrics.get("viewers"))
    peak = _num(metrics.get("peakViewers"))
    cvr = _num(metrics.get("cvr"))
    aov = _num(metrics.get("aov"))
    interaction = _num(metrics.get("interactionRate"))

    evidence = {
        "viewers": viewers, "peakViewers": peak, "cvr": cvr,
        "aov": aov, "interactionRate": interaction,
    }
    stages = [
        {"stage": "进入", "value": viewers, "benchmark": 80, "ok": viewers >= 80,
         "hint": "在线人数偏低，优先检查开场钩子、封面与投流人群包"},
        {"stage": "互动", "value": interaction, "benchmark": 0.35, "ok": interaction >= 0.35,
         "hint": "互动率偏低，话术需要增加提问、选择与即时回应"},
        {"stage": "点击", "value": cvr, "benchmark": 0.03, "ok": cvr >= 0.03,
         "hint": "点击到成交偏弱，检查商品卡主图、价格锚点与信任证明"},
        {"stage": "客单", "value": aov, "benchmark": 200, "ok": aov >= 200,
         "hint": "客单价偏低，补一个中间价格带的利润款做对比"},
    ]
    failed = [row for row in stages if not row["ok"]]
    primary = failed[0] if failed else None

    actions = []
    if primary:
        actions.append({"owner": "场控" if primary["stage"] in ("进入", "互动") else "运营",
                        "action": primary["hint"], "metric": primary["stage"],
                        "expected": "下一场同一时段对比"})
    else:
        actions.append({"owner": "运营", "action": "四段漏斗均达标，转向复购与切片投放", "metric": "复购率"})

    return {
        "ok": True,
        "diagnosis": primary["stage"] + "环节是当前最大流失点" if primary else "四段漏斗未发现明显短板",
        "evidence": evidence,
        "stages": stages,
        "actions": actions,
        "window": args.get("window") or "当前场次累计",
        "dataLimits": "指标为演示仿真数据；真实诊断需接入曝光、进入、点击、成交四级埋点",
    }
