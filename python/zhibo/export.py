"""复盘报告导出：把一次复盘写成可分享的 Markdown 或 JSON。"""

from __future__ import annotations

import json
import time
from datetime import datetime


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _fmt(value, digits=2, suffix="") -> str:
    try:
        return f"{float(value):.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def build_report(review: dict, session: dict, decisions: list, *, fmt: str = "markdown") -> dict:
    """构建报告。返回 {"format", "filename", "content", "mime"}。"""
    review = review or {}
    session = session or {}
    decisions = decisions or []

    kpis = review.get("kpis") or {}
    causal = review.get("causal") or {}
    lessons = review.get("lessons") or []
    next_actions = review.get("nextActions") or []
    reflexion = review.get("reflexion") or {}
    funnel = review.get("funnel") or []

    if fmt == "json":
        content = json.dumps({
            "generatedAt": _now_text(),
            "session": session,
            "kpis": kpis,
            "causal": causal,
            "funnel": funnel,
            "lessons": lessons,
            "reflexion": reflexion,
            "nextActions": next_actions,
            "decisions": decisions[:50],
            "dataLabel": "报告数据可能含仿真样本，请以实际数据来源为准",
        }, ensure_ascii=False, indent=2, default=str)
        return {
            "format": "json",
            "filename": f"zhibo-review-{int(time.time())}.json",
            "mime": "application/json; charset=utf-8",
            "content": content,
            "bytes": len(content.encode("utf-8")),
        }

    lines = [
        f"# 智播中枢 / 直播复盘报告",
        "",
        f"> 生成时间：{_now_text()}  ",
        f"> 场次：{session.get('title', '未命名场次')} / {session.get('stage', '—')}  ",
        f"> 数据来源：{session.get('dataSource', '本地仿真/导入')}（含仿真样本的指标请在对外使用前核验）",
        "",
        "## 一、核心指标",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
    ]
    for key in ("gmv", "orders", "viewers", "peakViewers", "cvr", "interactionRate", "aov"):
        if key in kpis:
            lines.append(f"| {key} | {kpis[key]} |")
    if not kpis:
        lines.append("| — | 暂无指标数据 |")

    lines += ["", "## 二、因果归因", ""]
    att = causal.get("att")
    p = causal.get("pValue")
    ci = causal.get("ci95") or []
    if att is not None or p is not None:
        ci_text = f"{ci[0]} ~ {ci[1]}" if len(ci) >= 2 else "—"
        lines.append(f"- 平均处理效应 ATT：{_fmt(att, 4)}")
        lines.append(f"- p 值：{p}；95% 置信区间：{ci_text}")
        lines.append(f"- 结论：{causal.get('verdict') or causal.get('statement') or '—'}")
    else:
        lines.append("- 本场未执行因果归因实验。")

    if funnel:
        lines += ["", "## 三、转化漏斗", "", "| 环节 | 人数 |", "| --- | --- |"]
        for step in funnel:
            lines.append(f"| {step.get('label') or step.get('name') or '环节'} | {step.get('value', '—')} |")

    if lessons:
        lines += ["", "## 四、经验教训（Reflexion）", ""]
        for index, lesson in enumerate(lessons, start=1):
            text = lesson if isinstance(lesson, str) else (lesson.get("text") or str(lesson))
            lines.append(f"{index}. {text}")

    if reflexion:
        critique = reflexion.get("critique") if isinstance(reflexion, dict) else None
        if critique:
            lines += ["", "> **反思**：" + str(critique)]

    if next_actions:
        lines += ["", "## 五、下一场行动项", ""]
        for index, action in enumerate(next_actions, start=1):
            text = action if isinstance(action, str) else (action.get("text") or action.get("title") or str(action))
            lines.append(f"- [ ] {text}")

    if decisions:
        lines += ["", "## 六、关键决策留痕", "", "| 智能体 | 动作 | 风险 | 状态 |", "| --- | --- | --- | --- |"]
        for decision in decisions[:30]:
            lines.append(
                f"| {decision.get('agent', '—')} | {str(decision.get('action', '—'))[:40]} "
                f"| {decision.get('risk', '—')} | {decision.get('status', '—')} |"
            )

    lines += ["", "---", "", "*本报告由智播中枢自动生成。仿真数据仅供演示与流程验证，不代表真实业务效果。*"]

    content = "\n".join(lines)
    return {
        "format": "markdown",
        "filename": f"zhibo-review-{int(time.time())}.md",
        "mime": "text/markdown; charset=utf-8",
        "content": content,
        "bytes": len(content.encode("utf-8")),
    }
