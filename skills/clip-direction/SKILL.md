---
name: clip-direction
description: 从直播逐字稿中挑选可传播片段，生成钩子、标题、时间轴与 SRT 字幕
triggers: [切片, 短视频, 高光, 逐字稿, 字幕, 传播素材]
inputs: [transcript, maxClips, platform]
outputs: [clips, srt, complianceNote]
risk: low
allowed_tools: [script.compliance]
entry: skill.py:run
---

# 直播切片导演

## 适用场景

需要把一场直播转成短视频素材，或需要从逐字稿里找“能传播的 30 秒”时使用。

## 执行步骤

1. 按句切分逐字稿，给每句打钩子分、价格分、冲突分、信息密度分。
2. 优先选择前 3 秒有冲突或利益点的片段，避免从寒暄开始。
3. 每段控制在 15 至 45 秒，一个片段只讲一个观点。
4. 生成标题与 SRT 字幕；字幕必须与原文一致，不改写价格与商品参数。
5. 对切片文案做合规检查，涉及极限词、功效、价格的片段直接替换或弃用。

## 输出要求

- 每个切片带 title、hook、start、end、score、reason、srt。
- 不得把直播原话中的价格改高或改低。
- 不得断章取义制造虚假冲突。
- 切片标题不使用“最”“第一”“必买”等绝对化表达。

## 平台差异

抖音偏冲突与利益点，视频号偏信任与场景，小红书偏教程与体验。默认按抖音节奏输出，可用 platform 参数切换。
