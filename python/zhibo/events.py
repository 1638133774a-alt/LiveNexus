"""统一事件网关 (EventGateway) 与多租户事件信封。"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Callable, Dict, List, Optional

from .util import now_ms, uid

# 支持的平台标识（可扩展，不做强枚举校验，便于接入新平台）
PLATFORM_SIMULATION = "simulation"
PLATFORM_DOUYIN = "douyin"
PLATFORM_KUAISHOU = "kuaishou"
PLATFORM_TAOBAO = "taobao"
PLATFORM_WECHAT = "wechat"  # 视频号
PLATFORM_BILIBILI = "bilibili"
PLATFORM_CUSTOM = "custom"

DEFAULT_TENANT = "tenant-default"
DEFAULT_ROOM = "room-001"

# 事件类型
EVT_DANMAKU = "danmaku"
EVT_GIFT = "gift"
EVT_LIKE = "like"
EVT_ENTER = "enter"
EVT_ORDER = "order"
EVT_REFUND = "refund"
EVT_PRODUCT_UPDATE = "product.update"
EVT_INVENTORY = "inventory"
EVT_SYSTEM = "system"


def _clean(value, default=""):
    return default if value is None else value


class EventEnvelope:
    """标准事件信封。用普通 dict 语义实现，便于 JSON 序列化与前端消费。"""

    __slots__ = (
        "id", "type", "tenant_id", "platform", "room_id", "source",
        "simulated", "at", "payload", "meta",
    )

    def __init__(
        self,
        *,
        type_: str,
        payload=None,
        tenant_id: str = DEFAULT_TENANT,
        platform: str = PLATFORM_SIMULATION,
        room_id: str = DEFAULT_ROOM,
        source: str = "gateway",
        simulated: bool = False,
        event_id: Optional[str] = None,
        at: Optional[int] = None,
        meta=None,
    ):
        self.id = event_id or uid("EVT")
        self.type = str(type_ or EVT_SYSTEM)
        self.tenant_id = str(tenant_id or DEFAULT_TENANT)
        self.platform = str(platform or PLATFORM_SIMULATION)
        self.room_id = str(room_id or DEFAULT_ROOM)
        self.source = str(source or "gateway")
        self.simulated = bool(simulated)
        self.at = int(at if at is not None else now_ms())
        self.payload = payload if isinstance(payload, dict) else {"value": payload}
        self.meta = meta if isinstance(meta, dict) else {}

    @property
    def scope(self) -> str:
        return f"{self.tenant_id}/{self.platform}/{self.room_id}"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "tenantId": self.tenant_id,
            "platform": self.platform,
            "roomId": self.room_id,
            "source": self.source,
            "simulated": self.simulated,
            "at": self.at,
            "payload": self.payload,
            "meta": self.meta,
            "scope": self.scope,
        }

    # 允许像 dict 一样读取，平滑迁移成本低
    def get(self, key, default=None):
        return self.to_dict().get(key, default)

    def __getitem__(self, key):
        return self.to_dict()[key]

    def __repr__(self):
        return f"<EventEnvelope {self.type} {self.scope} {self.id}>"


def make_event(**kwargs) -> EventEnvelope:
    """事件工厂：兼容 type/type_ 两种写法。"""
    if "type_" not in kwargs and "type" in kwargs:
        kwargs["type_"] = kwargs.pop("type")
    return EventEnvelope(**kwargs)


# 事件类型 -> 内核 payload 字段的映射（供 mock 适配器使用）
_TEXT_EVENT_TYPES = {EVT_DANMAKU, EVT_GIFT, EVT_LIKE, EVT_ENTER, EVT_SYSTEM}


class EventGateway:
    """统一事件入口。"""

    def __init__(self, *, emit=None, max_log: int = 400):
        self._emit = emit if callable(emit) else (lambda *_: None)
        self._lock = threading.RLock()
        self._subs: List[tuple] = []  # (pattern, handler)
        self._room_subs: Dict[str, List[Callable]] = {}
        self._log = OrderedDict()  # event_id -> dict
        self._max_log = int(max_log)
        self._counters = {
            "emitted": 0, "byType": {}, "byPlatform": {}, "byRoom": {}, "errors": 0,
        }

    def subscribe(self, pattern: str, handler: Callable):
        if not callable(handler):
            raise TypeError("EventGateway.subscribe 需要可调用对象")
        with self._lock:
            self._subs.append((str(pattern or "*"), handler))
        return handler

    def subscribe_room(self, room_id: str, handler: Callable):
        if not callable(handler):
            raise TypeError("EventGateway.subscribe_room 需要可调用对象")
        with self._lock:
            self._room_subs.setdefault(str(room_id), []).append(handler)
        return handler

    def unsubscribe(self, handler: Callable):
        with self._lock:
            self._subs = [(p, h) for p, h in self._subs if h is not handler]
            for room, handlers in list(self._room_subs.items()):
                self._room_subs[room] = [h for h in handlers if h is not handler]

    def emit(self, event) -> EventEnvelope:
        """统一事件入口。接受 EventEnvelope / dict / 裸字符串。"""
        if isinstance(event, EventEnvelope):
            env = event
        elif isinstance(event, dict):
            kwargs = dict(event)
            if "type_" not in kwargs and "type" in kwargs:
                kwargs["type_"] = kwargs.pop("type")
            # 兼容 camelCase
            renames = {
                "tenantId": "tenant_id", "roomId": "room_id", "eventId": "event_id",
            }
            for camel, snake in renames.items():
                if camel in kwargs and snake not in kwargs:
                    kwargs[snake] = kwargs.pop(camel)
            # 丢弃 to_dict() 往返带来的派生字段（id/scope）与未知键
            allowed = set(EventEnvelope.__slots__)
            cleaned = {k: v for k, v in kwargs.items()
                       if k in allowed or k in ("type", "type_")}
            if "id" in kwargs and "event_id" not in cleaned:
                cleaned["event_id"] = kwargs["id"]
            env = EventEnvelope(**cleaned)
        else:
            # 裸字符串 -> 弹幕事件（mock 兼容）
            env = make_event(
                type_=EVT_DANMAKU, payload={"text": str(event)},
                source="mock_text", simulated=True,
            )

        snapshot = env.to_dict()
        with self._lock:
            self._counters["emitted"] += 1
            for key, value in (
                ("byType", env.type), ("byPlatform", env.platform), ("byRoom", env.room_id)
            ):
                bucket = self._counters[key]
                bucket[value] = bucket.get(value, 0) + 1
            self._log[env.id] = snapshot
            while len(self._log) > self._max_log:
                self._log.popitem(last=False)

        # 类型订阅（快照复制，避免 handler 内修改订阅列表导致迭代异常）
        with self._lock:
            subs = list(self._subs)
        for pattern, handler in subs:
            if pattern == "*" or pattern == env.type or (
                pattern.endswith(".*") and env.type.startswith(pattern[:-1])
            ):
                try:
                    handler(env)
                except Exception as exc:  # 隔离订阅者异常
                    self._bump_error("subscriber", str(exc))

        # 房间订阅
        with self._lock:
            room_handlers = list(self._room_subs.get(env.room_id, []))
        for handler in room_handlers:
            try:
                handler(env)
            except Exception as exc:
                self._bump_error("room_subscriber", str(exc))

        self._emit("gateway.emit", snapshot)
        return env

    def emit_text(self, text, *, user=None, room_id=DEFAULT_ROOM,
                  tenant_id=DEFAULT_TENANT, platform=PLATFORM_SIMULATION,
                  source="mock_text", simulated=True, **extra):
        """Mock 适配器：把字符串弹幕包装成标准事件后 emit。"""
        payload = {"text": text, "user": user}
        payload.update({k: v for k, v in extra.items() if k not in
                        ("type", "type_", "payload", "room_id", "tenant_id", "platform", "source", "simulated")})
        return self.emit(make_event(
            type_=EVT_DANMAKU, payload=payload, room_id=room_id, tenant_id=tenant_id,
            platform=platform, source=source, simulated=simulated,
        ))

    def _bump_error(self, kind, message):
        with self._lock:
            self._counters["errors"] += 1
            self._counters.setdefault("lastErrors", []).append(
                {"kind": kind, "message": str(message)[:200], "at": now_ms()}
            )
            del self._counters["lastErrors"][:-12]

    def recent(self, limit=40, *, room_id=None, type_=None):
        with self._lock:
            rows = list(self._log.values())
        if room_id:
            rows = [r for r in rows if r.get("roomId") == room_id]
        if type_:
            rows = [r for r in rows if r.get("type") == type_]
        return rows[-limit:]

    def status(self):
        with self._lock:
            return {
                "counters": dict(self._counters),
                "subscribers": len(self._subs),
                "roomSubscribers": {k: len(v) for k, v in self._room_subs.items()},
                "buffered": len(self._log),
                "storage": "in-process / 可外置 Redis Stream / Kafka（见 storage.py）",
            }


__all__ = [
    "EventEnvelope", "EventGateway", "make_event",
    "EVT_DANMAKU", "EVT_GIFT", "EVT_LIKE", "EVT_ENTER", "EVT_ORDER",
    "EVT_REFUND", "EVT_PRODUCT_UPDATE", "EVT_INVENTORY", "EVT_SYSTEM",
    "PLATFORM_SIMULATION", "PLATFORM_DOUYIN", "PLATFORM_KUAISHOU",
    "PLATFORM_TAOBAO", "PLATFORM_WECHAT", "PLATFORM_BILIBILI", "PLATFORM_CUSTOM",
    "DEFAULT_TENANT", "DEFAULT_ROOM",
]
