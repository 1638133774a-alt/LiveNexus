from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
from typing import Dict, List, Optional

from .rag import cosine, hashed_vector, tokenize
from .util import now_ms, uid

_HIGH_SIGNAL = re.compile(r"(投诉|退款|差评|举报|过敏|违规|封禁|事故|危机|爆单|断货|价格|库存|承诺|合同)")
_EMOTION = re.compile(r"(气|怒|失望|恶心|垃圾|骗|差评|好评|喜欢|回购|感动|惊喜|害怕|担心)")
_ENTITY = re.compile(r"(P-\d{2,}|[¥￥]\s*\d+|第\s*\d+\s*分钟|直播间|商品|券)")


def estimate_importance(text: str, kind: str = "episode", meta: Optional[dict] = None) -> int:
    text = str(text or "")
    score = 2.0
    score += min(2.0, len(text) / 160.0)
    if _HIGH_SIGNAL.search(text):
        score += 2.0
    if _EMOTION.search(text):
        score += 1.0
    if _ENTITY.search(text):
        score += 1.0
    if kind in ("incident", "review", "policy"):
        score += 1.5
    if meta and meta.get("severity") in ("high", "critical"):
        score += 1.5
    return max(1, min(10, int(round(score))))


class MemoryStream:
    def __init__(self, db_path: Optional[str] = None, *, dim: int = 192, emit=None):
        self.db_path = db_path or os.environ.get("ZHIBO_MEMORY_DB") or ":memory:"
        self.dim = dim
        self.emit = emit if callable(emit) else (lambda *_: None)
        self._lock = threading.RLock()
        self._memory: Dict[str, dict] = {}
        if self.db_path != ":memory:":
            self._ensure_table()

    def _connect(self):
        if self.db_path == ":memory:":
            return None
        conn = sqlite3.connect(self.db_path, timeout=10, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _ensure_table(self):
        conn = self._connect()
        if conn is None:
            return
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_stream (
                    id TEXT PRIMARY KEY, content TEXT NOT NULL, kind TEXT NOT NULL,
                    importance INTEGER NOT NULL, tags_json TEXT, source TEXT,
                    room_id TEXT, session_id TEXT, vector_json TEXT,
                    access_count INTEGER DEFAULT 0, last_access INTEGER,
                    created_at INTEGER NOT NULL, superseded_by TEXT, archived INTEGER DEFAULT 0
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_kind ON memory_stream(kind, created_at)")
            conn.commit()
        finally:
            conn.close()

    def add(self, content: str, *, kind: str = "episode", importance: Optional[int] = None,
            tags: Optional[List[str]] = None, source: str = "runtime",
            room_id: Optional[str] = None, session_id: Optional[str] = None,
            meta: Optional[dict] = None) -> dict:
        content = str(content or "").strip()
        if not content:
            raise ValueError("记忆内容不能为空")
        importance = int(importance if importance is not None else estimate_importance(content, kind, meta))
        tokens = tokenize(content)
        item = {
            "id": uid("MEM"), "content": content, "kind": kind,
            "importance": max(1, min(10, importance)),
            "tags": list(tags or []), "source": source,
            "roomId": room_id, "sessionId": session_id,
            "vector": hashed_vector(tokens, self.dim),
            "accessCount": 0, "lastAccess": None,
            "createdAt": now_ms(), "supersededBy": None, "archived": False,
        }
        with self._lock:
            if self.db_path == ":memory:":
                self._memory[item["id"]] = item
            else:
                conn = self._connect()
                try:
                    conn.execute(
                        """INSERT INTO memory_stream
                        (id,content,kind,importance,tags_json,source,room_id,session_id,vector_json,access_count,last_access,created_at,superseded_by,archived)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (item["id"], content, kind, item["importance"],
                         json.dumps(item["tags"], ensure_ascii=False), source,
                         room_id, session_id, json.dumps(item["vector"]),
                         0, None, item["createdAt"], None, 0),
                    )
                    conn.commit()
                finally:
                    conn.close()
        self.emit("memory.added", {k: v for k, v in item.items() if k != "vector"})
        return item

    def _row_to_item(self, row) -> dict:
        if isinstance(row, dict) and "vector" in row:
            return dict(row)
        return {
            "id": row["id"], "content": row["content"], "kind": row["kind"],
            "importance": row["importance"], "tags": json.loads(row["tags_json"] or "[]"),
            "source": row["source"], "roomId": row["room_id"], "sessionId": row["session_id"],
            "vector": json.loads(row["vector_json"] or "[]"),
            "accessCount": row["access_count"], "lastAccess": row["last_access"],
            "createdAt": row["created_at"], "supersededBy": row["superseded_by"],
            "archived": bool(row["archived"]),
        }

    def _all(self) -> List[dict]:
        if self.db_path == ":memory:":
            return [dict(v) for v in self._memory.values()]
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM memory_stream WHERE archived=0").fetchall()
        finally:
            conn.close()
        return [self._row_to_item(r) for r in rows]

    def search(self, query: str, *, top_k: int = 5, kind: Optional[str] = None,
               room_id: Optional[str] = None, recency_half_life_hours: float = 72.0) -> List[dict]:
        query = str(query or "").strip()
        if not query:
            return []
        qvec = hashed_vector(tokenize(query), self.dim)
        now = now_ms()
        candidates = self._all()
        scored = []
        for item in candidates:
            if kind and item["kind"] != kind:
                continue
            if room_id and item.get("roomId") and item["roomId"] != room_id:
                continue
            relevance = cosine(qvec, item.get("vector") or [])
            age_h = max(0.0, (now - item["createdAt"]) / 3600000.0)
            recency = math.exp(-age_h / max(1.0, recency_half_life_hours))
            importance = item["importance"] / 10.0
            score = 0.55 * relevance + 0.25 * recency + 0.20 * importance
            if score <= 0:
                continue
            item = dict(item)
            item["score"] = round(score, 4)
            item["relevance"] = round(relevance, 4)
            item["recency"] = round(recency, 4)
            scored.append(item)
        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[:max(1, int(top_k))]
        with self._lock:
            for item in top:
                item["accessCount"] = item["accessCount"] + 1
                item["lastAccess"] = now
                self._touch(item)
        return [{k: v for k, v in item.items() if k != "vector"} for item in top]

    def _touch(self, item):
        if self.db_path == ":memory:":
            self._memory[item["id"]] = dict(item)
            return
        conn = self._connect()
        try:
            conn.execute("UPDATE memory_stream SET access_count=?, last_access=? WHERE id=?",
                         (item["accessCount"], item["lastAccess"], item["id"]))
            conn.commit()
        finally:
            conn.close()

    def consolidate(self, *, similarity: float = 0.72, limit: int = 80) -> dict:
        """把高度相似的碎片合并成摘要，原条目标记 superseded_by。"""
        items = sorted(self._all(), key=lambda x: x["importance"], reverse=True)[:limit]
        merged = 0
        groups = []
        for item in items:
            if item.get("supersededBy"):
                continue
            similar = [other for other in items
                       if other["id"] != item["id"] and not other.get("supersededBy")
                       and cosine(item.get("vector") or [], other.get("vector") or []) >= similarity]
            if not similar:
                continue
            group = [item] + similar[:3]
            summary = "；".join({g["content"][:120] for g in group})
            summary_item = self.add(
                f"[合并记忆] {summary}", kind="semantic", importance=min(10, item["importance"] + 1),
                tags=list({tag for g in group for tag in g.get("tags", [])}),
                source="consolidation", room_id=item.get("roomId"), session_id=item.get("sessionId"),
            )
            for g in group:
                self._mark_superseded(g["id"], summary_item["id"])
            merged += len(group)
            groups.append({"summaryId": summary_item["id"], "merged": [g["id"] for g in group]})
        return {"merged": merged, "groups": groups, "remaining": len(self._all())}

    def _mark_superseded(self, item_id: str, summary_id: str):
        with self._lock:
            if self.db_path == ":memory:":
                if item_id in self._memory:
                    self._memory[item_id]["supersededBy"] = summary_id
                    self._memory[item_id]["archived"] = True
                return
            conn = self._connect()
            try:
                conn.execute("UPDATE memory_stream SET superseded_by=?, archived=1 WHERE id=?",
                             (summary_id, item_id))
                conn.commit()
            finally:
                conn.close()

    def reflect(self, *, limit: int = 12) -> dict:
        items = self._all()
        if not items:
            return {"ok": True, "insight": "暂无足够记忆", "tags": [], "evidence": []}
        tag_counts: Dict[str, int] = {}
        for item in items:
            for tag in item.get("tags", []):
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
        top_tags = sorted(tag_counts.items(), key=lambda kv: kv[1], reverse=True)[:6]
        high = sorted(items, key=lambda x: (x["importance"], x["createdAt"]), reverse=True)[:limit]
        insight = "；".join(
            f"{'、'.join(t for t, _ in top_tags[:3]) or '本场运营'}是高频主题"
        )
        if high:
            insight += f"；高价值记忆集中在：{high[0]['content'][:60]}"
        return {
            "ok": True, "insight": insight, "tags": [t for t, _ in top_tags],
            "evidence": [{"id": h["id"], "content": h["content"][:120], "importance": h["importance"]} for h in high[:5]],
        }

    def forget(self, *, min_score: float = 0.18, older_than_days: int = 45,
               max_items: int = 2000) -> dict:
        items = self._all()
        if len(items) <= max_items:
            # 只清理低分且很旧的条目
            removed = 0
            for item in items:
                age_days = (now_ms() - item["createdAt"]) / 86400000.0
                if age_days > older_than_days and item["importance"] <= 3 and not item["supersededBy"]:
                    self._delete(item["id"])
                    removed += 1
            return {"removed": removed, "remaining": len(self._all())}
        items.sort(key=lambda x: (x["importance"], x["createdAt"]))
        removed = 0
        for item in items[:max(0, len(items) - max_items)]:
            self._delete(item["id"])
            removed += 1
        return {"removed": removed, "remaining": len(self._all())}

    def _delete(self, item_id: str):
        with self._lock:
            if self.db_path == ":memory:":
                self._memory.pop(item_id, None)
                return
            conn = self._connect()
            try:
                conn.execute("DELETE FROM memory_stream WHERE id=?", (item_id,))
                conn.commit()
            finally:
                conn.close()

    def timeline(self, limit: int = 20) -> List[dict]:
        items = sorted(self._all(), key=lambda x: x["createdAt"], reverse=True)[:limit]
        return [{k: v for k, v in item.items() if k != "vector"} for item in items]

    def snapshot(self) -> dict:
        items = self._all()
        return {
            "count": len(items),
            "byKind": {kind: len([i for i in items if i["kind"] == kind])
                       for kind in sorted({i["kind"] for i in items})},
            "avgImportance": round(sum(i["importance"] for i in items) / max(1, len(items)), 2),
            "timeline": self.timeline(10),
        }


__all__ = ["MemoryStream", "estimate_importance"]
