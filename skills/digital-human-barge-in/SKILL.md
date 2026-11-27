---
name: digital-human-barge-in
description: 数字人播报中的打断与回放控制，按优先级排队、保留被打断上下文并生成安全兜底话术
triggers: [数字人, 打断, 抢话, 回放, 口播中断, 语音, 直播故障]
inputs: [action, text, priority, interruptible, reason]
outputs: [speechState, directive, fallbackText, events]
risk: low
allowed_tools: [digital_human.direct, script.compliance]
entry: skill.py:run
---

# 数字人打断与回放

## 适用场景

用户或场控需要让数字人停止当前口播、插播一条更高优先级内容，或在故障后回放上一段话术时使用。

## 执行步骤

1. 判断当前播报是否可打断：价格确认、合规声明、安全提示默认不可打断。
2. 高优先级插播进入队首，普通提示进入队尾，不覆盖正在执行的合规声明。
3. 被打断的文本进入回放缓冲，最多保留最近三条，避免无限堆积。
4. 生成安全兜底话术，例如“稍等，我先确认一下库存，避免报错”。
5. 记录 speech.start、speech.interrupted、speech.queued、speech.done 事件，供复盘。

## 输出要求

- 不伪造真人出镜，不隐藏 AI 身份。
- 打断原因要可追溯，不能静默丢弃用户问题。
- 兜底话术不得承诺库存、价格或到达时间。
- 回放只回放文本与指令，不重新执行改价、发券等动作。

## 故障降级

TTS 不可用时切到文字与字幕；数字人渲染失败时切到静态图加真人接管提示。
