---
name: live-selection
description: 直播选品与货盘组合，按毛利、需求、库存与退款风险给出主推、利润、引流三层货盘
triggers: [选品, 货盘, 主推款, 利润款, 引流款, 商品组合, 排品]
inputs: [goal, budget, category, limit]
outputs: [hero, profit, entry, ranking, rationale, riskNote]
risk: low
allowed_tools: [catalog.rank, catalog.get, inventory.check, demand.forecast, offer.simulate]
references: [references/selection-rubric.md]
entry: skill.py:run
---

# 直播选品与货盘组合

## 适用场景

用户提出“这场卖什么”“怎么排品”“主推哪款”“预算有限怎么组货盘”时使用。目标不是把所有商品都排上，而是用有限坑位形成引流、主推、利润的层次。

## 执行步骤

1. 读取商品池，过滤掉库存不足、退款率异常或资质不全的商品。
2. 计算综合分：毛利贡献、搜索热度、转化率、库存深度、退款风险的加权值。
3. 选三类角色：引流款负责降低首单门槛，主推款负责承接最大流量，利润款负责抬客单。
4. 检查价格带断层：相邻主推商品价差过大时，补一个中间价位。
5. 输出选品理由与风险提示，明确哪些结论是演示数据推导。

## 输出要求

- 每个推荐商品必须带 productId、角色、综合分、毛利、库存与一句话理由。
- 没有足够库存或资质的商品必须标注“不建议上架”，不能静默忽略。
- 不得虚构“全网最低价”“必买”等绝对化表达。

## 质量校验

- 至少一个引流款、一个主推款、一个利润款。
- 主推款毛利率不得低于 35%，引流款不得低于 15%。
- 推荐数量不超过坑位预算；超出时按综合分截断并说明。
