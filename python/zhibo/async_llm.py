"""异步 LLM 执行器：线程池、LRU 缓存与熔断降级。"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from typing import Callable, Optional

from .util import clamp, now_ms, round_to


class CircuitState:
    CLOSED = "closed"       # 正常
    OPEN = "open"           # 熔断：直接降级，不打远端
    HALF_OPEN = "half_open"  # 冷却探测中


class CircuitBreaker:
    """轻量熔断器：连续失败计数、冷却窗口与半开探测。"""

    def __init__(self, *, failure_threshold=3, cooldown_s=20.0, half_open_max=2):
        self.failure_threshold = int(failure_threshold)
        self.cooldown_s = float(cooldown_s)
        self.half_open_max = int(half_open_max)
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.success_count = 0
        self.opened_at = 0.0
        self.last_error = ""
        self.total_rejected = 0
        self._lock = threading.Lock()

    def allows(self) -> bool:
        with self._lock:
            if self.state == CircuitState.CLOSED:
                return True
            if self.state == CircuitState.OPEN:
                if time.time() - self.opened_at >= self.cooldown_s:
                    self.state = CircuitState.HALF_OPEN
                    self.success_count = 0
                    return True
                self.total_rejected += 1
                return False
            # HALF_OPEN：允许有限探测
            return self.success_count < self.half_open_max

    def on_success(self):
        with self._lock:
            if self.state == CircuitState.HALF_OPEN:
                self.success_count += 1
                if self.success_count >= self.half_open_max:
                    self._reset_locked()
            else:
                self.failure_count = 0

    def on_failure(self, error=""):
        with self._lock:
            self.last_error = str(error)[:200]
            if self.state == CircuitState.HALF_OPEN:
                self._trip_locked()
                return
            self.failure_count += 1
            if self.failure_count >= self.failure_threshold:
                self._trip_locked()

    def _trip_locked(self):
        self.state = CircuitState.OPEN
        self.opened_at = time.time()
        self.failure_count = 0

    def _reset_locked(self):
        self.state = CircuitState.CLOSED
        self.failure_count = 0
        self.success_count = 0
        self.last_error = ""

    def snapshot(self):
        with self._lock:
            return {
                "state": self.state,
                "failureCount": self.failure_count,
                "lastError": self.last_error,
                "totalRejected": self.total_rejected,
                "cooldownSec": self.cooldown_s,
                "failureThreshold": self.failure_threshold,
            }


class AsyncLLMExecutor:
    """多房间共享的 LLM 执行器。"""

    def __init__(
        self,
        *,
        max_workers=4,
        cache_size=512,
        cache_ttl_s=120.0,
        failure_threshold=3,
        cooldown_s=20.0,
        call_timeout_s=20.0,
        emit=None,
    ):
        self.max_workers = int(max_workers)
        self.cache_size = int(cache_size)
        self.cache_ttl_s = float(cache_ttl_s)
        self.call_timeout_s = float(call_timeout_s)
        self.emit = emit if callable(emit) else (lambda *_: None)
        self._pool = ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="zhibo-llm")
        self._breaker = CircuitBreaker(failure_threshold=failure_threshold, cooldown_s=cooldown_s)
        self._cache = OrderedDict()  # key -> (expire_at, value)
        self._cache_lock = threading.Lock()
        self._inflight = 0
        self._stat_lock = threading.Lock()
        self._stats = {
            "submitted": 0, "cacheHits": 0, "cacheMisses": 0,
            "remoteOk": 0, "fallbacks": 0, "timeouts": 0, "errors": 0,
        }

    @staticmethod
    def _fingerprint(products):
        if not products:
            return "none"
        keys = "|".join(str(p.get("id", "")) for p in products)
        return hashlib.md5(keys.encode("utf-8")).hexdigest()[:8]

    def _cache_key(self, operation, args, products):
        fp = self._fingerprint(products)
        try:
            serialized = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            serialized = repr(args)
        digest = hashlib.md5(serialized.encode("utf-8")).hexdigest()
        return f"{operation}:{fp}:{digest}"

    def _cache_get(self, key):
        with self._cache_lock:
            entry = self._cache.get(key)
            if not entry:
                return None
            expire_at, value = entry
            if time.time() > expire_at:
                self._cache.pop(key, None)
                return None
            # LRU 命中上浮
            self._cache.move_to_end(key)
            return value

    def _cache_put(self, key, value):
        with self._cache_lock:
            self._cache[key] = (time.time() + self.cache_ttl_s, value)
            self._cache.move_to_end(key)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)

    def submit(self, operation, *args, products=None, fallback=None, **kwargs):
        """非阻塞提交，返回 Future。多房间管线可批量提交后统一收集。"""
        with self._stat_lock:
            self._stats["submitted"] += 1
        key = self._cache_key(operation, args, products)
        cached = self._cache_get(key)
        if cached is not None:
            with self._stat_lock:
                self._stats["cacheHits"] += 1
            return _ImmediateFuture(cached)
        with self._stat_lock:
            self._stats["cacheMisses"] += 1

        def runner():
            return self._execute(operation, args, fallback, key, kwargs)

        with self._stat_lock:
            self._inflight += 1
        future = self._pool.submit(runner)

        def _done(_f):
            with self._stat_lock:
                self._inflight = max(0, self._inflight - 1)

        future.add_done_callback(_done)
        return future

    def _execute(self, operation, args, fallback, cache_key, kwargs):
        if not self._breaker.allows():
            with self._stat_lock:
                self._stats["fallbacks"] += 1
            degraded = self._fallback(operation, args, fallback, kwargs)
            self._cache_put(cache_key, degraded)
            return degraded

        try:
            remote = self._remote_call(operation, args, fallback, kwargs)
            if remote is not None:
                self._breaker.on_success()
                with self._stat_lock:
                    self._stats["remoteOk"] += 1
                self._cache_put(cache_key, remote)
                return remote
            # 远端返回 None：可能是离线（不算失败），降级本地
            with self._stat_lock:
                self._stats["fallbacks"] += 1
            degraded = self._fallback(operation, args, fallback, kwargs)
            self._cache_put(cache_key, degraded)
            return degraded
        except Exception as error:
            self._breaker.on_failure(error)
            with self._stat_lock:
                self._stats["errors"] += 1
            self.emit("llm.circuit_failure", {"operation": operation, "error": str(error)[:200]})
            degraded = self._fallback(operation, args, fallback, kwargs)
            self._cache_put(cache_key, degraded)
            return degraded

    def _remote_call(self, operation, args, fallback, kwargs):
        llm = fallback
        if llm is None:
            return None
        remote_enabled = getattr(llm, "remote_enabled", False) and not getattr(llm, "offline", True)
        if not remote_enabled or not getattr(llm, "api_key", ""):
            return None
        if operation == "classify":
            return llm._try_remote("classify", args[0])
        if operation == "compose":
            return llm._try_remote("compose", args[0])
        if operation == "plan":
            return llm._try_remote("plan", args[0], args[1], memory_hits=kwargs.get("memory_hits"))
        if operation == "reflect":
            return llm._try_remote("reflect", args[0])
        if operation == "chat":
            return llm.chat(list(args[0]), **kwargs)
        return None

    def _fallback(self, operation, args, fallback, kwargs):
        llm = fallback
        if llm is None:
            return None
        try:
            if operation == "classify":
                # 高频分类：熔断/超时时强制走本地规则，绝不再碰远端
                return self._local_classify(args[0], llm)
            if operation == "compose":
                from .llm import compose_script
                return compose_script(args[0])
            if operation == "plan":
                from .llm import plan_narrative
                return plan_narrative(args[0], args[1], kwargs.get("memory_hits"))
            if operation == "reflect":
                from .llm import reflect_on_session
                return reflect_on_session(args[0])
            if operation == "chat":
                return None
        except Exception:
            return None
        return None

    @staticmethod
    def _local_classify(text, llm):
        from .llm import classify_intent
        return classify_intent(text, getattr(llm, "products", None))

    def classify(self, text, *, products=None, fallback=None, timeout=None):
        future = self.submit("classify", text, products=products, fallback=fallback)
        try:
            return future.result(timeout=timeout or self.call_timeout_s)
        except FutureTimeout:
            with self._stat_lock:
                self._stats["timeouts"] += 1
            return self._fallback("classify", (text,), fallback, {})

    def compose(self, payload, *, products=None, fallback=None, timeout=None):
        future = self.submit("compose", payload, products=products, fallback=fallback)
        try:
            return future.result(timeout=timeout or self.call_timeout_s)
        except FutureTimeout:
            with self._stat_lock:
                self._stats["timeouts"] += 1
            return self._fallback("compose", (payload,), fallback, {})

    def shutdown(self, wait=True):
        self._pool.shutdown(wait=wait)

    def snapshot(self):
        with self._stat_lock:
            stats = dict(self._stats)
            inflight = self._inflight
        with self._cache_lock:
            cache_size = len(self._cache)
        return {
            **stats,
            "inflight": inflight,
            "cacheSize": cache_size,
            "cacheSizeMax": self.cache_size,
            "cacheTtlSec": self.cache_ttl_s,
            "maxWorkers": self.max_workers,
            "circuit": self._breaker.snapshot(),
            "engine": "async pool + LRU cache + circuit breaker",
        }


class _ImmediateFuture:

    def __init__(self, value):
        self._value = value

    def result(self, timeout=None):
        return self._value

    def done(self):
        return True

    def add_done_callback(self, fn):
        try:
            fn(self)
        except Exception:
            pass
        return self


__all__ = ["AsyncLLMExecutor", "CircuitBreaker", "CircuitState"]
