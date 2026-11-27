from __future__ import annotations

import errno
import json
import math
import os
import queue
import selectors
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from zhibo.orchestrator import ZhiboRuntime
from zhibo.room import MultiRoomRuntime
from zhibo.auth import AuthManager, AuthError
from zhibo.mcp_gateway import MCPGateway, A2AService
from zhibo import boot

HOST = os.environ.get("HOST") or "127.0.0.1"
PORT = int(os.environ.get("PORT") or 4173)
PUBLIC_DIR = os.path.realpath(os.path.join(SCRIPT_DIR, os.pardir, "public"))
MAX_BODY_BYTES = 1024 * 1024
PING_INTERVAL_S = 20.0
CLIENT_QUEUE_SIZE = 2000

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".ico": "image/x-icon",
}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _js_round(value) -> int:
    return int(math.floor(float(value) + 0.5))


def _dumps(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, allow_nan=True)


_hub_lock = threading.Lock()
_clients = set()
_event_seq = 0
SERVER_STARTED_AT = _now_ms()


class _SseClient:
    __slots__ = ("queue", "done")

    def __init__(self):
        self.queue = queue.Queue(maxsize=CLIENT_QUEUE_SIZE)
        self.done = threading.Event()

    def signal_stop(self):
        try:
            self.queue.put_nowait(None)
        except queue.Full:
            pass


def broadcast(event_type, payload=None):
    global _event_seq
    try:
        with _hub_lock:
            _event_seq += 1
            frame = {"seq": _event_seq, "type": event_type, "payload": payload, "at": _now_ms()}
            data = f"event: {event_type}\ndata: {_dumps(frame)}\n\n".encode("utf-8")
            dead = []
            for client in _clients:
                try:
                    client.queue.put_nowait(data)
                except queue.Full:
                    dead.append(client)
            for client in dead:
                _clients.discard(client)
                client.signal_stop()
    except Exception:
        pass


# 多房间控制平面：每个 room_id 一个独立引擎实例；全局只共享租户配置、
# 平台客户端、LLM 执行器与持久化。runtime 作为兼容别名指向当前活跃房间。
control = MultiRoomRuntime(emit=broadcast, seed=True, auto_simulate=True)


class _RuntimeProxy:

    def __getattr__(self, name):
        return getattr(control.runtime, name)

    def __setattr__(self, name, value):
        setattr(control.runtime, name, value)


runtime = _RuntimeProxy()

AUTH = AuthManager()
MCP_GATEWAY = MCPGateway(runtime)
A2A_SERVICE = A2AService(runtime, base_url=f"http://{HOST}:{PORT}")


def _full_state():
    state = runtime.snapshot()
    state["rooms"] = control.listRooms()
    state["meta"]["activeRoomId"] = control.active_room_id
    state["actions"] = control.action_gateway.snapshot()
    state["approvals"] = control.approval_queue.snapshot()
    state["alerts"] = control.list_alerts(limit=20)
    state["abExperiments"] = control.listAB()
    state["auth"] = AUTH.snapshot()
    try:
        state["ops"] = runtime.ops.snapshot()
    except Exception:
        state["ops"] = {}
    try:
        state["enhanced"] = {
            "skills": runtime.skills.snapshot(),
            "rag": runtime.rag.snapshot(),
            "rails": runtime.rails.snapshot(),
            "memoryStream": runtime.memoryStream.snapshot(),
            "tasks": runtime.tasks.snapshot(),
            "workflows": runtime.listWorkflows(limit=10),
            "models": runtime.modelRouter.snapshot(),
            "realtime": runtime.realtime.snapshot(),
            "asr": runtime.asr.snapshot(),
        }
    except Exception:
        state["enhanced"] = {}
    try:
        from zhibo.persistence import StorageBackendInfo
        state["storageBackends"] = StorageBackendInfo.list()
    except Exception:
        state["storageBackends"] = []
    return state


_acceptance_cache = None
_acceptance_at = 0
_acceptance_lock = threading.Lock()
_shutdown_once = threading.Event()

_STAGE_LABELS = {
    "prep": "开播前", "ready": "待开播", "live": "直播中",
    "paused": "已暂停", "ended": "已收场", "reviewed": "已复盘",
}


def _stage_label(stage):
    return _STAGE_LABELS.get(stage, stage or "未知")


def _health_probe(label, category, probe, hint=""):
    started = time.perf_counter()
    try:
        info = probe() or {}
        status = info.get("status") or "ok"
        detail = info.get("detail") or "可用"
        metric = info.get("metric") or ""
    except Exception as error:
        status = "fail"
        detail = str(error) or "检查失败"
        metric = ""
    return {
        "label": label,
        "category": category,
        "status": status,
        "detail": detail,
        "metric": metric,
        "hint": hint,
        "latencyMs": round((time.perf_counter() - started) * 1000, 2),
    }


