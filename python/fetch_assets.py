#!/usr/bin/env python3

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "public" / "assets" / "img"
UA = {"User-Agent": "ZhiboHubAssetBot/1.0"}

# 名称 -> (Pexels 图片 id, 目标宽度, 用途, 页面位置, 授权)
MANIFEST: list[dict] = [
    {"name": "stage-live.jpg", "id": 8951767, "w": 1800,
     "use": "首页舞台主视觉 / 直播间背景（暗调冲茶）", "slot": "overview.stage-head, live.stage-panel"},
    {"name": "stage-pour.jpg", "id": 17286803, "w": 1400,
     "use": "直播旅程「开播」章节 / 复盘页头图", "slot": "journey chapter 02, review.hero"},
    {"name": "stage-set.jpg", "id": 7596844, "w": 1200,
     "use": "茶席全景（货盘/礼盒场景）", "slot": "journey chapter 03"},
    {"name": "stage-cups.jpg", "id": 8952410, "w": 1200,
     "use": "互动奉茶场景", "slot": "journey chapter 03/04"},
    {"name": "stage-archive.jpg", "id": 19288834, "w": 1200,
     "use": "茶仓/档案（复盘章节）", "slot": "journey chapter 05"},
    {"name": "stage-scoop.jpg", "id": 8951989, "w": 1200,
     "use": "选品取茶（筹备章节）", "slot": "journey chapter 01"},
    {"name": "p-longjing.jpg", "id": 16586298, "w": 900,
     "use": "明前狮峰龙井 商品图", "slot": "product P-01"},
    {"name": "p-dancong.jpg", "id": 17536089, "w": 900,
     "use": "凤凰蜜兰单丛 商品图", "slot": "product P-02"},
    {"name": "p-rougui.jpg", "id": 19533203, "w": 900,
     "use": "武夷正岩肉桂 商品图", "slot": "product P-03"},
    {"name": "p-yinzhen.jpg", "id": 20027143, "w": 900,
     "use": "荒野白毫银针 商品图", "slot": "product P-04"},
    {"name": "p-giftbox.jpg", "id": 4390022, "w": 900,
     "use": "春茶三味尝鲜礼盒 商品图", "slot": "product P-05"},
    {"name": "p-jianzhan.jpg", "id": 5975975, "w": 900,
     "use": "手作建盏 / 油滴单杯 商品图", "slot": "product P-06"},
]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    credits = []
    for item in MANIFEST:
        url = (
            f"https://images.pexels.com/photos/{item['id']}/pexels-photo-{item['id']}.jpeg"
            f"?auto=compress&cs=tinysrgb&w={item['w']}"
        )
        target = OUT / item["name"]
        request = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(request, timeout=90) as response:
            target.write_bytes(response.read())
        size_kb = target.stat().st_size // 1024
        print(f"OK {item['name']}  {size_kb} KB")
        credits.append(
            {
                "file": f"/assets/img/{item['name']}",
                "use": item["use"],
                "slot": item["slot"],
                "source": f"https://www.pexels.com/photo/{item['id']}/",
                "license": "Pexels License (free for commercial use, no attribution required)",
            }
        )
    (OUT / "CREDITS.json").write_text(
        json.dumps({"provider": "Pexels", "license": "https://www.pexels.com/license/",
                    "downloadedAt": "2026-11-23", "items": credits}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"CREDITS -> {OUT / 'CREDITS.json'}")


if __name__ == "__main__":
    main()
