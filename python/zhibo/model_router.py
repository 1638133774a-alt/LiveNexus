from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .util import now_ms


@dataclass
class ModelSpec:
    model: str
    provider: str = "deepseek"
    base_url: str = "https://api.deepseek.com"
    tier: str = "standard"
    cost_per_1k_input: float = 0.0
    cost_per_1k_output: float = 0.0
    timeout_sec: float = 15.0
    strengths: List[str] = field(default_factory=list)

    def to_dict(self):
        return {
            "model": self.model, "provider": self.provider, "baseUrl": self.base_url,
            "tier": self.tier, "costPer1kInput": self.cost_per_1k_input,
            "costPer1kOutput": self.cost_per_1k_output, "timeoutSec": self.timeout_sec,
            "strengths": self.strengths,
        }


DEFAULT_ROUTES = {
    "classify": ["deepseek-chat", "local-rules"],
    "compose": ["deepseek-chat", "local-rules"],
    "plan": ["deepseek-chat", "local-rules"],
    "reflect": ["deepseek-reasoner", "deepseek-chat", "local-rules"],
    "chat": ["deepseek-chat", "local-rules"],
    "judge": ["deepseek-reasoner", "deepseek-chat"],
}

DEFAULT_MODELS = {
    "deepseek-chat": ModelSpec("deepseek-chat", tier="standard", cost_per_1k_input=0.0,
                               cost_per_1k_output=0.0, strengths=["通用", "低延迟"]),
    "deepseek-reasoner": ModelSpec("deepseek-reasoner", tier="reasoning", cost_per_1k_input=0.0,
                                   cost_per_1k_output=0.0, strengths=["推理", "归因"]),
    "local-rules": ModelSpec("local-rules", provider="local", base_url="", tier="free",
                             strengths=["离线", "确定性"]),
}


def estimate_tokens(text: str) -> int:
    text = str(text or "")
    # 中文约 1.5 字符/token，英文约 4 字符/token；混合取折中
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = max(0, len(text) - cjk)
    return max(1, int(cjk / 1.5 + other / 4 + 1))


class CircuitBreaker:
    def __init__(self, *, failure_threshold: int = 3, cooldown_sec: float = 30.0):
        self.failure_threshold = failure_threshold
        self.cooldown_sec = cooldown_sec
        self.failures = 0
        self.opened_at = 0.0

    def available(self) -> bool:
        if self.failures < self.failure_threshold:
            return True
        return (time.time() - self.opened_at) >= self.cooldown_sec

    def success(self):
        self.failures = 0
        self.opened_at = 0.0

    def failure(self):
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.opened_at = time.time()

    def snapshot(self):
        return {"failures": self.failures, "open": self.failures >= self.failure_threshold,
                "openForSec": round(max(0.0, time.time() - self.opened_at), 1) if self.opened_at else 0}