def _health_report(clients=0):
    checks = []
    checks.append(_health_probe(
        "运行时内核", "内核",
        lambda: {"detail": f"Python {sys.version.split()[0]} / 标准库单进程", "metric": "online"},
        "无第三方包依赖，审计路径清晰。",
    ))

    def state_probe():
        state = runtime.snapshot()
        return {
            "detail": f"{len(state.get('agents') or [])} 个智能体 / "
                      f"{len(state.get('decisions') or [])} 条决策 / 阶段 {_stage_label(state.get('session', {}).get('stage'))}",
            "metric": "state.ok",
        }
    checks.append(_health_probe("状态快照", "内核", state_probe,
                                "state 接口能完整装配当前房间的运行现场。"))

    def tool_probe():
        rows = runtime.registry.list()
        risky = sum(1 for row in rows if (getattr(row, "spec", row) or {}).get("riskLevel") in ("high", "critical"))
        return {"detail": f"{len(rows)} 个自描述工具 / {risky} 个高风险入口", "metric": f"{len(rows)} tools"}
    checks.append(_health_probe("工具注册表", "能力", tool_probe,
                                "高风险工具必须携带有效审批。"))

    def skill_probe():
        rows = runtime.skills.list()
        return {"detail": f"{len(rows)} 个技能可渐进披露", "metric": f"{len(rows)} skills"}
    checks.append(_health_probe("技能库", "能力", skill_probe,
                                "元数据、正文、引用三层加载均可追溯。"))

    def rag_probe():
        snap = runtime.rag.snapshot()
        return {
            "detail": f"{snap.get('documents', 0)} 个文档 / {snap.get('chunks', 0)} 个切片 / 阈值 {snap.get('threshold', '--')}",
            "metric": f"{snap.get('chunks', 0)} chunks",
        }
    checks.append(_health_probe("知识库检索", "能力", rag_probe,
                                "无依据时拒答，引用必须可回溯。"))

    def bus_probe():
        return {
            "detail": f"{len(runtime.agentList)} 个在线节点 / {len(runtime.bus.log)} 条总线消息",
            "metric": f"{len(runtime.bus.log)} msgs",
        }
    checks.append(_health_probe("协同总线", "协同", bus_probe,
                                "A2A 信封带 trace_id，消息可按角色改投。"))

    def guard_probe():
        result = runtime.guardrails.inspect_script("这款茶来自核心产区，价格以直播间页面为准。", None)
        return {
            "detail": "安全基线通过" if result.get("pass") else "安全基线发现异常",
            "metric": "rails.ok" if result.get("pass") else "rails.check",
            "status": "ok" if result.get("pass") else "warn",
        }
    checks.append(_health_probe("安全护栏", "安全", guard_probe,
                                "输入、输出与工具三层护栏共用同一套规则。"))

    def mcp_probe():
        result = MCP_GATEWAY.tools_list()
        return {"detail": f"{len(result.get('tools') or [])} 个工具可通过 MCP 调用", "metric": "mcp.ok"}
    checks.append(_health_probe("MCP 出口", "协议", mcp_probe,
                                "外部 Agent 可按标准 JSON-RPC 调用。"))

    def a2a_probe():
        card = A2A_SERVICE.agent_card()
        return {"detail": f"{len(card.get('skills') or [])} 个技能已写入 AgentCard", "metric": "a2a.ok"}
    checks.append(_health_probe("A2A 发现", "协议", a2a_probe,
                                "AgentCard 可被外部编排器发现。"))

    def db_probe():
        snap = runtime.persistence.snapshot()
        return {
            "detail": f"{snap.get('sessions', 0)} 场会话 / {snap.get('decisions', 0)} 条决策 / {snap.get('metricsPoints', 0)} 个指标点",
            "metric": "sqlite.ok",
        }
    checks.append(_health_probe("本地持久化", "存储", db_probe,
                                "会话、决策、指标与凭证都落盘。"))

    checks.append(_health_probe(
        "实时通道", "协同",
        lambda: {"detail": f"{clients} 个 SSE 客户端在线", "metric": f"{clients} clients"},
        "浏览器与 OBS 提词器通过同一条事件流接收更新。",
    ))

    failed = [row for row in checks if row["status"] == "fail"]
    warned = [row for row in checks if row["status"] == "warn"]
    overall = "fail" if failed else ("warn" if warned else "ok")
    db = runtime.persistence.snapshot()
    rag = runtime.rag.snapshot()
    return {
        "ok": overall != "fail",
        "status": overall,
        "name": "zhibo-hub",
        "stage": _stage_label(runtime.session.get("stage")),
        "mode": "local-deterministic",
        "uptimeSec": _js_round((_now_ms() - SERVER_STARTED_AT) / 1000),
        "clients": clients,
        "rooms": len(control.listRooms() or []),
        "activeRoomId": control.active_room_id,
        "summary": {
            "total": len(checks),
            "ok": len([row for row in checks if row["status"] == "ok"]),
            "warn": len(warned),
            "fail": len(failed),
        },
        "stats": {
            "agents": len(runtime.agentList),
            "decisions": len(runtime.decisions or []),
            "tools": len(runtime.registry.list()),
            "skills": len(runtime.skills.list()),
            "documents": rag.get("documents", 0),
            "chunks": rag.get("chunks", 0),
            "busMessages": len(runtime.bus.log),
            "sessions": db.get("sessions", 0),
            "decisionsPersisted": db.get("decisions", 0),
            "metricsPoints": db.get("metricsPoints", 0),
        },
        "checks": checks,
        "endpoints": [
            {"label": "健康摘要", "method": "GET", "path": "/api/health", "purpose": "给负载均衡与监控用的轻量 JSON"},
            {"label": "体检报告", "method": "GET", "path": "/api/health/report", "purpose": "本页使用的完整检查结果"},
            {"label": "全量状态", "method": "GET", "path": "/api/state", "purpose": "当前房间的完整运行现场"},
            {"label": "系统验收", "method": "GET", "path": "/api/acceptance", "purpose": "20 项产品内验收探针"},
            {"label": "实时事件", "method": "GET", "path": "/api/events", "purpose": "SSE 事件流，供页面与提词器订阅"},
            {"label": "MCP", "method": "POST", "path": "/mcp", "purpose": "外部 Agent 的工具调用入口"},
            {"label": "A2A 发现", "method": "GET", "path": "/.well-known/agent-card.json", "purpose": "外部编排器读取 AgentCard"},
        ],
        "notes": [
            "本页用于人工巡检，机器监控只读 /api/health 即可。",
            "体检不会自动触发系统验收，避免在直播中运行重探针。",
            "所有检查均在当前进程内完成，不向外部平台发送消息。",
        ],
        "at": _now_ms(),
    }


def _send_json(handler, status, body):
    data = _dumps(body).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def _fail(handler, status, message, code="BAD_REQUEST"):
    _send_json(handler, status, {"ok": False, "error": {"message": message, "code": code}})


