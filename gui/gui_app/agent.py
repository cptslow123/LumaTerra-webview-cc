from __future__ import annotations

import base64
import json
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import AppConfig, parse_context_window
from .llm import LLMClient, LLMError, image_block, make_user_message, message_plain_text, sanitize_history
from .permissions import ApprovalManager
from .tools import ToolExecutor, ToolResult


def make_session_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SessionRecord:
    def __init__(self, session_id: str, workspace_root: Path, title: str = "New chat", model: str = "", provider: str = "", kind: str = "workspace") -> None:
        self.session_id = session_id
        self.kind = kind
        self.workspace_root = str(workspace_root)
        self.title = title
        self.created_at = _now_iso()
        self.updated_at = self.created_at
        self.model = model
        self.provider = provider

    def to_meta(self) -> dict[str, Any]:
        d = {
            "type": "meta",
            "session_id": self.session_id,
            "kind": self.kind,
            "workspace_root": self.workspace_root,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "model": self.model,
            "provider": self.provider,
        }
        if getattr(self, "project_label", None):
            d["project_label"] = self.project_label
        return d


class SessionStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.sessions_dir = data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, session_id: str) -> Path:
        safe = "".join(c for c in session_id if c.isalnum() or c in ("_", "-"))
        return self.sessions_dir / f"{safe}.jsonl"

    def _ui_path(self, session_id: str) -> Path:
        safe = "".join(c for c in session_id if c.isalnum() or c in ("_", "-"))
        return self.sessions_dir / f"{safe}.ui.jsonl"

    def create(self, workspace_root: Path, model: str, provider: str, kind: str = "workspace", project_label: str | None = None) -> SessionRecord:
        rec = SessionRecord(make_session_id(), workspace_root, "New chat", model, provider, kind=kind)
        if project_label:
            rec.project_label = project_label
        self._path(rec.session_id).write_text(json.dumps(rec.to_meta(), ensure_ascii=False) + "\n", encoding="utf-8")
        self._ui_path(rec.session_id).touch()
        return rec

    def append_message(self, session_id: str, msg: dict[str, Any]) -> None:
        p = self._path(session_id)
        if not p.is_file():
            return
        with self._lock:
            lines = p.read_text(encoding="utf-8").splitlines()
            meta: dict[str, Any] = {}
            if lines:
                try:
                    meta = json.loads(lines[0])
                except ValueError:
                    meta = {}
            if meta.get("title") in (None, "New chat", "新会话") and msg.get("role") == "user":
                txt = " ".join(message_plain_text(msg).strip().split())[:32]
                if txt:
                    meta["title"] = txt
            meta["updated_at"] = _now_iso()
            if lines:
                lines[0] = json.dumps(meta, ensure_ascii=False)
            lines.append(json.dumps({"type": "message", **msg}, ensure_ascii=False))
            tmp = p.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(p)

    def append_ui_item(self, session_id: str, item: dict[str, Any]) -> None:
        p = self._ui_path(session_id)
        with self._lock:
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")

    def load(self, session_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        p = self._path(session_id)
        if not p.is_file():
            raise FileNotFoundError(f"会话不存在：{session_id}")
        meta: dict[str, Any] = {}
        messages: list[dict[str, Any]] = []
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("type") == "meta":
                meta = obj
            elif obj.get("type") == "message":
                messages.append({k: v for k, v in obj.items() if k != "type"})
        ui_items: list[dict[str, Any]] = []
        up = self._ui_path(session_id)
        if up.is_file():
            for line in up.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        ui_items.append(json.loads(line))
                    except ValueError:
                        continue
        return meta, messages, ui_items

    def list_all(self, limit: int = 200) -> list[dict[str, Any]]:
        files = sorted(self.sessions_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        result = []
        for p in files:
            if p.name.endswith(".ui.jsonl"):
                continue
            try:
                first = p.read_text(encoding="utf-8").splitlines()[0]
                meta = json.loads(first)
                if meta.get("type") == "meta":
                    result.append(meta)
            except (OSError, IndexError, ValueError):
                continue
            if len(result) >= limit:
                break
        return result

    def rewrite_messages(self, session_id: str, messages: list[dict[str, Any]], model: str, provider: str) -> None:
        p = self._path(session_id)
        meta = self.get_meta(session_id) or SessionRecord(session_id, Path.cwd(), model=model, provider=provider).to_meta()
        meta["updated_at"] = _now_iso()
        meta["model"] = model
        meta["provider"] = provider
        lines = [json.dumps(meta, ensure_ascii=False)]
        for m in messages:
            lines.append(json.dumps({"type": "message", **m}, ensure_ascii=False))
        with self._lock:
            tmp = p.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(p)

    def get_meta(self, session_id: str) -> dict[str, Any]:
        p = self._path(session_id)
        if not p.is_file():
            return {}
        try:
            return json.loads(p.read_text(encoding="utf-8").splitlines()[0])
        except (OSError, IndexError, ValueError):
            return {}

    def rename_title_only(self, session_id: str, new_title: str, auto: bool = False) -> None:
        p = self._path(session_id)
        if not p.is_file():
            return
        with self._lock:
            lines = p.read_text(encoding="utf-8").splitlines()
            meta = json.loads(lines[0]) if lines else {"session_id": session_id}
            meta["title"] = new_title
            if not auto:
                meta["title_manual"] = True
            lines[0] = json.dumps(meta, ensure_ascii=False)
            tmp = p.with_suffix(".tmp")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp.replace(p)

    def delete(self, session_id: str) -> None:
        for p in (self._path(session_id), self._ui_path(session_id)):
            if p.is_file():
                p.unlink()


class AgentRuntime:
    """Owns LLM, tool executor, current conversation, approvals, events and background loop."""

    def __init__(self, config: AppConfig, http_client: Any = None) -> None:
        self.config = config
        self.store = SessionStore(config.data_dir)
        self.llm = LLMClient(config, http_client=http_client)
        self.llm.on_retry = lambda attempt, max_a, delay, reason: self.emit("retrying", {"attempt": attempt, "max": max_a, "delay": delay, "reason": reason})
        self.lock = threading.RLock()
        self.events: list[dict[str, Any]] = []
        self.next_seq = 1
        self.max_retained_events = 8000

        self.cancel_event = threading.Event()
        self.approvals = ApprovalManager(self.emit, self.cancel_event)
        self.approvals.permission_mode = config.permission_mode
        self.tools = ToolExecutor(config, self.approvals)

        self.running = False
        self.compacting = False
        self.current_step = 0
        self.messages: list[dict[str, Any]] = []
        self.title_manual: bool = False
        self.answers_since_title: int = 0
        self._title_pending: int = 0
        self.recent_workspaces: list[str] = [str(config.workspace_root)]
        self.projects_file = config.data_dir / "projects.json"
        self.known_projects: list[str] = self._load_known_projects(str(config.workspace_root))
        self.ui_backlog: list[dict[str, Any]] = []
        self.terminal_history: list[dict[str, Any]] = []

        # Reuse most recent session for same workspace if possible (no new blank session each launch)
        rec = None
        existing = self.store.list_all(limit=30)
        for item in existing:
            if item.get("workspace_root") == str(config.workspace_root):
                sid = item.get("session_id")
                _, msgs, _ = self.store.load(sid)
                if msgs or not rec:
                    rec = SessionRecord(sid, config.workspace_root, item.get("title", "会话"))
                    rec.created_at = item.get("created_at", rec.created_at)
                    rec.updated_at = item.get("updated_at", rec.updated_at)
                    self.messages = msgs
                    _, _, ui_items = self.store.load(sid)
                    self.ui_backlog = ui_items
                    if msgs:
                        break
        if rec is None:
            rec = self.store.create(config.workspace_root, config.model, config.provider)
        self.session: SessionRecord = rec
        self.title_manual = bool(self.store.get_meta(rec.session_id).get('title_manual', False))
        self.answers_since_title = 0
        self.goal_mode = False
        self.can_resume = False
        self.tools.set_session(rec.session_id)
        self.tools.on_state_change = lambda snap: self.emit('plan_updated', snap)

    def emit(self, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            item = {"seq": self.next_seq, "type": event_type, "data": data, "ts": time.time()}
            self.next_seq += 1
            self.events.append(item)
            if len(self.events) > self.max_retained_events:
                self.events = self.events[-self.max_retained_events :]
            return item

    def get_events(self, since: int) -> dict[str, Any]:
        with self.lock:
            batch = [e for e in self.events if e["seq"] > since]
            pending = self.approvals.pending_snapshot() if self.running else None
            return {
                "events": batch,
                "next_seq": self.next_seq - 1,
                "running": self.running or self.compacting,
                "current_step": self.current_step,
                "max_steps": self.config.max_steps,
                "pending_approval": pending,
            }

    def _save_message(self, msg: dict[str, Any]) -> None:
        self.store.append_message(self.session.session_id, msg)

    def _save_ui(self, item: dict[str, Any]) -> None:
        self.ui_backlog.append(item)
        self.store.append_ui_item(self.session.session_id, item)

    def _load_known_projects(self, default_ws: str) -> list[str]:
        out = [default_ws]
        if self.projects_file.is_file():
            try:
                arr = json.loads(self.projects_file.read_text(encoding="utf-8"))
                if isinstance(arr, list):
                    for p in arr:
                        if str(p) not in out and Path(str(p)).is_dir():
                            out.append(str(p))
            except (ValueError, OSError):
                pass
        return out

    def _save_known_projects(self) -> None:
        try:
            self.projects_file.parent.mkdir(parents=True, exist_ok=True)
            self.projects_file.write_text(json.dumps(self.known_projects, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def add_project(self, path: str) -> dict[str, Any]:
        p = Path(path).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        sp = str(p)
        if sp not in self.known_projects:
            self.known_projects.insert(0, sp)
            self._save_known_projects()
        if sp not in self.recent_workspaces:
            self.recent_workspaces.insert(0, sp)
        return self.state()

    def state(self) -> dict[str, Any]:
        with self.lock:
            return {
                "provider": self.config.provider,
                "base_url": self.config.base_url,
                "model": self.config.model,
                "context_window": self.config.context_window,
                "compact_threshold": self.config.compact_threshold,
                "masked_key": self.config.masked_key,
                "has_key": bool(self.config.api_key),
                "effort": self.config.effort,
                "enable_tools": self.config.enable_tools,
                "workspace_root": str(self.config.workspace_root),
                "permission_mode": self.config.permission_mode,
                "max_steps": self.config.max_steps,
                "command_timeout": self.config.command_timeout,
                "theme": self.config.theme,
                "pwsh_path": self.config.pwsh_path,
                "has_firecrawl_key": bool(self.config.firecrawl_api_key),
                "masked_firecrawl_key": ("****" + self.config.firecrawl_api_key[-4:]) if self.config.firecrawl_api_key else "未设置",
                "session_id": self.session.session_id,
                "session_kind": getattr(self.session, "kind", "workspace"),
                "session_title": self.session.title,
                "session_count": len(self.messages),
                "context_stats": self.context_stats(),
                "goal_mode": self.goal_mode,
                "user_name": self.config.user_name,
                "can_resume": self.can_resume and not self.running,
                "plan": self.tools.plan_ui_snapshot(),
                "running": self.running or self.compacting,
                "current_step": self.current_step,
                "sessions": self.store.list_all(),
                "modified_files": self.tools.backups.summary_list(),
                "recent_workspaces": self.recent_workspaces,
                "known_projects": self.known_projects,
            }

    def update_config(self, updates: dict[str, Any], save_env: bool = True) -> dict[str, Any]:
        with self.lock:
            perm_changed = False
            ws_changed = False
            if "provider" in updates:
                p = str(updates["provider"]).lower()
                if p not in ("openai", "anthropic"):
                    raise ValueError("provider 必须是 openai 或 anthropic")
                self.config.provider = p
            if "base_url" in updates and str(updates["base_url"]).strip():
                self.config.base_url = str(updates["base_url"]).strip().rstrip("/")
            if "api_key" in updates and str(updates["api_key"]).strip():
                self.config.api_key = str(updates["api_key"]).strip()
            if "model" in updates and str(updates["model"]).strip():
                new_model = str(updates["model"]).strip()
                if new_model != self.config.model and "context_window" not in updates:
                    cur_base = str(updates.get("base_url") or self.config.base_url).rstrip("/")
                    for p in self.list_presets():
                        if str(p.get("base_url") or "").rstrip("/") != cur_base:
                            continue
                        mc = (p.get("model_configs") or {}).get(new_model)
                        if mc:
                            if mc.get("context_window") and "context_window" not in updates:
                                updates["context_window"] = mc["context_window"]
                            if mc.get("compact_threshold") and "compact_threshold" not in updates:
                                updates["compact_threshold"] = mc["compact_threshold"]
                        elif p.get("context_window"):
                            updates["context_window"] = p["context_window"]
                        break
                self.config.model = new_model
            if "effort" in updates:
                e = str(updates["effort"]).lower()
                if e not in ("default", "off", "low", "medium", "high", "xhigh", "max"):
                    raise ValueError("无效思考强度")
                self.config.effort = e
            if "context_window" in updates and updates["context_window"] is not None:
                self.config.context_window = parse_context_window(updates["context_window"], self.config.context_window)
            if "compact_threshold" in updates and updates["compact_threshold"] is not None:
                self.config.compact_threshold = max(0.3, min(float(updates["compact_threshold"]), 0.95))
            if "user_name" in updates:
                self.config.user_name = str(updates["user_name"]).strip()
            if "goal_mode" in updates:
                self.goal_mode = bool(updates["goal_mode"])
            if "goal_text" in updates:
                gtext = str(updates["goal_text"]).strip()
                if gtext:
                    self.tools.goal = {"text": gtext, "completed": False}
                    self.tools._save_plan_state()
                    self.emit("plan_updated", self.tools.plan_ui_snapshot())
            if "enable_tools" in updates:
                self.config.enable_tools = bool(updates["enable_tools"])
                self.tools.enable_web_tools = self.config.enable_tools
            if "permission_mode" in updates:
                m = str(updates["permission_mode"]).lower()
                if m not in ("workspace", "unrestricted"):
                    raise ValueError("permission_mode 必须是 workspace 或 unrestricted")
                if m != self.config.permission_mode:
                    perm_changed = True
                self.config.permission_mode = m
            if "workspace_root" in updates and str(updates["workspace_root"]).strip():
                new_ws = Path(str(updates["workspace_root"]).strip()).expanduser().resolve()
                if not new_ws.is_dir():
                    raise ValueError(f"工作区目录不存在：{new_ws}")
                if str(new_ws) != str(self.config.workspace_root):
                    ws_changed = True
                    self.config.workspace_root = new_ws
                    self.recent_workspaces = [str(new_ws)] + [w for w in self.recent_workspaces if w != str(new_ws)][:9]
            if "max_steps" in updates:
                self.config.max_steps = max(5, min(int(updates["max_steps"]), 100))
            if "command_timeout" in updates:
                self.config.command_timeout = max(5, min(int(updates["command_timeout"]), 600))
            if "theme" in updates and updates["theme"] in ("light", "dark"):
                self.config.theme = updates["theme"]
            if "pwsh_path" in updates:
                self.config.pwsh_path = str(updates["pwsh_path"]).strip()
            if "firecrawl_api_key" in updates and str(updates["firecrawl_api_key"]).strip():
                self.config.firecrawl_api_key = str(updates["firecrawl_api_key"]).strip()

            if perm_changed:
                self.approvals.set_permission_mode(self.config.permission_mode)
            if ws_changed and not self.running:
                self.approvals.reset_session_grants()
                self.messages = []
                self.ui_backlog = []
                rec = self.store.create(self.config.workspace_root, self.config.model, self.config.provider)
                self.session = rec
                self.tools.set_session(rec.session_id)

            if save_env:
                self.config.save_env({"FIRECRAWL_API_KEY": self.config.firecrawl_api_key} if self.config.firecrawl_api_key else None)
            self.emit("config_updated", {"model": self.config.model, "provider": self.config.provider, "effort": self.config.effort, "enable_tools": self.config.enable_tools, "permission_mode": self.config.permission_mode, "workspace_root": str(self.config.workspace_root)})
            return self.state()

    def _schedule_auto_title(self) -> None:
        sid = self.session.session_id

        self._title_pending += 1

        def worker() -> None:
            try:
                # Build concise conversation sample from user/assistant messages
                sample_parts: list[str] = []
                for m in self.messages[:14]:
                    role = m.get("role")
                    if role == "user":
                        txt = message_plain_text(m)[:300]
                        if txt: sample_parts.append(f"用户：{txt}")
                    elif role == "assistant":
                        txt = message_plain_text(m)[:300]
                        if txt: sample_parts.append(f"助手：{txt}")
                convo = "\n".join(sample_parts)[:3500]
                if not convo.strip():
                    return
                prompt = f"请根据以下对话内容，为这段会话起一个精炼的中文标题，严格不超过15个字（不要标点、不要引号、不要解释，只输出标题本身）：\n\n{convo}"
                raw_title = self.llm.complete_once([make_user_message(prompt)], timeout_override=30)
                clean = raw_title.strip().splitlines()[0] if raw_title.strip() else ""
                for ch in ('"', "'", "`", "“", "”", "‘", "’", "标题：", "Title:"):
                    clean = clean.replace(ch, "")
                clean = clean.strip()[:15]
                if clean:
                    self.rename_session(sid, clean, auto=True)
                    self.emit("session_title_updated", {"session_id": sid, "title": clean})
            except Exception as exc:
                # Title generation is best-effort; never break main chat
                self.emit("notice", {"text": f"标题自动总结跳过（不影响对话）：{str(exc)[:60]}"})
            finally:
                self._title_pending = max(0, self._title_pending - 1)

        threading.Thread(target=worker, daemon=True).start()

    def rename_session(self, session_id: str, new_title: str, auto: bool = False) -> dict[str, Any]:
        clean = " ".join(str(new_title or "").split()).strip()[:40]
        if not clean:
            raise ValueError("标题不能为空")
        if session_id != self.session.session_id:
            # Renaming a non-active historical session: update meta line only
            self.store.rename_title_only(session_id, clean, auto)
            return {"session_id": session_id, "title": clean}
        self.session.title = clean
        meta = self.store.get_meta(self.session.session_id)
        meta["title"] = clean
        if not auto:
            meta["title_manual"] = True
            self.title_manual = True
        meta["updated_at"] = _now_iso()
        lines = [json.dumps(meta, ensure_ascii=False)]
        for m in self.messages:
            lines.append(json.dumps({"type": "message", **m}, ensure_ascii=False))
        path = self.store._path(self.session.session_id)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"session_id": self.session.session_id, "title": clean}

    def update_plan_from_ui(self, todos: Any = None, goal: Any = None) -> dict[str, Any]:
        with self.tools._state_lock:
            if isinstance(todos, list):
                cleaned = []
                for t in todos[:50]:
                    if isinstance(t, dict) and str(t.get("text", "")).strip():
                        st = t.get("status", "pending")
                        cleaned.append({"text": str(t["text"]).strip()[:200], "status": st if st in ("pending", "in_progress", "completed") else "pending"})
                self.tools.todos = cleaned
            if isinstance(goal, dict):
                self.tools.goal = {
                    "text": str(goal.get("text") or "").strip()[:300],
                    "completed": bool(goal.get("completed", False)),
                }
        self.tools._save_plan_state()
        snap = self.tools.plan_ui_snapshot()
        self.emit("plan_updated", snap)
        return snap

    def new_session(self, workspace_root: str | None = None, kind: str = "workspace", project_label: str | None = None) -> dict[str, Any]:
        with self.lock:
            if self.running or self.compacting:
                raise RuntimeError("Agent 正在运行，请先点击停止再新建会话")
            kind = "chat" if kind == "chat" else "workspace"
            if kind == "chat":
                # Global free chat: belongs to no workspace, full global permission (unrestricted)
                ws = Path.home().resolve()
                self.approvals.set_permission_mode("unrestricted")
                self.config.permission_mode = "unrestricted"
            else:
                ws = Path(workspace_root).expanduser().resolve() if workspace_root else self.config.workspace_root
                if not ws.is_dir():
                    raise ValueError(f"工作区目录不存在：{ws}")
                self.config.workspace_root = ws
                # Workspace session uses configured permission mode (default workspace)
                self.approvals.set_permission_mode("workspace")
                self.config.permission_mode = "workspace"
            if kind == "workspace" and str(ws) not in self.known_projects:
                self.known_projects.insert(0, str(ws))
                self._save_known_projects()
            if str(ws) not in self.recent_workspaces and kind == "workspace":
                self.recent_workspaces.insert(0, str(ws))
            self.messages = []
            self.ui_backlog = []
            self.approvals.reset_session_grants()
            self.approvals.permission_mode = self.config.permission_mode
            rec = self.store.create(ws, self.config.model, self.config.provider, kind=kind)
            if project_label:
                rec.project_label = project_label
            self.session = rec
            self.title_manual = False
            self.answers_since_title = 0
            self.tools.set_session(rec.session_id)
            self.cancel_event = threading.Event()
            self.approvals.cancel_event = self.cancel_event
            self.emit("session_reset", {"session_id": rec.session_id})
            return self.state()

    def load_session(self, session_id: str) -> dict[str, Any]:
        with self.lock:
            meta, messages, ui_items = self.store.load(session_id)
            ws = Path(meta.get("workspace_root") or self.config.workspace_root)
            if ws.is_dir():
                self.config.workspace_root = ws
            kind = meta.get("kind", "workspace")
            self.session = SessionRecord(session_id=session_id, workspace_root=ws, title=meta.get("title", "会话"), kind=kind)
            self.session.project_label = meta.get("project_label")
            if kind == "chat":
                self.approvals.set_permission_mode("unrestricted")
                self.config.permission_mode = "unrestricted"
            else:
                self.approvals.set_permission_mode("workspace")
                self.config.permission_mode = "workspace"
            self.session.created_at = meta.get("created_at", self.session.created_at)
            self.session.updated_at = meta.get("updated_at", self.session.updated_at)
            self.messages = messages
            self.ui_backlog = ui_items
            self.title_manual = bool(meta.get('title_manual', False))
            self.answers_since_title = 0
            self.approvals.reset_session_grants()
            self.tools.set_session(session_id)
            self.emit("session_loaded", {"session_id": session_id})
            return {"meta": meta, "ui_items": ui_items, "state": self.state()}

    def delete_session(self, session_id: str) -> None:
        with self.lock:
            if session_id == self.session.session_id:
                if self.running or self.compacting:
                    raise RuntimeError("当前会话正在运行，无法删除")
                self.store.delete(session_id)
                self.new_session()
            else:
                self.store.delete(session_id)

    @staticmethod
    def _summarize_args(name: str, args: dict[str, Any]) -> str:
        if name == "read_file":
            p = str(args.get("path", ""))
            extra = f":{args.get('start_line')}" if args.get("start_line") else ""
            return f"{p}{extra}"
        if name in ("write_file", "edit_file"):
            return str(args.get("path", ""))
        if name == "list_dir":
            return str(args.get("path") or ".")
        if name == "search_files":
            return f"{args.get('query', '')}"
        if name == "run_command":
            cmd = str(args.get("command", ""))
            return cmd[:120] + ("…" if len(cmd) > 120 else "")
        if name == "apply_patch":
            ops = args.get("operations") or []
            return f"{len(ops)} 项文件操作" if isinstance(ops, list) else ""
        if name == "web_search":
            return str(args.get("query", ""))
        if name == "web_scrape":
            return str(args.get("url", ""))
        return json.dumps(args, ensure_ascii=False)[:100]

    def _context_injector(self) -> str:
        snap = self.tools.plan_ui_snapshot()
        parts: list[str] = []
        if snap["todos"]:
            done = snap["done"]
            total = snap["total"]
            lines = [f"当前待办事项（{done}/{total} 已完成，可用 to-do-items 工具查看、更新或完成）："]
            for i, t in enumerate(snap["todos"], 1):
                st = "已完成" if t.get("status") == "completed" else ("进行中" if t.get("status") == "in_progress" else "未完成")
                lines.append(f"{i}. [{st}] {t.get('text', '')}")
            parts.append("\n".join(lines))
        else:
            parts.append("当前待办事项为空。复杂多步任务可使用 to-do-items 工具创建步骤清单。")
        if self.goal_mode:
            g = snap["goal"]
            if g.get("text"):
                status_str = "已完成" if g.get("completed") else "未完成"
                parts.append(f"goal：{g['text']}\n目标状态：{status_str}（可用 goal 工具创建、修改或在全部达成后调用 complete 标记完成）")
            else:
                parts.append("goal：（尚未明确设定目标文本，请根据用户请求设定目标；完成后用 goal 工具的 complete 标记完成）\n目标状态：未完成")
        return "\n\n".join(parts)

    def start_chat(self, text: str, attachments: list[dict[str, Any]] | None = None) -> None:
        with self.lock:
            if self.running or self.compacting:
                raise RuntimeError("上一条消息仍在处理中，请先停止或等待完成")
            text = (text or "").strip()
            attachments = attachments or []
            if not text and not attachments:
                raise ValueError("消息内容不能为空")
            self.cancel_event = threading.Event()
            self.approvals.cancel_event = self.cancel_event
            self.running = True
            self.current_step = 0
            self.can_resume = False

        preview_files = [{"name": a.get("name", "附件"), "kind": a.get("kind", "file")} for a in attachments]
        self.emit("turn_start", {"text": text, "attachments": preview_files, "session_id": self.session.session_id})
        thread = threading.Thread(target=self._run_chat_worker, args=(text, attachments, True), daemon=True)
        thread.start()

    def resume_task(self) -> dict[str, Any]:
        """Continue an interrupted task without creating a new user question bubble."""
        with self.lock:
            if self.running or self.compacting:
                raise RuntimeError("当前任务正在运行中")
            self.cancel_event = threading.Event()
            self.approvals.cancel_event = self.cancel_event
            self.running = True
            self.current_step = 0
            self.can_resume = False
        self.emit("resume_start", {})
        thread = threading.Thread(target=self._run_chat_worker, args=("", [], False), daemon=True)
        thread.start()
        return {"ok": True}

    def _build_user_message(self, text: str, attachments: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        images: list[dict[str, Any]] = []
        text_sections: list[str] = []
        file_pills: list[dict[str, Any]] = []

        for att in attachments:
            kind = att.get("kind", "image")
            name = str(att.get("name") or "attachment")
            if kind == "file_text":
                content = str(att.get("content") or "")
                if len(content) > 60_000:
                    content = content[:60_000] + "\n...[文件内容过长已截断]"
                text_sections.append(f"--- 附件文件：{name} ---\n{content}\n--- 附件结束：{name} ---")
                file_pills.append({"name": name, "kind": "file"})
            elif kind == "image" and att.get("data_b64"):
                mime = str(att.get("mime_type") or "image/png")
                save_dir = self.config.data_dir / "attachments" / self.session.session_id
                save_dir.mkdir(parents=True, exist_ok=True)
                ext = ".png" if "png" in mime else ".jpg"
                target = save_dir / f"img_{uuid.uuid4().hex[:8]}{ext}"
                target.write_bytes(base64.b64decode(att["data_b64"]))
                images.append(image_block(name, mime, att["data_b64"], str(target)))
                file_pills.append({"name": name, "kind": "image", "preview": f"data:{mime};base64,{att['data_b64']}"})
            else:
                raw_path = str(att.get("path") or "")
                p = Path(raw_path).expanduser()
                if not p.is_absolute():
                    p = self.config.workspace_root / p
                p = p.resolve()
                checked, perr = self.tools.resolve_file(str(p), write=False, tool="attach")
                if checked is None:
                    text_sections.append(f"[附件 {p} 未获授权读取：{perr}]")
                    file_pills.append({"name": p.name, "kind": "file", "path": str(p)})
                    continue
                if not checked.is_file():
                    raise ValueError(f"附件文件不存在：{checked}")
                try:
                    content = self.tools._read_text_file(checked)
                    if len(content) > 30_000:
                        content = content[:30_000] + "\n...[附件内容过长已截断]"
                    text_sections.append(f"--- 附件文件：{checked} ---\n{content}\n--- 附件结束：{checked} ---")
                    file_pills.append({"name": checked.name, "kind": "file", "path": str(checked)})
                except Exception as exc:
                    text_sections.append(f"[无法读取附件 {checked}：{exc}]")
                    file_pills.append({"name": checked.name, "kind": "file", "path": str(checked)})

        combined = text
        if text_sections:
            combined = (combined + "\n\n" if combined else "") + "\n\n".join(text_sections)
        if images and not combined:
            combined = "请查看并分析我发送的图片。"
        msg = make_user_message(combined, images=images if images else None)
        return msg, file_pills

    def _run_chat_worker(self, raw_text: str, attachments: list[dict[str, Any]], is_new_user_turn: bool = True) -> None:
        ui_tool_cards: dict[str, dict[str, Any]] = {}
        current_tc_lookup: dict[int, str] = {}
        ui_results: dict[str, ToolResult] = {}
        seg = {"text": "", "thinking": ""}
        orig_execute = self.tools.execute

        def flush_segment() -> None:
            if seg["text"].strip() or seg["thinking"].strip():
                self._save_ui({"type": "assistant", "text": seg["text"], "thinking": seg["thinking"], "time": time.time()})
            seg["text"] = ""
            seg["thinking"] = ""

        def on_message(msg: dict[str, Any]) -> None:
            self.messages.append(msg)
            self._save_message(msg)

        progress_state = {"last_ts": 0.0, "index_map": {}}

        def on_tool_progress(idx: int, name: str, args_text: str, total_chars: int) -> None:
            now = time.monotonic()
            if now - progress_state["last_ts"] < 0.12 and not args_text.endswith("}"):
                # Send initial name immediately, otherwise throttle
                if progress_state.get("last_name") == name and total_chars > 40:
                    return
            progress_state["last_ts"] = now
            progress_state["last_name"] = name
            self.emit("tool_progress", {"index": idx, "name": name, "chars": total_chars, "preview": args_text[:160]})

        def on_tool_start(tc_id: str, name: str, args: dict[str, Any]) -> None:
            flush_segment()
            current_tc_lookup[id(args)] = tc_id
            summary = self._summarize_args(name, args)
            ui_tool_cards[tc_id] = {"type": "tool", "id": tc_id, "name": name, "args": args, "summary": summary, "status": "running"}
            self.emit("tool_start", {"id": tc_id, "name": name, "args": args, "summary": summary})

        def exec_final(name: str, args: dict[str, Any]) -> str:
            # args here is tc.get("arguments") from run_agent_turn
            res = orig_execute(name, args)
            tc_id = current_tc_lookup.get(id(args))
            if tc_id:
                ui_results[f"tc_{tc_id}"] = res
            return res.model_text

        def on_tool_end(tc_id: str, name: str, args: dict[str, Any], result_text: str, is_err: bool) -> None:
            res = ui_results.get(f"tc_{tc_id}")
            ui_payload = res.ui if res else {}
            denied = bool(ui_payload.get("denied") or "用户拒绝了执行命令" in result_text or "用户拒绝了访问" in result_text)
            status = "denied" if denied else ("error" if is_err else "ok")
            stats = {"added": ui_payload.get("added", 0), "removed": ui_payload.get("removed", 0)}
            summary = self._summarize_args(name, args)
            if name in ("edit_file", "write_file") and (stats["added"] or stats["removed"]):
                summary = f"{summary}  +{stats['added']} -{stats['removed']}"
            card = ui_tool_cards.get(tc_id, {"type": "tool", "id": tc_id, "name": name, "args": args})
            card.update({"status": status, "ui": ui_payload, "summary": summary})
            self._save_ui(card)
            self.emit("tool_end", {
                "id": tc_id,
                "name": name,
                "status": status,
                "summary": summary,
                "ui": ui_payload,
                "result_preview": result_text[:1200],
            })
            if ui_payload.get("kind") == "shell":
                self.terminal_history.append(ui_payload)

        def on_text_chunk(chunk: str) -> None:
            seg["text"] += chunk
            self.emit("text", {"chunk": chunk})

        def on_thinking_chunk(chunk: str) -> None:
            seg["thinking"] += chunk
            self.emit("thinking", {"chunk": chunk})

        try:
            if is_new_user_turn:
                user_msg, display_files = self._build_user_message(raw_text, attachments)
                self._save_ui({'type': 'user', 'text': raw_text, 'files': display_files, 'time': time.time()})
                with self.lock:
                    self.messages.append(user_msg)
                self._save_message(user_msg)
                meta0 = self.store.get_meta(self.session.session_id)
                if meta0.get('title'):
                    self.session.title = meta0['title']
                self.emit('user_persisted', {'text': raw_text, 'files': display_files})
            else:
                # Resume interrupted task: emit lightweight continuation marker
                self.emit("continuation_marker", {"text": "已继续任务"})
                self._save_ui({"type": "continuation", "text": "已继续任务"})

            self.llm.run_agent_turn(
                messages=self.messages,
                tool_specs=self.tools.active_tool_specs(),
                tool_executor=exec_final,
                on_text=on_text_chunk,
                on_thinking=on_thinking_chunk,
                on_tool_progress=on_tool_progress,
                on_tool_start=on_tool_start,
                on_tool_end=on_tool_end,
                on_message=on_message,
                on_notice=lambda msg: self.emit('notice', {'text': msg}),
                on_step=lambda step, mx: self._update_step(step, mx),
                cancel_event=self.cancel_event,
                max_steps=self.config.max_steps,
                context_injector=self._context_injector,
                before_request=self._maybe_auto_compact,
            )
            flush_segment()

            # Goal mode auto-loop: up to 16 rounds; hidden prompt NOT shown as user bubble, UI shows faint "已继续目标"
            goal_rounds = 0
            max_goal_rounds = 16
            while (self.goal_mode and not self.cancel_event.is_set() and goal_rounds < max_goal_rounds):
                g = self.tools.goal
                if g.get("completed"):
                    break
                gtext = g.get("text") or "完成用户设定的目标"
                goal_rounds += 1
                hidden_prompt = f"目标未完成：{gtext}。请继续工作。可用“goal”tool进行目标创建，修改和完成。请结合当前待办继续推进，直到目标达成后调用 goal 工具 complete。"
                hidden_msg = make_user_message(hidden_prompt)
                with self.lock:
                    self.messages.append(hidden_msg)
                self._save_message(hidden_msg)
                self.emit("goal_loop_round", {"round": goal_rounds, "max": max_goal_rounds, "text": f"已继续目标 ({goal_rounds}/{max_goal_rounds})"})
                self._save_ui({"type": "continuation", "text": "已继续目标"})
                self.llm.run_agent_turn(
                    messages=self.messages,
                    tool_specs=self.tools.active_tool_specs(),
                    tool_executor=exec_final,
                    on_text=on_text_chunk,
                    on_thinking=on_thinking_chunk,
                    on_tool_start=on_tool_start,
                    on_tool_end=on_tool_end,
                    on_message=on_message,
                    on_notice=lambda msg: self.emit('notice', {'text': msg}),
                    on_step=lambda step, mx: self._update_step(step, mx),
                    cancel_event=self.cancel_event,
                    max_steps=self.config.max_steps,
                    context_injector=self._context_injector,
                    before_request=self._maybe_auto_compact,
                )
                flush_segment()

            if self.goal_mode and goal_rounds >= max_goal_rounds and not self.tools.goal.get("completed") and not self.cancel_event.is_set():
                self.emit("notice", {"text": f"目标循环已达上限 {max_goal_rounds} 轮，已自动停止（可点击继续任务接着推进）。"})
            flush_segment()
            meta = self.store.get_meta(self.session.session_id)
            if meta.get("title"):
                self.session.title = meta["title"]
            self.can_resume = bool(self.cancel_event.is_set())
            self.emit("done", {
                "can_resume": self.can_resume,
                "stopped": self.cancel_event.is_set(),
                "session_id": self.session.session_id,
                "title": self.session.title,
                "modified_files": self.tools.backups.summary_list(),
            })
            # Schedule AI title generation: 1st answer, then every 5 completed answers
            self.answers_since_title += 1
            if (not self.cancel_event.is_set()) and ((self.answers_since_title == 1) or (self.answers_since_title > 1 and (self.answers_since_title - 1) % 5 == 0)):
                self._schedule_auto_title()
        except LLMError as exc:
            self.can_resume = True
            flush_segment()
            self.emit("error", {"message": str(exc)})
            self._save_ui({"type": "error", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self.can_resume = True
            flush_segment()
            self.emit("error", {"message": f"运行异常：{type(exc).__name__}: {exc}"})
            self._save_ui({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            with self.lock:
                self.running = False
                self.current_step = 0
            self.emit("state_idle", {"session_id": self.session.session_id, "title": self.session.title, "modified_files": self.tools.backups.summary_list()})

    def _update_step(self, step: int, mx: int) -> None:
        self.current_step = step
        self.emit("step", {"current": step, "max": mx})

    def stop(self) -> dict[str, Any]:
        self.cancel_event.set()
        self.tools.kill_all_processes()
        self.emit("notice", {"text": "正在停止当前任务…"})
        return {"ok": True}

    def _compact_messages_sync(self) -> tuple[str, int]:
        keep_tail = self.messages[-4:]
        head = self.messages[:-4]
        summary = self.llm.complete_once(head + [make_user_message(
            "请将以上早期对话压缩为精炼摘要，保留：用户需求与目标、已修改的文件及关键改动、重要命令执行结果、未完成事项与下一步建议。直接输出摘要正文。"
        )], timeout_override=90)
        compact_msg = make_user_message(f"[早期对话摘要]\n{summary}\n\n请结合摘要与后续对话继续工作。")
        self.messages = [compact_msg] + keep_tail
        self.store.rewrite_messages(self.session.session_id, self.messages, self.config.model, self.config.provider)
        self._save_ui({"type": "compact", "summary": summary, "removed_count": len(head)})
        return summary, len(head)

    def _maybe_auto_compact(self, working: list[dict[str, Any]]) -> None:
        if len(self.messages) < 8:
            return
        limit = max(4096, self.config.context_window)
        threshold_tokens = int(limit * self.config.compact_threshold)
        est_tokens = sum(len(message_plain_text(m)) for m in self.messages) * 65 // 100
        if est_tokens < threshold_tokens:
            return
        last_mark = getattr(self, "_last_auto_compact_est", 0)
        if last_mark and est_tokens <= last_mark * 1.05:
            return
        summary, removed = self._compact_messages_sync()
        self._last_auto_compact_est = est_tokens
        working[:] = sanitize_history(self.messages)
        self.emit("compacted", {
            "summary": summary,
            "removed_count": removed,
            "kept_count": 4,
            "auto": True,
            "stats": self.context_stats(),
        })

    def compact_history(self) -> dict[str, Any]:
        with self.lock:
            if self.running or self.compacting:
                raise RuntimeError("当前有任务在运行，暂不能压缩上下文")
            if len(self.messages) < 4:
                return {"ok": False, "message": "对话太短，无需压缩"}
            self.compacting = True

        def worker() -> None:
            try:
                keep_tail = self.messages[-4:]
                head = self.messages[:-4]
                self.emit("notice", {"text": "正在压缩早期对话为摘要…"})
                pre_tokens = sum(len(message_plain_text(m)) for m in head) * 65 // 100
                summary = self.llm.complete_once(head + [make_user_message(
                    "请将以上早期对话压缩为精炼摘要，保留：用户需求与目标、已修改的文件及关键改动、重要命令执行结果、未完成事项与下一步建议。直接输出摘要正文。"
                )], timeout_override=90)
                compact_msg = make_user_message(f"[早期对话摘要]\n{summary}\n\n请结合摘要与后续对话继续工作。")
                self.messages = [compact_msg] + keep_tail
                self.store.rewrite_messages(self.session.session_id, self.messages, self.config.model, self.config.provider)
                self._save_ui({"type": "compact", "summary": summary, "removed_count": len(head)})
                self.emit("compacted", {"summary": summary, "removed_count": len(head), "kept_count": len(keep_tail), "pre_tokens": pre_tokens, "post_tokens": int(len(summary) * 0.65), "stats": self.context_stats()})
            except Exception as exc:
                self.emit("error", {"message": f"上下文压缩失败：{exc}"})
            finally:
                with self.lock:
                    self.compacting = False
                self.emit("state_idle", {"session_id": self.session.session_id, "title": self.session.title, "modified_files": self.tools.backups.summary_list()})

        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "message": "已开始压缩上下文"}

    def test_connection(self, overrides: dict[str, Any]) -> dict[str, Any]:
        import copy
        tmp_cfg = copy.deepcopy(self.config)
        for k in ("provider", "model", "effort"):
            if overrides.get(k):
                setattr(tmp_cfg, k, str(overrides[k]).strip())
        if overrides.get("base_url"):
            tmp_cfg.base_url = str(overrides["base_url"]).strip().rstrip("/")
        if overrides.get("api_key"):
            tmp_cfg.api_key = str(overrides["api_key"]).strip()
        t0 = time.monotonic()
        client = LLMClient(tmp_cfg)
        try:
            reply = client.complete_once([make_user_message("Reply with exactly: OK")], timeout_override=30)
            ms = int((time.monotonic() - t0) * 1000)
            return {"ok": True, "message": f"连接成功（{ms} ms），模型回复：{reply.strip()[:60]!r}"}
        except Exception as exc:
            return {"ok": False, "message": str(exc)[:500]}
        finally:
            client.close()

    def run_manual_command(self, command: str, cwd: str | None = None) -> dict[str, Any]:
        res = self.tools._run_command({"command": command, "cwd": cwd, "timeout_seconds": self.config.command_timeout})
        self.terminal_history.append(res.ui)
        return res.ui

    def read_file_for_viewer(self, path: str) -> dict[str, Any]:
        p = Path(path).expanduser().resolve()
        if not p.is_file() or p.stat().st_size > 2_000_000:
            raise ValueError(f"无法读取文件或文件过大：{p}")
        text = self.tools._read_text_file(p)
        return {"path": str(p), "content": text[:200_000], "truncated": len(text) > 200_000, "size": len(text)}

    def context_stats(self) -> dict[str, int]:
        total_chars = 0
        for m in self.messages:
            total_chars += len(message_plain_text(m))
            for tc in m.get('tool_calls') or []:
                total_chars += len(json.dumps(tc.get('arguments') or {}, ensure_ascii=False))
        return {
            'messages': len(self.messages),
            'chars': total_chars,
            'est_tokens': int(total_chars * 0.65),
            'context_window': self.config.context_window,
            'compact_threshold': self.config.compact_threshold,
        }

    def close(self) -> None:
        self.cancel_event.set()
        self.tools.close()
        self.llm.close()

    # ---------------- Provider presets ----------------

    @property
    def _presets_path(self) -> Path:
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        return self.config.data_dir / "providers.json"

    def list_presets(self) -> list[dict[str, Any]]:
        p = self._presets_path
        if not p.is_file():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def save_preset(self, profile: dict[str, Any]) -> list[dict[str, Any]]:
        name = str(profile.get("name") or "").strip()
        if not name:
            raise ValueError("供应商名称不能为空")
        existing = next((x for x in self.list_presets() if x.get("name") == name), None)
        raw_models = profile.get("models")
        incoming_models = [str(m).strip() for m in raw_models if str(m).strip()] if isinstance(raw_models, list) else []
        single_model = str(profile.get("model") or "").strip()
        if single_model and single_model not in incoming_models:
            incoming_models.append(single_model)
        models = list(incoming_models)
        replace_models = bool(profile.get("replace_models"))
        if existing and not replace_models:
            for m in existing.get("models") or ([existing["model"]] if existing.get("model") else []):
                if m and m not in models:
                    models.append(m)
        model_configs = dict(existing.get("model_configs") or {}) if existing else {}
        if isinstance(profile.get("model_configs"), dict):
            model_configs.update(profile["model_configs"])
        if replace_models:
            model_configs = {k: v for k, v in model_configs.items() if k in models}
        active_model = single_model or (models[0] if models else self.config.model)
        entry = {
            "name": name,
            "provider": str(profile.get("provider") or (existing or {}).get("provider") or self.config.provider),
            "base_url": str(profile.get("base_url") or (existing or {}).get("base_url") or self.config.base_url).rstrip("/"),
            "model": active_model,
            "models": models,
            "model_configs": model_configs,
            "api_key": str(profile.get("api_key") or (existing or {}).get("api_key") or self.config.api_key),
            "effort": str(profile.get("effort") or (existing or {}).get("effort") or self.config.effort),
            "context_window": parse_context_window(profile.get("context_window") or (existing or {}).get("context_window") or self.config.context_window, self.config.context_window),
            "compact_threshold": float(profile.get("compact_threshold") or (existing or {}).get("compact_threshold") or self.config.compact_threshold),
        }
        presets = [x for x in self.list_presets() if x.get("name") != name]
        presets.insert(0, entry)
        self._presets_path.write_text(json.dumps(presets[:50], ensure_ascii=False, indent=2), encoding="utf-8")
        return self.list_public_presets()

    def add_preset_model(self, name: str, model: str, context_window: int | None = None, compact_threshold: float | None = None) -> list[dict[str, Any]]:
        model = (model or "").strip()
        if not model:
            raise ValueError("模型名不能为空")
        presets = self.list_presets()
        target = next((x for x in presets if x.get("name") == name), None)
        if target is None:
            raise ValueError(f"找不到供应商：{name}")
        models = list(target.get("models") or ([target["model"]] if target.get("model") else []))
        if model not in models:
            models.append(model)
        target["models"] = models
        mc = dict(target.get("model_configs") or {})
        mc_entry = dict(mc.get(model) or {})
        if context_window:
            mc_entry["context_window"] = parse_context_window(context_window, 128000)
        if compact_threshold:
            mc_entry["compact_threshold"] = max(0.3, min(float(compact_threshold), 0.95))
        if mc_entry:
            mc[model] = mc_entry
        target["model_configs"] = mc
        self._presets_path.write_text(json.dumps(presets[:50], ensure_ascii=False, indent=2), encoding="utf-8")
        return self.list_public_presets()

    def add_preset_models(self, name: str, models: list[Any]) -> list[dict[str, Any]]:
        presets = self.list_presets()
        target = next((x for x in presets if x.get("name") == name), None)
        if target is None:
            raise ValueError(f"找不到供应商：{name}")
        cur = list(target.get("models") or ([target["model"]] if target.get("model") else []))
        added = 0
        for m in models or []:
            ms = str(m).strip()
            if ms and ms not in cur:
                cur.append(ms)
                added += 1
        if not cur:
            raise ValueError("模型列表不能为空")
        target["models"] = cur
        if not target.get("model"):
            target["model"] = cur[0]
        self._presets_path.write_text(json.dumps(presets[:50], ensure_ascii=False, indent=2), encoding="utf-8")
        return self.list_public_presets()

    def remove_preset_model(self, name: str, model: str) -> list[dict[str, Any]]:
        presets = self.list_presets()
        target = next((x for x in presets if x.get("name") == name), None)
        if target is None:
            raise ValueError(f"找不到供应商：{name}")
        models = [m for m in (target.get("models") or []) if m != model]
        if not models:
            raise ValueError("每个供应商至少保留一个模型")
        target["models"] = models
        if target.get("model") == model:
            target["model"] = models[0]
        (target.get("model_configs") or {}).pop(model, None)
        self._presets_path.write_text(json.dumps(presets[:50], ensure_ascii=False, indent=2), encoding="utf-8")
        return self.list_public_presets()

    def delete_preset(self, name: str) -> list[dict[str, Any]]:
        presets = [x for x in self.list_presets() if x.get("name") != name]
        self._presets_path.write_text(json.dumps(presets, ensure_ascii=False, indent=2), encoding="utf-8")
        return self.list_public_presets()

    def rename_preset(self, old_name: str, new_name: str, base_url: str = "", provider: str = "") -> list[dict[str, Any]]:
        new_name = (new_name or "").strip()
        if not new_name:
            raise ValueError("名称不能为空")
        presets = self.list_presets()
        target = next((x for x in presets if x.get("name") == old_name), None)
        if target is None:
            raise ValueError(f"找不到供应商：{old_name}")
        if new_name != old_name and any(x.get("name") == new_name for x in presets):
            raise ValueError(f"供应商名称「{new_name}」已存在")
        target["name"] = new_name
        if base_url and base_url.strip():
            target["base_url"] = base_url.strip().rstrip("/")
        if provider in ("openai", "anthropic"):
            target["provider"] = provider
        self._presets_path.write_text(json.dumps(presets[:50], ensure_ascii=False, indent=2), encoding="utf-8")
        return self.list_public_presets()

    def list_public_presets(self) -> list[dict[str, Any]]:
        out = []
        for x in self.list_presets():
            out.append({
                "name": x.get("name"),
                "provider": x.get("provider"),
                "base_url": x.get("base_url"),
                "model": x.get("model"),
                "models": x.get("models") or ([x["model"]] if x.get("model") else []),
                "model_configs": x.get("model_configs") or {},
                "effort": x.get("effort", "default"),
                "context_window": x.get("context_window") or 128000,
                "compact_threshold": x.get("compact_threshold") or 0.8,
                "key_tail": ("****" + str(x.get("api_key", ""))[-4:]) if x.get("api_key") else "未设置",
            })
        return out

    def apply_preset(self, name: str, model: str | None = None) -> dict[str, Any]:
        for x in self.list_presets():
            if x.get("name") == name:
                chosen_model = str(model or x.get("model") or "").strip()
                updates = {
                    "provider": x.get("provider"),
                    "base_url": x.get("base_url"),
                    "model": chosen_model,
                    "api_key": x.get("api_key"),
                    "effort": x.get("effort", "default"),
                }
                mc = (x.get("model_configs") or {}).get(chosen_model) or {}
                updates["context_window"] = mc.get("context_window") or x.get("context_window") or 128000
                updates["compact_threshold"] = mc.get("compact_threshold") or x.get("compact_threshold") or 0.8
                return self.update_config(updates)
        raise ValueError(f"找不到供应商预设：{name}")
