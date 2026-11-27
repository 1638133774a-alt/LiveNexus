---
name: script-generation
description: 按弹幕意图、商品参数与直播阶段生成合规口播话术，并附带数字人情绪与手势指令
triggers: [话术, 口播, 主播稿, 生成话术, 数字人指令, 讲解脚本]
inputs: [intent, productId, style, stage, reason]
outputs: [text, finalText, emotion, gesture, guardrail, styleSource]
risk: medium
allowed_tools: [script.compose, script.compliance, catalog.get, digital_human.direct]
entry: skill.py:run
---

# 直播话术生成

## 适用场景

需要把商品卖点转成主播能直接说出口的话，或需要给数字人下发情绪、手势、语速指令时使用。

## 执行步骤

1. 读取商品参数、价格、库存与检测口径，缺项时先补资料，不凭空编。
2. 按意图选结构：商品咨询先答参数，负面反馈先承接情绪，价格异议先讲价值再讲优惠。
3. 按阶段选语气：预热偏轻快，主推偏笃定，收口偏真诚，不制造虚假紧迫。
4. 生成后必须过三道检查：极限词、功效承诺、价格与商品卡一致性。
5. 输出口播稿与数字人指令；护栏不通过时给出改写稿，而不是只报错。

## 输出要求

- 话术开头 3 秒内给出用户利益点，避免“欢迎来到直播间”式空转。
- 价格只能引用商品卡，不口头报底价。
- 不得承诺“治好”“降三高”“绝对安全”“全网最低”。
- 数字人指令只描述情绪、手势、语速，不伪造真人身份。

## 失败降级

模型不可用时使用本地规则模板，保留失败原因；没有商品资料时拒答并转人工，不生成猜测性参数。