def _read_body(handler):
    transfer_encoding = (handler.headers.get("Transfer-Encoding") or "").lower()
    if "chunked" in transfer_encoding:
        chunks = []
        size = 0
        while True:
            line = handler.rfile.readline(64).strip()
            if not line:
                break
            try:
                length = int(line.split(b";")[0], 16)
            except ValueError:
                raise RuntimeError("请求体不是有效 JSON")
            if length == 0:
                handler.rfile.readline(4)
                break
            size += length
            if size > MAX_BODY_BYTES:
                raise RuntimeError("请求体过大")
            chunks.append(handler.rfile.read(length))
            handler.rfile.readline(2)
        raw = b"".join(chunks)
    else:
        try:
            length = int(handler.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            remaining = MAX_BODY_BYTES
            while remaining > 0:
                chunk = handler.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            raise RuntimeError("请求体过大")
        raw = handler.rfile.read(length) if length > 0 else b""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RuntimeError("请求体不是有效 JSON")
    return parsed if isinstance(parsed, dict) else {}


def _await_future(value, timeout=120.0):
    if hasattr(value, "result") and callable(getattr(value, "result")):
        return value.result(timeout=timeout)
    return value


def _serve_static(handler, pathname):
    aliases = {
        "/": "welcome.html",
        "/app": "index.html",
        "/health": "health.html",
        "/teleprompter": "teleprompter.html",
        "/copilot": "copilot.html",
    }
    relative = aliases.get(pathname.rstrip("/") or "/")
    if not relative:
        relative = unquote(pathname.lstrip("/"))
    target = os.path.realpath(os.path.join(PUBLIC_DIR, relative))
    if target != PUBLIC_DIR and not target.startswith(PUBLIC_DIR + os.sep):
        return _fail(handler, 403, "禁止访问")
    try:
        if not os.path.isfile(target):
            raise OSError("not a file")
        with open(target, "rb") as handle:
            data = handle.read()
        ext = os.path.splitext(target)[1].lower()
        handler.send_response(200)
        handler.send_header("Content-Type", MIME.get(ext, "application/octet-stream"))
        handler.send_header("Cache-Control", "no-store" if ext == ".html" else "no-cache")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return
    except OSError:
        pass
    if not os.path.splitext(pathname)[1]:
        fallback = os.path.join(PUBLIC_DIR, "index.html")
        try:
            with open(fallback, "rb") as handle:
                data = handle.read()
            handler.send_response(200)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        except OSError:
            pass
    return _fail(handler, 404, "资源不存在", "NOT_FOUND")


def _run_acceptance():
    global _acceptance_cache, _acceptance_at
    from zhibo.acceptance import run_acceptance

    with _acceptance_lock:
        isolated = ZhiboRuntime(emit=lambda *_: None, seed=True, auto_simulate=False)
        report = run_acceptance(isolated, stress_events=800)
        _acceptance_cache = report
        _acceptance_at = _now_ms()
        return report


def _handle_api_get(handler, pathname, query):
    if pathname == "/api/health" and handler.command == "GET":
        return _send_json(handler, 200, {
            "ok": True,
            "name": "zhibo-hub",
            "stage": runtime.session["stage"],
            "uptimeSec": _js_round((_now_ms() - SERVER_STARTED_AT) / 1000),
            "clients": len(_clients),
            "mode": "local-deterministic",
            "report": "/api/health/report",
            "page": "/health",
        })
    if pathname == "/api/health/report" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "report": _health_report(len(_clients))})
    if pathname == "/api/state":
        return _send_json(handler, 200, {"ok": True, "state": _full_state()})
    if pathname == "/api/events" and handler.command == "GET":
        return _handle_events(handler)
    if pathname == "/api/trace/" and handler.command == "GET":
        return _fail(handler, 400, "缺少 trace id")
    if pathname.startswith("/api/trace/") and handler.command == "GET":
        trace_id = unquote(pathname[len("/api/trace/"):])
        trace = runtime.tracer.summary(runtime.tracer.get(trace_id))
        if not trace:
            return _fail(handler, 404, "Trace 不存在", "NOT_FOUND")
        decisions = [d for d in runtime.decisions if d.get("traceId") == trace_id]
        return _send_json(handler, 200, {"ok": True, "trace": trace, "decisions": decisions})
    if pathname == "/api/acceptance" and handler.command == "GET":
        force = query.get("force") == "1"
        if not force and _acceptance_cache and _now_ms() - _acceptance_at < 60000:
            return _send_json(handler, 200, {"ok": True, "cached": True, "report": _acceptance_cache})
        try:
            report = _run_acceptance()
        except ModuleNotFoundError:
            return _fail(handler, 500, "验收探针模块不可用", "ACCEPTANCE_UNAVAILABLE")
        return _send_json(handler, 200, {"ok": True, "cached": False, "report": report})
    if pathname == "/api/history/sessions" and handler.command == "GET":
        sessions = runtime.persistence.list_sessions(limit=int(query.get("limit") or 20))
        return _send_json(handler, 200, {"ok": True, "sessions": sessions})
    if pathname.startswith("/api/history/sessions/") and handler.command == "GET":
        session_id = unquote(pathname[len("/api/history/sessions/"):])
        detail = runtime.persistence.get_session(session_id)
        if detail is None:
            return _fail(handler, 404, "会话不存在", "NOT_FOUND")
        decisions = runtime.persistence.get_decisions(session_id, limit=40)
        metrics = runtime.persistence.get_metrics_history(session_id, limit=60)
        chat = runtime.persistence.get_chat_log(session_id, limit=60)
        return _send_json(handler, 200, {"ok": True, "session": detail, "decisions": decisions, "metrics": metrics, "chat": chat})
    if pathname.startswith("/api/profile/") and handler.command == "GET":
        user = unquote(pathname[len("/api/profile/"):])
        profile = runtime.userProfile.route(user)
        return _send_json(handler, 200, {"ok": True, "profile": profile})
    if pathname == "/api/llm/config" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "config": runtime.getLlmConfig()})
    if pathname == "/api/integration" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "integration": runtime.statusIntegration()})
    if pathname == "/api/replay/status" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "replay": runtime.replayControl("status")})
    if pathname == "/api/memory/episodes" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "episodes": runtime.persistence.list_episodes(limit=int(query.get("limit") or 50))})
    if pathname == "/api/profiles" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "profiles": runtime.persistence.list_profiles(limit=int(query.get("limit") or 100))})
    if pathname == "/api/ingest/events" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "total": runtime.persistence.snapshot().get("ingestEvents", 0)})
    if pathname == "/api/report/export" and handler.command == "GET":
        fmt = query.get("format") or "markdown"
        report = runtime.exportReport(fmt=fmt)
        # 下载场景：返回原始文件内容
        data = report["content"].encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", report["mime"])
        handler.send_header("Content-Disposition", f'attachment; filename="{report["filename"]}"')
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    if pathname == "/api/rooms" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "rooms": control.listRooms(),
                                          "activeRoomId": control.active_room_id})
    if pathname == "/api/copilot/sidecar" and handler.command == "GET":
        card = control.sidecar(query.get("roomId"))
        return _send_json(handler, 200, {"ok": True, "card": card})
    if pathname == "/api/copilot/shadow" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "report": control.shadowReport(query.get("roomId"))})
    if pathname == "/api/copilot/plan" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "plan": control.nextPlan(query.get("roomId"))})
    if pathname == "/api/actions" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "actions": control.action_gateway.snapshot()})
    if pathname == "/api/approvals" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "approvals": control.approval_queue.snapshot()})
    if pathname == "/api/alerts" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "alerts": control.list_alerts(limit=100)})
    if pathname == "/api/ab" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "experiments": control.listAB()})
    if pathname == "/api/storage/backends" and handler.command == "GET":
        from zhibo.persistence import StorageBackendInfo
        return _send_json(handler, 200, {"ok": True, "backends": StorageBackendInfo.list()})
    if pathname == "/api/auth/me" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "principal": getattr(handler, "principal", None),
                                          "auth": AUTH.snapshot()})
    if pathname == "/api/ops/overview" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "overview": runtime.ops.dashboard()})
    if pathname == "/api/ops/runbook" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "runbook": runtime.ops.runbook()})
    if pathname == "/api/ops/inbox" and handler.command == "GET":
        rows = runtime.ops.list_comments(
            status=query.get("status") or "all",
            priority=query.get("priority") or "all",
            limit=int(query.get("limit") or 50),
        )
        return _send_json(handler, 200, {"ok": True, "comments": rows,
                                          "stats": runtime.ops.comment_stats()})
    if pathname == "/api/ops/handovers" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "handovers": runtime.ops.list_handovers(
            limit=int(query.get("limit") or 20))})
    if pathname.startswith("/api/ops/handovers/") and handler.command == "GET":
        hid = unquote(pathname[len("/api/ops/handovers/"):])
        rows = [r for r in runtime.ops.list_handovers(limit=100) if r["id"] == hid]
        if not rows:
            return _fail(handler, 404, "交接班记录不存在", "NOT_FOUND")
        return _send_json(handler, 200, {"ok": True, "handover": rows[0]})
    if pathname == "/api/ops/products" and handler.command == "GET":
        return _send_json(handler, 200, {
            "ok": True, "products": runtime.products,
            "count": len(runtime.products),
            "dataHealth": runtime.ops.data_health(),
        })
    if pathname == "/api/ops/archives" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "archives": runtime.ops.list_archives(
            limit=int(query.get("limit") or 20))})
    if pathname == "/api/ops/data" and handler.command == "GET":
        return _send_json(handler, 200, {
            "ok": True, "health": runtime.ops.data_health(),
            "commerce": runtime.ops.commerce_snapshot(),
            "integration": runtime.statusIntegration(),
        })
    if pathname == "/api/ops/export" and handler.command == "GET":
        result = runtime.ops.export(
            query.get("type") or "runbook",
            query.get("format") or "md",
            item_id=query.get("id") or "",
        )
        data = result["content"].encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", result["mime"])
        handler.send_header("Content-Disposition", f'attachment; filename="{result["filename"]}"')
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    if pathname == "/api/skills" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "skills": runtime.skills.snapshot()})
    if pathname.startswith("/api/skills/") and handler.command == "GET":
        parts = pathname[len("/api/skills/"):].split("/")
        name = unquote(parts[0])
        if len(parts) >= 2 and parts[1] == "references":
            ref = runtime.skills.read_reference(name, query.get("path") or "")
            return _send_json(handler, 200, {"ok": True, "reference": ref})
        return _send_json(handler, 200, {"ok": True, "skill": runtime.skills.load(name)})
    if pathname == "/api/rag/index" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "index": runtime.rag.snapshot()})
    if pathname == "/api/rails" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "rails": runtime.rails.snapshot()})
    if pathname == "/api/memory/stream" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "memory": runtime.memoryStream.snapshot(),
                                         "timeline": runtime.memoryStream.timeline(20)})
    if pathname == "/api/tasks" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "tasks": runtime.tasks.snapshot()})
    if pathname.startswith("/api/tasks/") and handler.command == "GET":
        task_id = unquote(pathname[len("/api/tasks/"):])
        task = runtime.tasks.get(task_id)
        if not task:
            return _fail(handler, 404, "任务不存在", "NOT_FOUND")
        return _send_json(handler, 200, {"ok": True, "task": task})
    if pathname.startswith("/api/artifacts/") and handler.command == "GET":
        artifact_id = unquote(pathname[len("/api/artifacts/"):])
        artifact = runtime.tasks.get_artifact(artifact_id)
        if not artifact:
            return _fail(handler, 404, "产物不存在", "NOT_FOUND")
        return _send_json(handler, 200, {"ok": True, "artifact": artifact})
    if pathname == "/api/workflows" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "workflows": runtime.listWorkflows(limit=30),
                                         "graphs": [runtime.workflows.graph(g) for g in runtime.workflows.graphs]})
    if pathname.startswith("/api/workflows/") and handler.command == "GET":
        thread_id = unquote(pathname[len("/api/workflows/"):])
        status = runtime.workflowStatus(thread_id)
        if not status:
            return _fail(handler, 404, "工作流不存在", "NOT_FOUND")
        return _send_json(handler, 200, {"ok": True, "workflow": status})
    if pathname == "/api/evals/last" and handler.command == "GET":
        suite = getattr(control.runtime, "_eval_suite", None)
        return _send_json(handler, 200, {"ok": True, "report": suite.last_report if suite else None})
    if pathname == "/api/llm/usage" and handler.command == "GET":
        return _send_json(handler, 200, {"ok": True, "usage": runtime.modelRouter.snapshot()})
    if pathname.startswith("/api/a2a/tasks/") and handler.command == "GET":
        task_id = unquote(pathname[len("/api/a2a/tasks/"):])
        task = A2A_SERVICE.get_task(task_id)
        if not task:
            return _fail(handler, 404, "A2A 任务不存在", "NOT_FOUND")
        return _send_json(handler, 200, {"ok": True, "task": task})
    return None


