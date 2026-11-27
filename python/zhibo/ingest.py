"""数据源适配层：把任意来源的直播数据统一成内核格式。"""

from __future__ import annotations

import csv
import io
import json
import threading
import time
from typing import Callable, Iterable

# 中英文常见列名映射：统一到内核字段
_TEXT_KEYS = (
    "text", "content", "comment", "comment_text", "msg", "message", "danmaku",
    "弹幕", "评论", "评论内容", "内容", "文本", "发言",
)
_USER_KEYS = (
    "user", "username", "user_name", "nickname", "nick", "sender", "author",
    "userNickname", "userName", "用户", "昵称", "用户名", "观众",
)
_TIME_KEYS = (
    "at", "timestamp", "time", "created_at", "createdAt", "date", "datetime",
    "时间", "发送时间", "评论时间",
)
_KIND_KEYS = ("kind", "type", "event", "eventType", "msg_type", "类型", "事件类型")
_PRIORITY_KEYS = ("priority", "优先级")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _to_ms(value) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        # 秒级时间戳（10 位）自动放大到毫秒
        if number < 1e11:
            number *= 1000
        return int(number)
    text = str(value).strip()
    if text.isdigit():
        return _to_ms(int(text))
    from datetime import datetime
    for fmt in (
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f", "%H:%M:%S",
    ):
        try:
            return int(datetime.strptime(text, fmt).timestamp() * 1000)
        except ValueError:
            continue
    return None


def _pick(record: dict, keys: Iterable[str], default=None):
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    return default


def normalize_event(raw: dict, *, source: str = "generic") -> dict | None:
    """把一条任意格式的记录统一成内核事件。"""
    if not isinstance(raw, dict):
        return None
    text = _pick(raw, _TEXT_KEYS)
    kind = str(_pick(raw, _KIND_KEYS, "comment") or "comment").lower()
    # 礼物 / 点赞类事件允许没有文本，用占位描述
    if text in (None, "") and kind in ("gift", "like", "礼物", "点赞"):
        gift = _pick(raw, ("gift", "giftName", "gift_name", "礼物名称"))
        text = f"[礼物:{gift}]" if gift else f"[{kind}]"
    if text in (None, ""):
        return None
    text = str(text).strip()[:120]
    return {
        "text": text,
        "user": str(_pick(raw, _USER_KEYS, "真实观众") or "真实观众"),
        "at": _to_ms(_pick(raw, _TIME_KEYS)) or _now_ms(),
        "kind": kind,
        "priority": _pick(raw, _PRIORITY_KEYS),
        "source": source,
        "raw": raw,
    }


def detect_format(content: str) -> str:
    """根据文本内容猜测格式：jsonl / json / csv。"""
    stripped = (content or "").strip()
    if not stripped:
        return "empty"
    if stripped[0] in "[{":
        # 多行且每行都是对象 → JSONL
        lines = [line for line in stripped.splitlines() if line.strip()]
        if len(lines) > 1:
            try:
                if all(isinstance(json.loads(line), dict) for line in lines):
                    return "jsonl"
            except (json.JSONDecodeError, ValueError):
                pass
        try:
            parsed = json.loads(stripped)
            return "json" if isinstance(parsed, (list, dict)) else "csv"
        except (json.JSONDecodeError, ValueError):
            return "csv"
    return "csv"


