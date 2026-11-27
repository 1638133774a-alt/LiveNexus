---
name: faq-answer
description: 基于商品手册与客服 FAQ 回答高频问题，强制引用原文，检索不到时转人工而不猜测
triggers: [FAQ, 客服, 怎么回答, 发货, 退货, 价格, 检测报告, 售后]
inputs: [question, productId, channel]
outputs: [answer, citations, refused, handoff, riskNote]
risk: low
allowed_tools: [memory.recall, script.compliance]
references: [references/faq-policy.md]
entry: skill.py:run
---

# 客服 FAQ 回答

## 适用场景

用户问物流、退换、价格、检测、商品参数，需要一句“能直接发给用户”的答复时使用。

## 执行步骤

1. 先判断问题是否属于必须拒答的范围：医疗功效、疾病治疗、真假鉴定、平台处罚。
2. 用 RAG 检索商品手册与客服 FAQ，取最高分的两到三条证据。
3. 回答只引用证据里出现的信息，并给出 docId 与 chunkId。
4. 检索分数低于阈值时拒答，生成人工工单，不编造答案。
5. 涉及价格、优惠、库存时，提醒以商品卡与结算页为准。

## 输出要求

- 答复要短，先给结论，再给条件。
- 每条事实必须有 citation；没有 citation 的句子删除。
- 不展示用户手机号、地址与订单号。
- 不承诺“绝对安全”“全网最低”“一定今天到”。

## 转人工条件

连续两轮拒答、金额大于 500 元的纠纷、食品安全与检测真伪、用户明确要求人工。