def _handle_events(handler):
    handler.close_connection = True
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-transform")
    handler.send_header("Connection", "keep-alive")
    handler.send_header("X-Accel-Buffering", "no")
    handler.end_headers()
    try:
        hello = f"event: hello\ndata: {_dumps({'ok': True, 'state': runtime.snapshot()})}\n\n".encode("utf-8")
        handler.wfile.write(hello)
        handler.wfile.flush()
    except OSError:
        return
    client = _SseClient()
    with _hub_lock:
        _clients.add(client)
    writer = threading.Thread(target=_client_writer_loop, args=(handler, client), daemon=True)
    writer.start()
    client.done.wait()
    writer.join(timeout=5)


def _client_writer_loop(handler, client):
    selector = None
    try:
        selector = selectors.DefaultSelector()
        selector.register(handler.connection, selectors.EVENT_READ)
    except (OSError, ValueError):
        if selector is not None:
            selector.close()
        selector = None
    last_ping = time.time()
    try:
        while not client.done.is_set():
            wait = PING_INTERVAL_S - (time.time() - last_ping)
            if selector is not None:
                wait = min(max(wait, 0.0), 0.5)
            item = None
            got_item = False
            try:
                item = client.queue.get(timeout=max(wait, 0.01))
                got_item = True
            except queue.Empty:
                if selector is not None and selector.select(0):
                    break
            if not got_item:
                if time.time() - last_ping >= PING_INTERVAL_S:
                    item = f": ping {_now_ms()}\n\n".encode("utf-8")
                    last_ping = time.time()
                else:
                    continue
            if item is None:
                break
            try:
                handler.wfile.write(item)
                handler.wfile.flush()
            except (OSError, socket.error, ValueError):
                break
    finally:
        if selector is not None:
            selector.close()
        with _hub_lock:
            _clients.discard(client)
        client.done.set()