class ModelRouter:
    def __init__(self, *, routes: Optional[dict] = None, models: Optional[dict] = None,
                 emit=None):
        self.models = {**DEFAULT_MODELS, **(models or {})}
        self.routes = {**DEFAULT_ROUTES, **(routes or {})}
        env_routes = os.environ.get("ZHIBO_MODEL_ROUTES")
        if env_routes:
            try:
                self.routes.update(json.loads(env_routes))
            except json.JSONDecodeError:
                pass
        self.emit = emit if callable(emit) else (lambda *_: None)
        self._breakers = {name: CircuitBreaker() for name in self.models}
        self._lock = threading.RLock()
        self.usage: List[dict] = []
        self._cost = 0.0
        self._calls = 0

    def route(self, task: str) -> List[ModelSpec]:
        names = self.routes.get(task) or self.routes.get("chat") or ["local-rules"]
        specs = []
        for name in names:
            spec = self.models.get(name)
            if spec:
                specs.append(spec)
        return specs

    def call(self, task: str, messages: List[dict], *, invoker: Callable,
             temperature: float = 0.7, max_tokens: int = 1024, trace_id: Optional[str] = None,
             **kwargs) -> dict:
        """按路由链调用，失败自动降级；返回 {ok, text, model, attempts, fallback, error}。"""
        specs = self.route(task)
        attempts = []
        last_error = ""
        prompt_chars = sum(len(str(m.get("content", ""))) for m in messages)
        for index, spec in enumerate(specs):
            breaker = self._breakers.setdefault(spec.model, CircuitBreaker())
            if not breaker.available():
                attempts.append({"model": spec.model, "skipped": "circuit_open"})
                continue
            started = time.perf_counter()
            try:
                result = invoker(spec, messages, {"temperature": temperature,
                                                  "max_tokens": max_tokens, **kwargs})
                elapsed = round((time.perf_counter() - started) * 1000, 2)
                if result is None:
                    raise RuntimeError("模型无返回")
                text = result if isinstance(result, str) else str(result.get("text") or result.get("content") or "")
                if not text:
                    raise RuntimeError("模型返回空文本")
                breaker.success()
                record = self._record(task, spec, prompt_chars, text, elapsed,
                                     fallback=index > 0, ok=True, trace_id=trace_id)
                return {"ok": True, "text": text, "model": spec.model,
                        "attempts": attempts + [{"model": spec.model, "elapsedMs": elapsed, "ok": True}],
                        "fallback": index > 0, "usage": record}
            except Exception as error:
                elapsed = round((time.perf_counter() - started) * 1000, 2)
                breaker.failure()
                last_error = str(error)
                attempts.append({"model": spec.model, "elapsedMs": elapsed, "ok": False, "error": str(error)})
        self._record(task, specs[0] if specs else ModelSpec("local-rules"), prompt_chars,
                     "", 0, fallback=True, ok=False, trace_id=trace_id, error=last_error)
        return {"ok": False, "text": "", "model": "", "attempts": attempts,
                "fallback": True, "error": last_error or "无可用模型"}

    def _record(self, task, spec, prompt_chars, output_text, elapsed_ms, *, fallback,
                ok, trace_id=None, error=""):
        prompt_tokens = estimate_tokens_by_chars(prompt_chars)
        completion_tokens = estimate_tokens(output_text) if output_text else 0
        cost = (prompt_tokens / 1000.0) * spec.cost_per_1k_input + \
               (completion_tokens / 1000.0) * spec.cost_per_1k_output
        record = {
            "id": f"LLM-{now_ms()}-{len(self.usage) % 10000:04d}", "task": task,
            "model": spec.model, "provider": spec.provider, "ok": bool(ok),
            "promptTokens": prompt_tokens, "completionTokens": completion_tokens,
            "cost": round(cost, 6), "latencyMs": elapsed_ms, "fallback": bool(fallback),
            "traceId": trace_id, "error": error or "", "at": now_ms(),
        }
        with self._lock:
            self.usage.insert(0, record)
            del self.usage[1000:]
            self._cost += cost
            self._calls += 1
        self.emit("llm.call", record)
        return record

    def set_routes(self, routes: dict):
        with self._lock:
            self.routes.update({k: list(v) for k, v in (routes or {}).items()})
        return self.routes

    def record_external(self, record: dict):
        """记录由外部 LLM 客户端完成的一次调用（用于统一成本账本）。"""
        if not isinstance(record, dict):
            return None
        task = str(record.get("task") or "chat")
        model = str(record.get("model") or "deepseek-chat")
        spec = self.models.get(model) or ModelSpec(model)
        prompt_tokens = estimate_tokens_by_chars(int(record.get("promptChars") or 0))
        completion_tokens = estimate_tokens(str(record.get("output") or ""))
        cost = (prompt_tokens / 1000.0) * spec.cost_per_1k_input + \
               (completion_tokens / 1000.0) * spec.cost_per_1k_output
        item = {
            "id": f"LLM-{now_ms()}-{len(self.usage) % 10000:04d}", "task": task,
            "model": model, "provider": spec.provider,
            "ok": bool(record.get("ok")), "promptTokens": prompt_tokens,
            "completionTokens": completion_tokens, "cost": round(cost, 6),
            "latencyMs": record.get("latencyMs") or 0, "fallback": False,
            "traceId": record.get("traceId"), "error": record.get("error") or "",
            "at": now_ms(),
        }
        with self._lock:
            self.usage.insert(0, item)
            del self.usage[1000:]
            self._cost += cost
            self._calls += 1
        self.emit("llm.call", item)
        return item

    def snapshot(self) -> dict:
        with self._lock:
            by_model = {}
            for row in self.usage:
                key = row["model"]
                by_model.setdefault(key, {"calls": 0, "tokens": 0, "cost": 0.0, "failures": 0})
                by_model[key]["calls"] += 1
                by_model[key]["tokens"] += row["promptTokens"] + row["completionTokens"]
                by_model[key]["cost"] += row["cost"]
                if not row["ok"]:
                    by_model[key]["failures"] += 1
            return {
                "routes": {k: [s.model for s in self.route(k)] for k in self.routes},
                "models": [m.to_dict() for m in self.models.values()],
                "calls": self._calls,
                "cost": round(self._cost, 6),
                "byModel": by_model,
                "breakers": {name: b.snapshot() for name, b in self._breakers.items()},
                "recent": self.usage[:20],
            }


def estimate_tokens_by_chars(chars: int) -> int:
    return max(1, int(chars / 2.2 + 1))


__all__ = ["ModelSpec", "ModelRouter", "CircuitBreaker", "estimate_tokens", "DEFAULT_ROUTES"]
