---
name: incident-response
description: 直播异常与舆情处置，按风险等级给出冻结动作、证据固定、人工接管与复盘步骤
triggers: [异常, 事故, 舆情, 负面, 投诉, 食品安全, 直播事故, 应急]
inputs: [incident, roomId, severity, evidence]
outputs: [severity, immediateActions, freeze, escalation, postmortem]
risk: high
allowed_tools: [sentiment.analyze, human.escalate, metrics.snapshot]
entry: skill.py:run
---

# 直播异常与舆情处置

## 适用场景

出现食品安全质疑、价格错误、辱骂冲突、数字人故障、数据串房等异常时使用。目标是先止血，再查因，最后复盘。

## 执行步骤

1. 判定等级：P0 涉及安全、欺诈、隐私、监管；P1 涉及大面积负面与退款；P2 局部体验问题。
2. 立即冻结高风险动作：改价、发券、上架、下架、批量回复。
3. 固定证据：原始弹幕、时间戳、商品卡快照、审批记录、模型输出。
4. 指定接管人：P0 必须人工接管并通知合规；P1 场控接管；P2 运营跟进。
5. 对外话术只讲已核实事实，不猜原因，不甩锅，不删评控评。
6. 事后复盘：触发条件、检测缺口、修复动作、责任人与复查时间。

## 输出要求

- 每个动作有 owner 与截止时间。
- 不提供“如何规避平台检测”的建议。
- 不公开用户隐私，不鼓励对骂。
- 未核实的原因必须标注“待查”。

## 红线

本技能不会直接执行改价、发券、下架等动作；它只生成处置建议，执行必须走审批与人工确认。