def _handle_api_post(handler, pathname, body):
    if pathname == "/api/prepare":
        result = runtime.prepare()
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/live/start":
        result = runtime.startLive()
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/live/stop":
        result = runtime.stopLive()
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/live/pause":
        result = runtime.pauseLive()
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/live/resume":
        result = runtime.resumeLive()
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/danmaku":
        future = runtime.ingestDanmaku(
            body.get("text"),
            user=body.get("user"),
            pool=body.get("pool") if body.get("pool") is not None else "manual",
            simulated=bool(body.get("simulated")),
        )
        result = _await_future(future)
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/scenario":
        result = runtime.runScenario(body.get("type"))
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/review":
        result = runtime.review()
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/fault":
        action = body.get("action") if body.get("action") is not None else "offline"
        result = runtime.setAgentFault(body.get("agent"), action)
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/tools/hotplug":
        spec = runtime.hotplugTool(body)
        return _send_json(handler, 200, {"ok": True, "spec": spec, "state": _full_state()})
    if pathname == "/api/tools/remove":
        removed = runtime.removeTool(body.get("name"))
        return _send_json(handler, 200, {"ok": True, "removed": removed, "state": _full_state()})
    if pathname == "/api/tools/call":
        result = runtime.callTool(
            body.get("name"),
            body.get("args") if isinstance(body.get("args"), dict) else {},
            {"traceId": body.get("traceId")},
        )
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/stress":
        events = body.get("events") if body.get("events") is not None else 800
        result = runtime.stressTest(events)
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/chat":
        mode = body.get("mode") if body.get("mode") in ("cmd", "llm") else "cmd"
        result = runtime.chat(body.get("message"), mode=mode)
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/reset":
        global _acceptance_cache, _acceptance_at
        result = runtime.resetSession()
        with _acceptance_lock:
            _acceptance_cache = None
            _acceptance_at = 0
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/memory/cases":
        query_text = body.get("query") or body.get("text") or ""
        method = body.get("method") or "fused"
        limit = int(body.get("limit") or 3)
        if method == "bm25":
            hits = runtime.memory.recall_bm25(query_text, limit)
        elif method == "tfidf":
            hits = runtime.memory.recall_tfidf(query_text, limit)
        else:
            hits = runtime.memory.recall_cases(query_text, limit)
        return _send_json(handler, 200, {"ok": True, "method": method, "hits": hits})
    if pathname == "/api/llm/config":
        config = runtime.updateLlmConfig(body)
        return _send_json(handler, 200, {"ok": True, "config": config})

    if pathname == "/api/ingest/import":
        content = body.get("content") or ""
        if not content and isinstance(body.get("events"), list):
            content = json.dumps(body.get("events"), ensure_ascii=False)
        result = runtime.importData(
            content,
            source=body.get("source") or "import",
            fmt=body.get("format"),
            auto_replay=bool(body.get("autoReplay")),
            speed=float(body.get("speed") or 4.0),
        )
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/replay/control":
        result = runtime.replayControl(
            body.get("action") or "status",
            events=body.get("events"),
            speed=body.get("speed"),
            source=body.get("source") or "import",
        )
        return _send_json(handler, 200, {"ok": True, "replay": result})
    if pathname == "/api/webhook/config":
        config = runtime.updateWebhookConfig(body)
        return _send_json(handler, 200, {"ok": True, "config": config})
    if pathname == "/api/webhook/ingest":
        # 控制台联调端点：跳过签名（内网可信），真实验签由 /webhook/douyin 直连端点承担
        result = runtime.handleWebhook(
            headers=body.get("headers") or {},
            raw_body=body.get("rawBody") or json.dumps(body.get("payload") or {}, ensure_ascii=False),
            encoding_aes_key=body.get("encodingAesKey") or "",
            skip_signature=True,
        )
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/tts":
        result = runtime.ttsControl(
            body.get("action") or "status",
            text=body.get("text"),
            rate=body.get("rate"),
            volume=body.get("volume"),
        )
        return _send_json(handler, 200, {"ok": True, "tts": result})
    if pathname == "/api/products/import":
        result = runtime.importProducts(body.get("products"))
        return _send_json(handler, 200, {"ok": True, "result": result, "state": _full_state()})
    if pathname == "/api/report/build":
        report = runtime.exportReport(fmt=body.get("format") or "markdown")
        return _send_json(handler, 200, {"ok": True, "report": report})
    if pathname == "/api/ops/checklist":
        result = runtime.ops.toggle_check(
            body.get("id") or "", body.get("status") or "done", body.get("note") or "",
        )
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/ops/staff":
        result = runtime.ops.set_staff(body.get("roleKey") or body.get("role") or "",
                                       body.get("name") or "")
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/ops/inbox/assign":
        result = runtime.ops.assign_comment(body.get("id") or "",
                                            body.get("assignee") or "operator")
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/ops/inbox/resolve":
        result = runtime.ops.resolve_comment(
            body.get("id") or "", resolution=body.get("resolution") or "",
            reply=body.get("reply") or "", resolved_by=body.get("by") or "operator",
        )
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/ops/inbox/ignore":
        result = runtime.ops.ignore_comment(
            body.get("id") or "", reason=body.get("reason") or "",
            by=body.get("by") or "operator",
        )
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/ops/inbox/reply":
        result = runtime.ops.reply_draft(body.get("id") or "")
        return _send_json(handler, 200 if result.get("ok") else 404, result)
    if pathname == "/api/ops/handover":
        result = runtime.ops.create_handover(
            note=body.get("note") or "", shift=body.get("shift") or "",
            by=body.get("by") or "operator",
        )
        return _send_json(handler, 200, result)
    if pathname == "/api/ops/products/import":
        try:
            result = runtime.ops.import_products_csv(body.get("csv") or "")
        except Exception as error:
            return _fail(handler, 400, str(error), "PRODUCT_IMPORT_FAILED")
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/ops/data-mode":
        result = runtime.ops.set_data_mode(
            body.get("mode") or "simulation", reset=bool(body.get("reset", True)),
        )
        return _send_json(handler, 200, result)
    if pathname == "/api/ops/commerce/event":
        result = runtime.ops.record_commerce_event(
            body.get("kind") or "order",
            body.get("payload") if isinstance(body.get("payload"), dict) else body,
        )
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    if pathname == "/api/ops/archive":
        result = runtime.ops.archive_session()
        return _send_json(handler, 200, result)
    if pathname == "/api/rooms/create":
        room_id = body.get("roomId") or body.get("room_id")
        if not room_id:
            return _fail(handler, 400, "缺少 roomId")
        try:
            room = control.createRoom(
                room_id, platform=body.get("platform") or "douyin",
                title=body.get("title"), seed=bool(body.get("seed", False)),
                auto_simulate=bool(body.get("autoSimulate", False)),
            )
            return _send_json(handler, 200, {"ok": True, "room": room, "state": _full_state()})
        except Exception as error:
            return _fail(handler, 400, str(error))
    if pathname == "/api/rooms/switch":
        room_id = body.get("roomId") or body.get("room_id")
        try:
            room = control.switchRoom(room_id)
            return _send_json(handler, 200, {"ok": True, "room": room, "state": _full_state()})
        except KeyError as error:
            return _fail(handler, 404, str(error))
    if pathname == "/api/rooms/remove":
        room_id = body.get("roomId") or body.get("room_id")
        try:
            removed = control.removeRoom(room_id)
            return _send_json(handler, 200, {"ok": True, "removed": removed, "state": _full_state()})
        except Exception as error:
            return _fail(handler, 400, str(error))
    if pathname == "/api/copilot/faq":
        question = body.get("question") or ""
        result = control.faq(question, body.get("roomId"))
        return _send_json(handler, 200, {"ok": True, "result": result})
    if pathname == "/api/copilot/adoption":
        result = control.recordAdoption(
            body.get("suggestionId"), adopted=bool(body.get("adopted")),
            room_id=body.get("roomId"), human_action=body.get("humanAction"),
            note=body.get("note") or "", latency_ms=body.get("latencyMs"),
        )
        return _send_json(handler, 200, {"ok": True, "result": result})
    if pathname == "/api/actions/invoke":
        # 永远不信任前端传入的 autoApprove：仅测试环境允许自动通过，生产必须人工审批
        server_auto = bool(os.environ.get("ZHIBO_TEST_MODE") or os.environ.get("PYTEST_CURRENT_TEST"))
        receipt = control.invokeAction(
            body.get("action"), body.get("payload") or {},
            room_id=body.get("roomId"), actor=body.get("actor") or "ai",
            auto_approve=server_auto,
        )
        return _send_json(handler, 200, {"ok": True, "receipt": receipt, "state": _full_state()})
    if pathname == "/api/actions/mode":
        mode = control.setActionMode(body.get("mode"))
        return _send_json(handler, 200, {"ok": True, "mode": mode, "state": _full_state()})
    if pathname == "/api/approvals/approve":
        result = control.approveAction(
            body.get("approvalId"), approver=body.get("approver") or "operator",
            note=body.get("note") or "", execute=bool(body.get("execute", True)),
        )
        return _send_json(handler, 200, {"ok": True, "approval": result, "state": _full_state()})
    if pathname == "/api/approvals/reject":
        result = control.approval_queue.reject(
            body.get("approvalId"), approver=body.get("approver") or "operator",
            note=body.get("note") or "",
        )
        return _send_json(handler, 200, {"ok": True, "approval": result})
    if pathname == "/api/alerts/ack":
        ok = control.ack_alert(body.get("id"))
        return _send_json(handler, 200, {"ok": ok})
    if pathname == "/api/ab/create":
        exp = control.createAB(
            experiment_id=body.get("experiment_id"), room_a=body.get("room_a"),
            room_b=body.get("room_b"), metrics=body.get("metrics"),
        )
        return _send_json(handler, 200, {"ok": True, "experiment": exp})
    if pathname == "/api/skills/run":
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        args = dict(args)
        args.setdefault("_context", {
            "roomId": body.get("roomId"), "taskId": body.get("taskId"),
            "actor": body.get("actor") or "api",
        })
        result = runtime.runSkill(body.get("name"), args,
                                  trace_id=body.get("traceId") or None)
        return _send_json(handler, 200, {"ok": True, "result": result})
    if pathname == "/api/skills/reload":
        result = runtime.skills.reload()
        return _send_json(handler, 200, {"ok": True, "reload": result})
    if pathname == "/api/rag/query":
        result = runtime.ragQuery(body.get("query") or body.get("q") or "",
                                  top_k=int(body.get("topK") or body.get("top_k") or 5),
                                  min_score=float(body.get("minScore") or 0.0))
        return _send_json(handler, 200, {"ok": True, "result": result})
    if pathname == "/api/rag/ingest":
        if body.get("path"):
            result = runtime.rag.add_markdown_file(body.get("path"),
                                                   product_id=body.get("productId"),
                                                   authority=body.get("authority") or "upload")
        else:
            result = runtime.rag.add_document(
                title=body.get("title") or "上传知识", text=body.get("text") or "",
                product_id=body.get("productId"), authority=body.get("authority") or "upload",
                source="api",
            )
        return _send_json(handler, 200, {"ok": True, "result": result})
    if pathname == "/api/workflows/run":
        result = runtime.startWorkflow(body.get("name") or "prepare_show",
                                       body.get("inputs") if isinstance(body.get("inputs"), dict) else {})
        return _send_json(handler, 200, {"ok": True, "workflow": result})
    if pathname == "/api/workflows/resume":
        result = runtime.resumeWorkflow(body.get("threadId") or body.get("thread_id"),
                                        body.get("inputs") if isinstance(body.get("inputs"), dict) else {})
        return _send_json(handler, 200, {"ok": True, "workflow": result})
    if pathname == "/api/evals/run":
        result = runtime.runEval(kinds=body.get("kinds") or None,
                                 limit=int(body.get("limit") or 0) or None)
        return _send_json(handler, 200, {"ok": True, "evals": result})
    if pathname == "/api/rails/check":
        rail = body.get("rail") or "input"
        text = body.get("text") or ""
        if rail == "output":
            result = runtime.rails.check_output(text, context=body.get("context") or {})
        elif rail == "tool":
            result = runtime.rails.check_tool(
                body.get("agent") or "copilot", body.get("tool") or "",
                body.get("args") or {}, risk=body.get("risk") or "low",
                requires_approval=bool(body.get("requiresApproval", False)),
            )
        else:
            result = runtime.rails.check_input(text)
        return _send_json(handler, 200, {"ok": True, "rail": rail, "result": result.to_dict()})
    if pathname == "/api/tasks/create":
        detail = dict(body.get("payload") or {})
        detail["priority"] = body.get("priority") or "normal"
        task = runtime.tasks.create(
            title=body.get("title") or "未命名任务",
            kind=body.get("kind") or "manual", room_id=body.get("roomId") or "main",
            owner=body.get("actor") or "api", detail=detail,
            trace_id=body.get("traceId") or None,
        )
        return _send_json(handler, 200, {"ok": True, "task": task})
    if pathname.startswith("/api/tasks/") and pathname.endswith("/cancel"):
        task_id = unquote(pathname[len("/api/tasks/"):-len("/cancel")])
        result = runtime.tasks.cancel(task_id, reason=body.get("reason") or "")
        return _send_json(handler, 200, {"ok": True, "task": result})
    if pathname.startswith("/api/tasks/") and pathname.endswith("/artifacts"):
        task_id = unquote(pathname[len("/api/tasks/"):-len("/artifacts")])
        meta = dict(body.get("meta") or {})
        if body.get("uri"):
            meta["uri"] = body.get("uri")
        artifact = runtime.tasks.add_artifact(
            task_id, body.get("content") or "",
            kind=body.get("kind") or "document",
            title=body.get("title") or "产物", meta=meta,
        )
        return _send_json(handler, 200, {"ok": True, "artifact": artifact})
    if pathname == "/api/realtime/speech":
        result = runtime.speechControl(
            body.get("action") or "status", body.get("text"),
            priority=body.get("priority") or 5,
            interruptible=bool(body.get("interruptible", True)),
            reason=body.get("reason") or "",
        )
        return _send_json(handler, 200, {"ok": True, "speech": result})
    if pathname == "/api/asr/feed":
        result = runtime.asrFeed(body.get("text") or "", speaker=body.get("speaker") or "speaker-1",
                                 flush=not bool(body.get("final", True)))
        return _send_json(handler, 200, {"ok": True, "asr": result})
    if pathname == "/api/clip/plan":
        result = runtime.clipPlan(body.get("text") or "",
                                  max_clips=int(body.get("maxClips") or 5))
        return _send_json(handler, 200, {"ok": True, "clips": result})
    if pathname == "/api/llm/routes":
        routes = body.get("routes") if isinstance(body.get("routes"), dict) else {}
        if routes:
            runtime.modelRouter.set_routes(routes)
            for key, value in routes.items():
                if isinstance(value, list):
                    value = value[0]
                runtime.llm.routes[key] = value
        return _send_json(handler, 200, {"ok": True, "routes": runtime.modelRouter.snapshot()})
    if pathname == "/api/a2a/message":
        result = A2A_SERVICE.send(body)
        return _send_json(handler, 200 if result.get("ok") else 400, result)
    return _fail(handler, 404, "接口不存在", "NOT_FOUND")


