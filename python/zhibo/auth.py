from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from typing import Dict, Optional

ROLE_LEVEL = {"viewer": 1, "operator": 2, "admin": 3}


class AuthError(Exception):
    def __init__(self, message: str, *, status: int = 401, code: str = "UNAUTHORIZED"):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class Principal:
    name: str
    role: str = "viewer"
    tenant_id: str = "tenant-default"
    token_hash: str = ""
    scopes: list = field(default_factory=list)

    def to_dict(self):
        return {"name": self.name, "role": self.role, "tenantId": self.tenant_id,
                "tokenHash": self.token_hash, "scopes": self.scopes}


def _hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:16]


class AuthManager:
    def __init__(self, *, tokens: Optional[dict] = None):
        self._lock = threading.RLock()
        self._tokens: Dict[str, Principal] = {}
        self.enabled = False
        env_tokens = os.environ.get("ZHIBO_AUTH_TOKENS")
        if env_tokens:
            try:
                parsed = json.loads(env_tokens)
            except json.JSONDecodeError:
                parsed = {}
            for token, info in parsed.items():
                if isinstance(info, str):
                    info = {"role": info}
                self._tokens[token] = Principal(
                    name=str(info.get("name") or "user"),
                    role=str(info.get("role") or "viewer"),
                    tenant_id=str(info.get("tenantId") or info.get("tenant_id") or "tenant-default"),
                    token_hash=_hash(token), scopes=list(info.get("scopes") or []),
                )
                self.enabled = True
        single = os.environ.get("ZHIBO_AUTH_TOKEN")
        if single:
            self._tokens[single] = Principal(
                name="admin", role="admin",
                tenant_id=str(os.environ.get("ZHIBO_TENANT_ID") or "tenant-default"),
                token_hash=_hash(single),
            )
            self.enabled = True
        for token, principal in (tokens or {}).items():
            self._tokens[str(token)] = principal
            self.enabled = True

    def _extract_token(self, headers: dict) -> str:
        auth = headers.get("Authorization") or headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return headers.get("X-Api-Key") or headers.get("x-api-key") or ""

    def authenticate(self, headers: dict, *, tenant_header: Optional[str] = None) -> Optional[Principal]:
        if not self.enabled:
            return Principal(name="local", role="admin", tenant_id=tenant_header or "tenant-default")
        token = self._extract_token(headers or {})
        if not token:
            raise AuthError("缺少 Bearer Token", status=401, code="UNAUTHORIZED")
        with self._lock:
            principal = self._tokens.get(token)
        if principal is None:
            raise AuthError("Token 无效", status=401, code="UNAUTHORIZED")
        if tenant_header and principal.tenant_id and tenant_header != principal.tenant_id:
            raise AuthError("租户上下文不一致", status=403, code="TENANT_MISMATCH")
        return principal

    def require(self, principal: Optional[Principal], *, role: str = "viewer") -> Principal:
        if principal is None:
            raise AuthError("未认证", status=401, code="UNAUTHORIZED")
        if ROLE_LEVEL.get(principal.role, 0) < ROLE_LEVEL.get(role, 1):
            raise AuthError(f"需要 {role} 权限", status=403, code="FORBIDDEN")
        return principal

    def authorize(self, principal: Optional[Principal], path: str, method: str) -> Optional[Principal]:
        """按路径与方法做最小权限检查；返回最终租户上下文。"""
        if not self.enabled:
            return principal
        if path in ("/api/health", "/api/auth/me") or path.startswith("/.well-known/"):
            return principal
        if not path.startswith("/api/") and path != "/mcp":
            return principal
        admin_paths = (
            "/api/actions/mode", "/api/llm/config", "/api/approvals/approve",
            "/api/approvals/reject", "/api/rooms/remove", "/api/tools/hotplug",
            "/api/tools/remove", "/api/skills/reload", "/api/evals/reset",
        )
        if path in admin_paths:
            return self.require(principal, role="admin")
        if path == "/mcp":
            return self.require(principal, role="operator")
        if method == "GET" or path in ("/api/auth/me",):
            return self.require(principal, role="viewer")
        return self.require(principal, role="operator")

    def snapshot(self) -> dict:
        return {
            "enabled": self.enabled,
            "tokenCount": len(self._tokens),
            "roles": {p.token_hash: p.role for p in self._tokens.values()},
            "mode": "bearer-token + tenant-header" if self.enabled else "local-open",
        }


__all__ = ["AuthManager", "Principal", "AuthError", "ROLE_LEVEL"]
