---
name: live-review
description: 直播复盘，按经营指标、流量结构、话术效果与因果归因生成可执行改进项
triggers: [复盘, 场次总结, 数据分析, 归因, 改进建议, 直播日报]
inputs: [sessionId, focus, compareLast]
outputs: [headline, metrics, findings, actions, dataLimits]
risk: low
allowed_tools: [metrics.snapshot, causal.attribution, memory.recall, danmaku.classify]
entry: skill.py:run
---

# 直播复盘

## 适用场景

一场直播结束，或需要中途复盘时使用。目标不是罗列所有指标，而是找出“下一场可以改的一件事”。

## 执行步骤

1. 读取本场指标与上一场基线，先判断是流量问题、转化问题还是客单问题。
2. 把干预动作与自然波动分开；样本不足时标注探索性结论。
3. 从弹幕与客服记录里找高频异议，映射到话术或商品页问题。
4. 输出最多三条改进项，每条必须有负责人、验证指标与复查时间。
5. 把可复用经验写入记忆，把一次性数据留在报告里，不混为一谈。

## 输出要求

- 结论必须带数据依据；没有依据时写“待验证”，不写“感觉”。
- 不把 GMV 上涨全部归因于某一个动作。
- 不泄露用户个人信息与订单号。
- 改进项要可执行，避免“加强运营”“提升体验”这类空话。

## 数据边界

演示环境指标为模拟数据；真实复盘需接入平台埋点、退款与流量来源。因果结论需至少 30 个可比样本。
