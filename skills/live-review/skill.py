"""复盘技能：把指标转成“下一场改什么”，并明确数据边界。"""


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    session = getattr(runtime, "session", {}) or {}
    metrics = session.get("metrics") or {}
    config = getattr(runtime, "config", {}) or {}
    target = _num((config.get("session") or {}).get("targetGmv"), 0.0)

    gmv = _num(metrics.get("gmv"))
    orders = _num(metrics.get("orders"))
    viewers = _num(metrics.get("viewers"))
    cvr = _num(metrics.get("cvr"))
    aov = _num(metrics.get("aov"))
    progress = (gmv / target) if target else 0.0

    findings = []
    actions = []
    if progress and progress < 0.6:
        findings.append(f"GMV 完成率 {progress:.0%}，低于目标 60%")
        actions.append({"owner": "场控", "action": "下一场前 15 分钟加一次引流款讲解，观察在线人数与首单转化", "metric": "首单转化率"})
    if cvr and cvr < 3.0:
        findings.append(f"转化率 {cvr:.2f}%，低于演示基线 3%")
        actions.append({"owner": "话术", "action": "把主推款的开场改成“先讲适用人群，再讲价格”，减少参数堆叠", "metric": "商品点击到成交率"})
    if aov and aov < 200:
        findings.append(f"客单价 ¥{aov:.0f}，价格带偏低")
        actions.append({"owner": "选品", "action": "增加一个 300 至 500 元价格带的利润款，做两档对比", "metric": "客单价"})
    if not findings:
        findings.append("本场核心指标未触发明显异常，重点转向复购与内容切片")
        actions.append({"owner": "运营", "action": "把本场三个高互动片段剪成 30 秒切片，下一场开播前投放", "metric": "自然流量进入率"})

    return {
        "ok": True,
        "headline": f"GMV ¥{gmv:.0f}，订单 {orders:.0f}，客单 ¥{aov:.0f}，在线峰值 {viewers:.0f}",
        "metrics": {"gmv": gmv, "orders": orders, "viewers": viewers, "cvr": cvr, "aov": aov, "targetGmv": target, "progress": round(progress, 4)},
        "findings": findings,
        "actions": actions[:3],
        "dataLimits": "指标为演示仿真数据；因果归因需至少 30 个可比样本，不能把上涨全部归功于单个动作",
        "focus": args.get("focus") or "整体复盘",
    }
