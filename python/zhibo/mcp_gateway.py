"""MCP 与 A2A 协议适配层（MCP / Agent2Agent 的最小实现）。"""
from __future__ import annotations

import json
import os
from typing import Optional

from .util import now_ms, uid

MCP_PROTOCOL_VERSION = "2025-06-18"


class MCPError(Exception):
    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class MCPGateway:
    def __init__(self, runtime, *, name: str = "zhibo-nexus"):
        self.runtime = runtime
        self.name = name
        self.sessions = {}

    def handle(self, payload: dict) -> dict:
        request_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params") or {}
        try:
            if method == "initialize":
                result = self.initialize(params)
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = self.tools_list()
            elif method == "tools/call":
                result = self.tools_call(params)
            elif method == "resources/list":
                result = self.resources_list()
            elif method == "resources/read":
                result = self.resources_read(params)
            elif method == "prompts/list":
                result = self.prompts_list()
            elif method == "prompts/get":
                result = self.prompts_get(params)
            else:
                raise MCPError(-32601, f"Method not found: {method}")
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except MCPError as error:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": error.code, "message": error.message, "data": error.data}}
        except Exception as error:
            return {"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": -32603, "message": str(error)}}

    def initialize(self, params: dict) -> dict:
        client = params.get("clientInfo") or {}
        session_id = uid("MCP")
        self.sessions[session_id] = {"client": client, "at": now_ms()}
        return {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"subscribe": False, "listChanged": False},
                "prompts": {"listChanged": False},
                "logging": {},
            },
            "serverInfo": {"name": self.name, "version": "local"},
            "instructions": "智播中枢 MCP Server：可调用直播运营工具、读取商品知识、加载技能提示词。",
            "sessionId": session_id,
        }

    def tools_list(self) -> dict:
        registry = self.runtime.registry
        tools = []
        for entry in registry.list():
            spec = entry.spec if hasattr(entry, "spec") else entry
            tools.append({
                "name": spec.get("name"),
                "description": spec.get("description", ""),
                "inputSchema": spec.get("parameters") or {"type": "object", "properties": {}},
                "annotations": {
                    "riskLevel": spec.get("riskLevel", "low"),
                    "requiresApproval": bool(spec.get("requiresApproval", False)),
                    "category": spec.get("category", ""),
                    "source": spec.get("source", "builtin"),
                },
            })
        return {"tools": tools}

    def tools_call(self, params: dict) -> dict:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not name:
            raise MCPError(-32602, "缺少工具名")
        try:
            result = self.runtime.registry.call(name, arguments, {"traceId": params.get("traceId")})
            return {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}],
                "isError": False,
                "structuredContent": result,
            }
        except Exception as error:
            return {
                "content": [{"type": "text", "text": f"工具执行失败：{error}"}],
                "isError": True,
            }

    def resources_list(self) -> dict:
        docs = getattr(self.runtime, "rag", None)
        rows = docs.documents_list() if docs else []
        resources = [{
            "uri": f"knowledge://{doc['id']}",
            "name": doc["title"],
            "description": f"{doc['source']} / {doc['chunks']} chunks",
            "mimeType": "text/markdown",
        } for doc in rows]
        return {"resources": resources}

    def resources_read(self, params: dict) -> dict:
        uri = params.get("uri") or ""
        if not uri.startswith("knowledge://"):
            raise MCPError(-32602, "仅支持 knowledge:// 资源")
        doc_id = uri[len("knowledge://"):]
        docs = getattr(self.runtime, "rag", None)
        if docs is None or doc_id not in docs.documents:
            raise MCPError(-32602, f"资源不存在：{doc_id}")
        chunks = [c.text for c in docs.chunks if c.doc_id == doc_id]
        return {
            "contents": [{
                "uri": uri, "mimeType": "text/markdown",
                "text": "\n\n".join(chunks),
            }]
        }

    def prompts_list(self) -> dict:
        skills = getattr(self.runtime, "skills", None)
        rows = skills.list() if skills else []
        return {"prompts": [{
            "name": s["name"], "description": s["description"],
            "arguments": [{"name": s["inputs"][0] if s["inputs"] else "task",
                           "required": False}],
        } for s in rows]}

    def prompts_get(self, params: dict) -> dict:
        name = params.get("name")
        skills = getattr(self.runtime, "skills", None)
        if skills is None:
            raise MCPError(-32602, "技能库未初始化")
        skill = skills.load(name)
        return {
            "description": skill["description"],
            "messages": [{
                "role": "user",
                "content": {"type": "text", "text": skill["body"]},
            }],
        }


class A2AService:
    def __init__(self, runtime, *, base_url: Optional[str] = None):
        self.runtime = runtime
        self.base_url = base_url or os.environ.get("ZHIBO_PUBLIC_URL") or "http://127.0.0.1:4173"

    def agent_card(self) -> dict:
        skills = self.runtime.skills.list() if getattr(self.runtime, "skills", None) else []
        return {
            "name": "智播中枢",
            "description": "面向直播电商的分布式多智能体全流程运营平台，提供筹备、场中、复盘与治理能力。",
            "url": self.base_url,
            "version": "local",
            "protocolVersion": "a2a-jsonrpc",
            "preferredTransport": "JSONRPC",
            "capabilities": {
                "streaming": False,
                "pushNotifications": False,
                "stateTransitionHistory": True,
                "extendedAgentCard": True,
            },
            "defaultInputModes": ["text/plain", "application/json"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [{
                "id": s["name"], "name": s["name"], "description": s["description"],
                "tags": s["triggers"], "examples": [f"用 {s['name']} 处理当前任务"],
                "inputModes": ["text/plain"], "outputModes": ["application/json"],
            } for s in skills],
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "security": [{"bearer": []}],
            "endpoints": {
                "message": "/api/a2a/message",
                "tasks": "/api/a2a/tasks/{id}",
                "mcp": "/mcp",
            },
        }

    def send(self, message: dict) -> dict:
        text = str(message.get("text") or message.get("content") or "").strip()
        skill = message.get("skill")
        room_id = message.get("roomId") or getattr(self.runtime, "room_id", None)
        if not text and not skill:
            return {"ok": False, "error": "message.text 不能为空"}
        task = self.runtime.tasks.create(
            f"A2A 入站：{(text or skill)[:40]}", kind="a2a", owner="a2a",
            room_id=room_id, tenant_id=getattr(self.runtime, "tenant_id", None),
        )
        try:
            self.runtime.tasks.update(task["id"], status="running", progress=20, step="解析请求")
            if skill:
                result = self.runtime.runSkill(skill, message.get("arguments") or {}, trace_id=None)
            else:
                result = self.runtime.chat(text, mode="cmd")
            self.runtime.tasks.update(task["id"], status="completed", progress=100, step="已完成")
            self.runtime.tasks.add_artifact(
                task["id"], json.dumps(result, ensure_ascii=False, indent=2, default=str),
                kind="report", title=f"{(text or skill)[:30]} 结果", mime="application/json",
            )
            return {"ok": True, "task": self.runtime.tasks.get(task["id"]), "result": result}
        except Exception as error:
            self.runtime.tasks.fail(task["id"], str(error))
            return {"ok": False, "task": self.runtime.tasks.get(task["id"]), "error": str(error)}

    def get_task(self, task_id: str) -> Optional[dict]:
        return self.runtime.tasks.get(task_id)

    def cancel(self, task_id: str, reason: str = "a2a cancel") -> dict:
        return self.runtime.tasks.cancel(task_id, reason)


__all__ = ["MCPGateway", "A2AService", "MCPError", "MCP_PROTOCOL_VERSION"]