def _read_raw_body_text(handler):
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length > MAX_BODY_BYTES:
        raise RuntimeError("请求体过大")
    raw = handler.rfile.read(length) if length > 0 else b""
    return raw.decode("utf-8", errors="replace")


def _handle_raw_webhook(handler, pathname):
    source = pathname.rsplit("/", 1)[-1] or "douyin"
    try:
        raw = _read_raw_body_text(handler)
    except RuntimeError as error:
        return _fail(handler, 400, str(error), "BODY_TOO_LARGE")
    # 临时切换 source，处理完恢复（避免污染其他来源统计）
    previous_source = runtime.webhookReceiver.source
    runtime.webhookReceiver.source = source
    try:
        encoding_key = os.environ.get("ZHIBO_WEBHOOK_AES_KEY", "") or ""
        result = runtime.handleWebhook(
            headers=dict(handler.headers.items()),
            raw_body=raw,
            encoding_aes_key=encoding_key,
        )
    finally:
        if runtime.webhookReceiver is not None:
            runtime.webhookReceiver.source = previous_source
    status = 200 if result.get("ok") else 400
    return _send_json(handler, status, result)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "zhibo"
    _resp_started = False

    def log_message(self, fmt, *args):
        return

    def send_response_only(self, code, message=None):
        self._resp_started = True
        super().send_response_only(code, message)

    def handle_expect_100(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > MAX_BODY_BYTES:
            self.close_connection = True
            try:
                _fail(self, 400, "请求体过大")
            except OSError:
                pass
            return False
        return super().handle_expect_100()

    def _dispatch(self):
        parsed = urlparse(self.path or "/")
        pathname = parsed.path
        query = {}
        if parsed.query:
            for pair in parsed.query.split("&"):
                key, _, value = pair.partition("=")
                query.setdefault(unquote(key), unquote(value))
        method = self.command
        try:
            # 公开的 AgentCard（A2A 发现）
            if pathname in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
                return _send_json(self, 200, A2A_SERVICE.agent_card())
            # 平台直连 Webhook：直接读取平台发来的原始 headers 与 body
            if pathname.startswith("/webhook/") and method == "POST":
                return _handle_raw_webhook(self, pathname)
            # MCP Streamable HTTP（JSON-RPC 单次请求/响应）
            if pathname == "/mcp" and method == "POST":
                principal = AUTH.authenticate(dict(self.headers.items()),
                                              tenant_header=self.headers.get("X-Tenant-Id"))
                AUTH.authorize(principal, pathname, method)
                body = _read_body(self)
                result = MCP_GATEWAY.handle(body)
                return _send_json(self, 200, result)
            if not pathname.startswith("/api/"):
                return _serve_static(self, pathname)
            if pathname in ("/api/health", "/api/health/report"):
                return _handle_api_get(self, pathname, query)
            headers = dict(self.headers.items())
            if query.get("token"):
                headers.setdefault("Authorization", f"Bearer {query['token']}")
            principal = AUTH.authenticate(headers,
                                          tenant_header=self.headers.get("X-Tenant-Id"))
            AUTH.authorize(principal, pathname, method)
            self.principal = principal.to_dict() if principal else None
            get_paths = (
                "/api/health", "/api/events", "/api/trace/", "/api/acceptance",
                "/api/history/sessions", "/api/llm/config", "/api/integration",
                "/api/replay/status", "/api/memory/episodes", "/api/profiles",
                "/api/ingest/events", "/api/report/export",
                # 多房控制台
                "/api/rooms", "/api/copilot/sidecar", "/api/copilot/shadow",
                "/api/copilot/plan", "/api/actions", "/api/approvals",
                "/api/alerts", "/api/ab", "/api/storage/backends",
                # 增强层
                "/api/auth/me", "/api/skills", "/api/rag/index", "/api/rails",
                "/api/memory/stream", "/api/tasks", "/api/workflows",
                "/api/evals/last", "/api/llm/usage",
                # 运营工作台
                "/api/ops/overview", "/api/ops/runbook", "/api/ops/inbox",
                "/api/ops/handovers", "/api/ops/products", "/api/ops/archives",
                "/api/ops/data", "/api/ops/export",
            )
            enhanced_prefixes = ("/api/skills/", "/api/tasks/", "/api/artifacts/",
                                 "/api/workflows/", "/api/a2a/tasks/",
                                 "/api/ops/handovers/")
            if (pathname in get_paths or pathname.startswith("/api/trace/")
                    or pathname.startswith("/api/history/sessions/")
                    or pathname.startswith("/api/profile/")
                    or pathname.startswith(enhanced_prefixes)):
                handled = _handle_api_get(self, pathname, query)
                if handled is not None or method != "POST":
                    return
            elif pathname != "/api/state" and method != "POST":
                return _fail(self, 405, "方法不允许", "METHOD_NOT_ALLOWED")
            if pathname == "/api/state":
                return _handle_api_get(self, pathname, query)
            if method == "POST":
                body = _read_body(self)
                return _handle_api_post(self, pathname, body)
            return _fail(self, 405, "方法不允许", "METHOD_NOT_ALLOWED")
        except Exception as error:
            self.close_connection = True
            code = getattr(error, "code", None)
            if isinstance(error, AuthError):
                status = error.status
            else:
                status = 403 if code == "APPROVAL_REQUIRED" else 400
            message = str(error) or "请求失败"
            if not self._resp_started:
                try:
                    _fail(self, status, message, code or "BAD_REQUEST")
                except OSError:
                    pass

    def do_GET(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_PUT(self):
        self._dispatch()

    def do_DELETE(self):
        self._dispatch()


httpd = None


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, OSError):
            return
        super().handle_error(request, client_address)


def shutdown():
    if _shutdown_once.is_set():
        return
    _shutdown_once.set()
    try:
        broadcast("system.shutdown", {"at": _now_ms()})
    except Exception:
        pass
    with _hub_lock:
        targets = list(_clients)
        _clients.clear()
    for client in targets:
        client.signal_stop()
    deadline = time.time() + 1.0
    for client in targets:
        remaining = max(0.0, deadline - time.time())
        client.done.wait(remaining)
    try:
        runtime.stopTicker()
    except Exception:
        pass
    if httpd is not None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()


def _on_term(signum, frame):
    threading.Thread(target=shutdown, daemon=True).start()


def _boot_value(getter, default=None):
    try:
        return getter()
    except Exception:
        return default


def _boot_rows():
    """启动屏的事实行。取不到的项直接省略，不写推测值。"""
    engine = control.runtime
    version = "%d.%d.%d" % sys.version_info[:3]
    rows = [("解释器", f"Python {version}，仅标准库")]

    session = getattr(engine, "session", None) or {}
    kernel = str(getattr(engine, "room_id", "") or "")
    title = str(session.get("title") or "").strip()
    if title:
        kernel = f"{kernel}，{title}" if kernel else title
    if session.get("stage"):
        kernel += f"，阶段 {_stage_label(session['stage'])}"
    if kernel:
        rows.append(("内核", kernel))

    rows.append(("智能体", "策选、场控、言枢、观澜，另有场控 B 与言枢 B 热备"))

    tools = _boot_value(lambda: len(engine.registry.list()))
    if tools:
        mode = _boot_value(lambda: control.action_gateway.snapshot().get("mode"), "shadow")
        writing = "真实执行" if mode == "execute" else "影子模式"
        rows.append(("工具层", f"{tools} 个 MCP 工具，写动作{writing}"))

    assets = []
    skills = _boot_value(lambda: engine.skills.snapshot().get("count"))
    if skills:
        assets.append(f"{skills} 条技能")
    knowledge = _boot_value(lambda: engine.rag.snapshot())
    if knowledge:
        assets.append(f"{knowledge.get('documents', 0)} 份文档")
        assets.append(f"{knowledge.get('chunks', 0)} 个切片")
    if assets:
        rows.append(("资产", "、".join(assets)))

    # 数据口径单独成行：仿真、导入和平台实时流不能混为一谈。
    source = str(getattr(engine, "ingestSource", "") or "simulation")
    if source == "webhook":
        rows.append(("数据", "平台事件流"))
    elif source == "import":
        rows.append(("数据", "导入数据，未连接平台"))
    elif getattr(engine, "dataMode", "") == "live":
        rows.append(("数据", "平台实时流"))
    else:
        rows.append(("数据", "仿真种子，未接入平台实时流"))
    return rows


def _loopback(host):
    return "127.0.0.1" if host in ("", "0.0.0.0", "::") else host


def _console_host():
    """监听地址为 0.0.0.0 时，浏览器应访问回环地址。"""
    return _loopback(HOST)


def _port_busy(host, port):
    """绑定前先探测端口。

    Windows 的 SO_REUSEADDR 语义允许两个进程同时监听同一端口，只靠 bind 失败无法发现
    重复启动。这里先用一次短连接判断是否已有服务在应答。
    """
    try:
        infos = socket.getaddrinfo(_loopback(host), port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for family, socktype, proto, _, address in infos:
        probe = socket.socket(family, socktype, proto)
        try:
            probe.settimeout(0.25)
            if probe.connect_ex(address) == 0:
                return True
        except OSError:
            continue
        finally:
            probe.close()
    return False


def _open_console(url):
    """端口就绪后再打开浏览器，避免首次启动较慢时先看到空白页。"""
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass


def _port_taken(error):
    if getattr(error, "winerror", None) == 10048:
        return True
    return getattr(error, "errno", None) in (errno.EADDRINUSE, 10048)


def main():
    global httpd
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_term)
            except (ValueError, OSError):
                pass
    started = time.perf_counter()
    if _port_busy(HOST, PORT):
        boot.print_port_conflict(PORT)
        return 1
    try:
        httpd = Server((HOST, PORT), Handler)
    except OSError as error:
        if _port_taken(error):
            boot.print_port_conflict(PORT, HOST)
            return 1
        raise

    url = f"http://{_console_host()}:{PORT}"
    open_browser = os.environ.get("ZHIBO_OPEN", "").strip().lower() in ("1", "true", "yes", "on")
    boot.print_boot(boot.BootReport(
        url=url,
        entries=(("/app", "主控制台"), ("/copilot", "主播副驾"), ("/health", "运行体检")),
        rows=_boot_rows(),
        note="浏览器将自动打开，按 Ctrl+C 停止服务" if open_browser
             else "在浏览器打开上面的地址，按 Ctrl+C 停止服务",
    ))
    if open_browser:
        timer = threading.Timer(0.4, _open_console, args=(url,))
        timer.daemon = True
        timer.start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown()
        httpd.server_close()
        boot.print_shutdown(time.perf_counter() - started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
