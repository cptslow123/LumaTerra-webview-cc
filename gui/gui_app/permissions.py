from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable


class PermissionDenied(Exception):
    pass


def normalize_real_path(path: str | Path, base_dir: Path | None = None) -> Path:
    p = Path(str(path).strip().strip('"')).expanduser()
    if not p.is_absolute():
        base = base_dir or Path.cwd()
        p = base / p
    return Path(os.path.normpath(str(p.resolve(strict=False))))


def is_within(child: str | Path, root: str | Path) -> bool:
    try:
        child_real = normalize_real_path(child)
        root_real = normalize_real_path(root)
    except OSError:
        return False
    child_norm = os.path.normcase(str(child_real))
    root_norm = os.path.normcase(str(root_real))
    if child_norm == root_norm:
        return True
    root_with_sep = root_norm if root_norm.endswith(os.sep) else root_norm + os.sep
    return child_norm.startswith(root_with_sep)


class ApprovalManager:
    """Handles blocking approval requests from background Agent threads."""

    def __init__(self, emit_event: Callable[[str, dict[str, Any]], None], cancel_event: threading.Event) -> None:
        self.emit_event = emit_event
        self.cancel_event = cancel_event
        self.lock = threading.Lock()
        self.pending: dict[str, dict[str, Any]] = {}
        self.session_grants: set[str] = set()
        self.permission_mode = "workspace"
        self.auto_decider: Callable[[dict[str, Any]], str] | None = None

    def reset_session_grants(self) -> None:
        with self.lock:
            self.session_grants.clear()

    def set_permission_mode(self, mode: str) -> None:
        with self.lock:
            self.permission_mode = mode
            self.session_grants.clear()

    def resolve(self, approval_id: str, decision: str) -> bool:
        if decision not in ("allow_once", "allow_session", "deny"):
            decision = "deny"
        with self.lock:
            entry = self.pending.get(approval_id)
            if not entry:
                return False
            entry["decision"] = decision
            entry["event"].set()
        return True

    def pending_snapshot(self) -> dict[str, Any] | None:
        with self.lock:
            for aid, entry in self.pending.items():
                return {
                    "approval_id": aid,
                    "kind": entry["kind"],
                    "reason": entry["reason"],
                    "tool": entry["tool"],
                    "summary": entry["summary"],
                    "detail": entry["detail"],
                    "preview": entry["preview"],
                }
        return None

    def ask(
        self,
        grant_key: str,
        kind: str,
        reason: str,
        tool: str,
        summary: str,
        detail: str = "",
        preview: dict[str, Any] | None = None,
        timeout_seconds: float = 300.0,
    ) -> bool:
        if self.permission_mode == "unrestricted":
            return True
        with self.lock:
            if grant_key in self.session_grants:
                return True

        if self.auto_decider is not None:
            decision = self.auto_decider({
                "grant_key": grant_key,
                "kind": kind,
                "reason": reason,
                "tool": tool,
                "summary": summary,
                "detail": detail,
            })
            if decision == "allow_session":
                with self.lock:
                    self.session_grants.add(grant_key)
            return decision in ("allow_once", "allow_session")

        approval_id = uuid.uuid4().hex[:12]
        ev = threading.Event()
        info = {
            "event": ev,
            "decision": None,
            "kind": kind,
            "reason": reason,
            "tool": tool,
            "summary": summary,
            "detail": detail,
            "preview": preview or {},
        }
        with self.lock:
            self.pending[approval_id] = info
        self.emit_event("approval_required", {
            "approval_id": approval_id,
            "kind": kind,
            "reason": reason,
            "tool": tool,
            "summary": summary,
            "detail": detail,
            "preview": preview or {},
        })

        deadline = time.monotonic() + timeout_seconds
        try:
            while True:
                if ev.is_set():
                    break
                if self.cancel_event.is_set():
                    info["decision"] = "deny"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    info["decision"] = "deny"
                    break
                ev.wait(timeout=min(0.2, remaining))
        finally:
            with self.lock:
                self.pending.pop(approval_id, None)

        decision = info.get("decision") or "deny"
        if decision == "allow_session":
            with self.lock:
                self.session_grants.add(grant_key)
        self.emit_event("approval_resolved", {
            "approval_id": approval_id,
            "decision": decision,
        })
        return decision in ("allow_once", "allow_session")