def parse_events(content: str, *, source: str = "import", fmt: str | None = None) -> dict:
    """解析导入内容，返回统一事件列表与统计信息。"""
    fmt = fmt or detect_format(content)
    records: list[dict] = []
    errors: list[str] = []
    if fmt == "jsonl":
        for index, line in enumerate((content or "").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
                if isinstance(value, dict):
                    records.append(value)
                else:
                    errors.append(f"第 {index} 行不是对象")
            except (json.JSONDecodeError, ValueError) as error:
                errors.append(f"第 {index} 行解析失败: {error}")
    elif fmt == "json":
        try:
            value = json.loads(content)
            if isinstance(value, list):
                records = [item for item in value if isinstance(item, dict)]
            elif isinstance(value, dict):
                for key in ("data", "items", "events", "comments", "records", "弹幕", "评论"):
                    if isinstance(value.get(key), list):
                        records = [item for item in value[key] if isinstance(item, dict)]
                        break
                else:
                    records = [value]
        except (json.JSONDecodeError, ValueError) as error:
            errors.append(f"JSON 解析失败: {error}")
    else:  # csv
        try:
            reader = csv.DictReader(io.StringIO(content))
            records = [dict(row) for row in reader]
        except (csv.Error, UnicodeDecodeError) as error:
            errors.append(f"CSV 解析失败: {error}")

    events = []
    for record in records:
        event = normalize_event(record, source=source)
        if event is not None:
            events.append(event)
    events.sort(key=lambda item: item["at"])
    return {
        "ok": not errors,
        "format": fmt,
        "total": len(records),
        "imported": len(events),
        "skipped": len(records) - len(events),
        "errors": errors[:20],
        "events": events,
    }


def events_to_danmaku_payload(events: list[dict]) -> list[dict]:
    """把统一事件转成 /api/danmaku 可消费的极简载荷。"""
    return [
        {"text": event["text"], "user": event["user"], "pool": "import"}
        for event in events
    ]


class ReplayController:
    """回放控制器：按可控速率把导入事件推送给内核。"""

    def __init__(self, callback: Callable[[dict], object], *, speed: float = 4.0,
                 emit: Callable[[str, dict], None] | None = None) -> None:
        self.callback = callback
        self.speed = max(0.1, float(speed))
        self.emit = emit if callable(emit) else (lambda *_: None)
        self.events: list[dict] = []
        self.cursor = 0
        self.running = False
        self.paused = False
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._source = "import"

    def load(self, events: list[dict], *, source: str = "import", reset: bool = True) -> dict:
        with self._lock:
            self.events = list(events or [])
            self._source = source
            if reset:
                self.cursor = 0
            return self.status()

    def start(self) -> dict:
        with self._lock:
            if self.running and self._thread and self._thread.is_alive():
                return self.status()
            self._stop.clear()
            self.paused = False
            self.running = True
            self._thread = threading.Thread(target=self._loop, daemon=True, name="replay-worker")
            self._thread.start()
        self.emit("replay.started", {"total": len(self.events), "speed": self.speed})
        return self.status()

    def pause(self) -> dict:
        with self._lock:
            self.paused = True
        self.emit("replay.paused", self.status())
        return self.status()

    def resume(self) -> dict:
        with self._lock:
            self.paused = False
            self._wake.set()
        self.emit("replay.resumed", self.status())
        return self.status()

    def stop(self) -> dict:
        self._stop.set()
        self._wake.set()
        with self._lock:
            self.running = False
        self.emit("replay.stopped", self.status())
        return self.status()

    def set_speed(self, speed: float) -> dict:
        self.speed = max(0.1, float(speed))
        self.emit("replay.speed", {"speed": self.speed})
        return self.status()

    def status(self) -> dict:
        with self._lock:
            total = len(self.events)
            cursor = self.cursor
            return {
                "running": self.running and not self._stop.is_set(),
                "paused": self.paused,
                "total": total,
                "cursor": cursor,
                "remaining": max(0, total - cursor),
                "progress": round(cursor / total, 4) if total else 0.0,
                "speed": self.speed,
                "source": self._source,
                "finished": bool(total and cursor >= total),
            }

    def _loop(self) -> None:
        interval = 1.0 / self.speed
        while not self._stop.is_set():
            with self._lock:
                if self.paused:
                    pass
                elif self.cursor >= len(self.events):
                    self.running = False
                    break
                else:
                    event = self.events[self.cursor]
                    self.cursor += 1
            if self.paused:
                self._wake.wait(timeout=0.1)
                self._wake.clear()
                continue
            try:
                result = self.callback(event)
                if hasattr(result, "result") and callable(getattr(result, "result")):
                    try:
                        result.result(timeout=10)
                    except Exception:
                        pass
            except Exception as error:
                self.emit("log", {"level": "error", "text": f"回放注入失败: {error}"})
            self.emit("replay.tick", self.status())
            # 按时间轴推进：若相邻事件时间间隔大于调度间隔，按时间轴等待
            self._stop.wait(timeout=interval)
        self.emit("replay.finished", self.status())
