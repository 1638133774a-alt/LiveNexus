"""舆情处置技能：只生成处置建议，不直接执行业务动作。"""


P0_WORDS = ("食品安全", "农残", "中毒", "致癌", "假货", "欺诈", "隐私", "泄露", "监管", "处罚")
P1_WORDS = ("退款", "投诉", "辱骂", "冲突", "故障", "宕机", "串房", "价格错误")


def run(args, runtime=None, skill=None):
    args = dict(args or {})
    incident = str(args.get("incident") or args.get("text") or "").strip()
    explicit = str(args.get("severity") or "").upper()
    if explicit in ("P0", "P1", "P2"):
        severity = explicit
    elif any(word in incident for word in P0_WORDS):
        severity = "P0"
    elif any(word in incident for word in P1_WORDS):
        severity = "P1"
    else:
        severity = "P2"

    immediate = [
        {"action": "冻结改价、发券、上下架与批量回复", "owner": "场控", "sla": "立即"},
        {"action": "保存原始弹幕、时间戳、商品卡快照与审批记录", "owner": "运营", "sla": "5 分钟内"},
        {"action": "用已核实事实回复一次，不猜原因，不删评", "owner": "主播或客服", "sla": "10 分钟内"},
    ]
    escalation = {"required": severity != "P2", "owner": "合规负责人" if severity == "P0" else "场控主管",
                  "notify": ["运营负责人", "合规"] if severity == "P0" else ["场控主管"]}
    postmortem = [
        "触发条件与最早可观测信号",
        "哪道护栏、监控或审批没有拦住",
        "修复动作与验证指标",
        "责任人与复查日期",
    ]
    if severity == "P0":
        immediate.append({"action": "暂停相关商品讲解，等待检测报告与合规确认", "owner": "场控", "sla": "立即"})
    if "价格" in incident:
        immediate.append({"action": "核对商品卡与结算页价格，必要时下架该商品链接", "owner": "运营", "sla": "10 分钟内"})

    return {
        "ok": True,
        "severity": severity,
        "incident": incident,
        "immediateActions": immediate,
        "freeze": ["pricing.change", "coupon.issue", "product.publish", "inventory.sync"],
        "escalation": escalation,
        "postmortem": postmortem,
        "note": "本技能不执行任何高风险动作；执行必须经过审批与人工确认",
        "riskNote": "不得提供规避平台检测或删除负面证据的建议",
    }
