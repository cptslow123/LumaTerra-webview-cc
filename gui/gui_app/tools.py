from __future__ import annotations

import difflib
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AppConfig
from .firecrawl import FirecrawlClient, FirecrawlError
from .permissions import ApprovalManager, is_within, normalize_real_path

IGNORED_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next"}
MAX_MODEL_TEXT = 20_000
MAX_READ_CHARS_DEFAULT = 30_000
MAX_FILE_SIZE_SEARCH = 2 * 1024 * 1024


@dataclass
class ToolResult:
    model_text: str
    ui: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "read_file",
        "description": "读取本地文本或代码文件内容，返回带行号的内容。修改文件前应先 read_file 查看真实内容。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径（相对工作区目录或绝对路径）"},
                "start_line": {"type": "integer", "description": "起始行号（从 1 开始，默认 1）"},
                "end_line": {"type": "integer", "description": "结束行号（包含，默认读到末尾）"},
                "max_chars": {"type": "integer", "description": "最多返回字符数，默认 30000"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "新建或完整覆盖写入文件内容。已存在文件会自动备份后再覆盖。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目标文件路径"},
                "content": {"type": "string", "description": "要写入的完整文本内容"},
                "overwrite": {"type": "boolean", "description": "文件已存在时是否允许覆盖，默认 true"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": "在文件中精确替换一段文本（old_text 替换为 new_text）。old_text 默认必须在文件中唯一匹配。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目标文件路径"},
                "old_text": {"type": "string", "description": "要被替换的原始文本（必须与文件内容完全一致）"},
                "new_text": {"type": "string", "description": "替换后的文本"},
                "replace_all": {"type": "boolean", "description": "是否替换所有出现位置，默认 false"},
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "list_dir",
        "description": "列出目录树结构（文件名、类型、大小），忽略 .git/node_modules/__pycache__ 等目录。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录路径，默认 '.'（工作区根目录）"},
                "max_depth": {"type": "integer", "description": "递归深度 1-4，默认 2"},
                "max_entries": {"type": "integer", "description": "最多显示条目数，默认 200"},
            },
            "required": [],
        },
    },
    {
        "name": "search_files",
        "description": "按关键词或正则搜索文件内容，返回匹配的文件路径与行号。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "要搜索的关键词或正则表达式"},
                "path": {"type": "string", "description": "搜索范围目录或单个文件，默认 '.'"},
                "glob": {"type": "string", "description": "文件名过滤，如 *.py 或 *.ts"},
                "is_regex": {"type": "boolean", "description": "query 是否按正则表达式解释，默认 false"},
                "max_results": {"type": "integer", "description": "最多返回匹配条数，默认 50"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "apply_patch",
        "description": "批量执行多个文件的新建、精确替换或删除操作。会先检查所有操作合法再写入，写入前自动备份。",
        "parameters": {
            "type": "object",
            "properties": {
                "operations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["create", "update", "delete"]},
                            "path": {"type": "string"},
                            "content": {"type": "string", "description": "create 时的文件完整内容"},
                            "old_text": {"type": "string", "description": "update 时要替换的原始文本"},
                            "new_text": {"type": "string", "description": "update 时的新文本"},
                        },
                        "required": ["action", "path"],
                    },
                }
            },
            "required": ["operations"],
        },
    },
    {
        "name": "run_command",
        "description": "使用 PowerShell（pwsh 优先）执行命令，适合运行测试、脚本或查看环境信息。工作区模式下非只读命令需用户审批。",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的 PowerShell 命令"},
                "cwd": {"type": "string", "description": "执行工作目录，默认工作区根目录"},
                "timeout_seconds": {"type": "integer", "description": "超时秒数，默认使用配置（120 秒），范围 5-600"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "web_search",
        "description": "使用 Firecrawl 联网搜索最新信息、新闻、文档或网页链接，返回标题、URL 与摘要。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键词"},
                "limit": {"type": "integer", "description": "结果数量 1-10，默认 5"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_scrape",
        "description": "使用 Firecrawl 抓取指定 URL 网页的正文 Markdown 内容。",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "网页 URL（http/https）"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "to-do-items",
        "description": "管理当前会话的待办事项列表（拆解步骤、查看、更新、标记完成）。处理复杂多步任务时先 set 创建步骤，完成某一步后及时标记完成，用户界面会实时显示进度。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["view", "set", "add", "update"], "description": "view 查看；set 用完整列表替换；add 追加任务；update 更新任务状态或文本"},
                "items": {"type": "array", "items": {"type": "string"}, "description": "action 为 set 时的完整任务文本列表"},
                "task": {"type": "string", "description": "action 为 add 时要添加的任务文本"},
                "id": {"type": "integer", "description": "action 为 update 时要更新的任务编号（从 1 开始）"},
                "status": {"type": "string", "enum": ["pending", "in_progress", "completed"], "description": "任务状态：pending 待做，in_progress 进行中，completed 已完成（划掉）"},
            },
            "required": ["action"],
        },
    },
    {
        "name": "goal",
        "description": "管理当前任务目标（goal 模式）。可创建目标、修改目标描述、或在确认目标全部达成后标记目标完成（complete）。只有全部目标要求真正满足后才调用 complete。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "update", "complete", "view"], "description": "create 创建目标，update 修改目标，complete 标记目标已完成，view 查看当前目标"},
                "goal": {"type": "string", "description": "目标的具体内容描述（create/update 时必填）"},
            },
            "required": ["action"],
        },
    },
]



def find_shell(pwsh_path: str = "") -> str:
    if pwsh_path and Path(pwsh_path).is_file():
        return pwsh_path
    env_pwsh = os.environ.get("PWSH_PATH", "").strip()
    if env_pwsh and Path(env_pwsh).is_file():
        return env_pwsh
    which_pwsh = shutil.which("pwsh")
    if which_pwsh:
        return which_pwsh
    known_pwsh = Path(os.environ.get("USERPROFILE", str(Path.home()))) / ".cache/codex-runtimes/codex-primary-runtime/dependencies/native/powershell/pwsh.exe"
    if known_pwsh.is_file():
        return str(known_pwsh)
    return shutil.which("powershell") or "powershell.exe"


_SAFE_READONLY_PREFIXES = (
    "get-childitem", "gci", "ls ", "dir ",
    "get-content", "gc ", "cat ", "type ",
    "get-location", "pwd",
    "rg ", "findstr ",
    "python --version", "python -v", "node --version", "git status", "git log", "git diff",
)
_DANGEROUS_TOKENS = (
    ">", "|", ";", "&&", "& ", "`", "$(",
    "remove-", "set-", "new-", "invoke-", "start-", "stop-", "clear-",
    "move-", "copy-", "rename-", "out-", "add-", "export-", "import-",
    "del ", "rm ", "rmdir", "mkdir", "curl", "wget", "iwr", "irm",
)


def is_readonly_command(command: str) -> bool:
    c = command.strip().lower()
    if not c:
        return False
    for tok in _DANGEROUS_TOKENS:
        if tok in c:
            return False
    if c in ("ls", "dir", "pwd", "rg", "gci"):
        return True
    return any(c.startswith(prefix) for prefix in _SAFE_READONLY_PREFIXES)


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    try:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def build_unified_diff(old_text: str, new_text: str, path_label: str) -> tuple[list[dict[str, Any]], int, int]:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    sm = difflib.SequenceMatcher(a=old_lines, b=new_lines)
    result: list[dict[str, Any]] = []
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for offset in range(i2 - i1):
                result.append({"type": "context", "old_no": i1 + offset + 1, "new_no": j1 + offset + 1, "text": old_lines[i1 + offset]})
        else:
            if tag in ("replace", "delete"):
                for offset in range(i2 - i1):
                    removed += 1
                    result.append({"type": "del", "old_no": i1 + offset + 1, "new_no": None, "text": old_lines[i1 + offset]})
            if tag in ("replace", "insert"):
                for offset in range(j2 - j1):
                    added += 1
                    result.append({"type": "add", "old_no": None, "new_no": j1 + offset + 1, "text": new_lines[j1 + offset]})
    return result, added, removed


def _diff_to_text(diff_lines: list[dict[str, Any]], max_lines: int = 80) -> str:
    lines: list[str] = []
    for d in diff_lines[:max_lines]:
        prefix = "+" if d["type"] == "add" else ("-" if d["type"] == "del" else " ")
        lines.append(f"{prefix} {d['text']}")
    if len(diff_lines) > max_lines:
        lines.append(f"...（diff 共 {len(diff_lines)} 行，其余省略）")
    return "\n".join(lines)


class BackupTracker:
    """Tracks baseline file contents per session for cumulative diffs and restore."""

    def __init__(self, backups_root: Path, session_id: str) -> None:
        self.backups_root = backups_root
        self.session_id = session_id
        self.root = backups_root / session_id
        self.files_dir = self.root / "baseline"
        self.index_path = self.root / "index.json"
        self.lock = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        self.index: dict[str, dict[str, Any]] = {}
        if self.index_path.is_file():
            try:
                self.index = json.loads(self.index_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.index = {}

    def _save_index(self) -> None:
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.index, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.index_path)

    def ensure_baseline(self, abs_path: Path) -> None:
        key = os.path.normcase(str(abs_path))
        with self.lock:
            if key in self.index:
                return
            existed = abs_path.is_file()
            baseline_file = ""
            if existed:
                target = self.files_dir / f"{len(self.index):04d}_{abs_path.name}"
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(abs_path, target)
                baseline_file = str(target)
            self.index[key] = {
                "path": str(abs_path),
                "existed": existed,
                "baseline_file": baseline_file,
                "first_seen": time.time(),
            }
            self._save_index()

    def _current_and_base(self, entry: dict[str, Any]) -> tuple[str, str, bool]:
        p = Path(entry["path"])
        base_text = ""
        if entry.get("existed") and entry.get("baseline_file") and Path(entry["baseline_file"]).is_file():
            base_text = Path(entry["baseline_file"]).read_text(encoding="utf-8", errors="replace")
        exists_now = p.is_file()
        cur_text = p.read_text(encoding="utf-8", errors="replace") if exists_now else ""
        return base_text, cur_text, exists_now

    def summary_list(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for key in sorted(self.index.keys()):
            entry = self.index[key]
            base_text, cur_text, exists_now = self._current_and_base(entry)
            _, added, removed = build_unified_diff(base_text, cur_text, entry["path"])
            if not entry["existed"] and not exists_now:
                continue
            status = "added" if (not entry["existed"] and exists_now) else ("deleted" if (entry["existed"] and not exists_now) else "modified")
            items.append({
                "path": entry["path"],
                "status": status,
                "added": added,
                "removed": removed,
                "changed": added > 0 or removed > 0,
            })
        return items

    def diff_for_path(self, abs_path: Path) -> dict[str, Any]:
        key = os.path.normcase(str(abs_path))
        with self.lock:
            entry = self.index.get(key)
        if entry is None:
            cur_text = abs_path.read_text(encoding="utf-8", errors="replace") if abs_path.is_file() else ""
            diff_lines, added, removed = build_unified_diff("", cur_text, str(abs_path))
            return {"path": str(abs_path), "tracked": False, "exists": abs_path.is_file(), "diff_lines": diff_lines, "added": added, "removed": removed}
        base_text, cur_text, exists_now = self._current_and_base(entry)
        diff_lines, added, removed = build_unified_diff(base_text, cur_text, entry["path"])
        return {
            "path": str(abs_path),
            "tracked": True,
            "exists": exists_now,
            "existed_at_start": entry["existed"],
            "diff_lines": diff_lines,
            "added": added,
            "removed": removed,
            "content": cur_text,
        }

    def restore(self, abs_path: Path) -> dict[str, Any]:
        key = os.path.normcase(str(abs_path))
        with self.lock:
            entry = self.index.get(key)
        if not entry:
            raise ValueError(f"该文件不在本次会话的修改跟踪记录中：{abs_path}")
        safety_dir = self.root / "pre_restore"
        safety_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        if abs_path.is_file():
            shutil.copy2(abs_path, safety_dir / f"{stamp}_{abs_path.name}")
        if entry["existed"] and entry["baseline_file"] and Path(entry["baseline_file"]).is_file():
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(entry["baseline_file"], abs_path)
            msg = "已恢复到本次会话修改前的原始内容"
        else:
            if abs_path.exists():
                abs_path.unlink()
            msg = "已删除本次会话新建的文件（恢复前已留备份）"
        return {"path": str(abs_path), "message": msg}


class ToolExecutor:
    def __init__(self, config: AppConfig, approvals: ApprovalManager) -> None:
        self.config = config
        self.approvals = approvals
        self.session_id = "default"
        self.session_dir: Path | None = None
        self.backups = BackupTracker(config.data_dir / "backups", "default")
        self._fc: FirecrawlClient | None = None
        self._proc_lock = threading.Lock()
        self._active_procs: list[subprocess.Popen[Any]] = []
        self.enable_web_tools = config.enable_tools
        self.todos: list[dict[str, Any]] = []
        self.goal: dict[str, Any] = {"text": "", "completed": False}
        self._state_lock = threading.Lock()
        self.on_state_change = None

    def set_session(self, session_id: str) -> None:
        self.session_id = session_id
        self.session_dir = self.config.data_dir / "attachments" / session_id
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.backups = BackupTracker(self.config.data_dir / "backups", session_id)
        self.load_plan_state()

    def close(self) -> None:
        self.kill_all_processes()
        if self._fc is not None:
            self._fc.close()
            self._fc = None

    def kill_all_processes(self) -> None:
        with self._proc_lock:
            procs = list(self._active_procs)
        for proc in procs:
            _kill_process_tree(proc)

    def _get_firecrawl(self) -> FirecrawlClient:
        if self._fc is None or self._fc.api_key != self.config.firecrawl_api_key or self._fc.base_url != self.config.firecrawl_base_url:
            if self._fc is not None:
                self._fc.close()
            self._fc = FirecrawlClient(self.config.firecrawl_api_key, self.config.firecrawl_base_url)
        return self._fc

    def active_tool_specs(self) -> list[dict[str, Any]]:
        specs: list[dict[str, Any]] = []
        for spec in TOOL_SPECS:
            if spec["name"] in ("web_search", "web_scrape") and not (self.config.enable_tools and self.enable_web_tools) and spec["name"] not in ("to-do-items", "goal"):
                continue
            specs.append(spec)
        return specs


    @property
    def _plan_file(self) -> Path:
        return self.config.data_dir / "sessions" / f"{self.session_id}.plan.json"

    def load_plan_state(self) -> None:
        with self._state_lock:
            p = self._plan_file
            self.todos = []
            self.goal = {"text": "", "completed": False}
            if p.is_file():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    self.todos = data.get("todos", []) if isinstance(data.get("todos"), list) else []
                    self.goal = data.get("goal") if isinstance(data.get("goal"), dict) else {"text": "", "completed": False}
                except (ValueError, OSError):
                    pass

    def _save_plan_state(self) -> None:
        with self._state_lock:
            self._plan_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._plan_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"todos": self.todos, "goal": self.goal}, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._plan_file)
        if callable(self.on_state_change):
            try:
                self.on_state_change(self.plan_ui_snapshot())
            except Exception:
                pass

    def plan_ui_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            total = len(self.todos)
            done = sum(1 for t in self.todos if t.get("status") == "completed")
            return {"todos": list(self.todos), "done": done, "total": total, "goal": dict(self.goal)}

    def todo_text_summary(self) -> str:
        if not self.todos:
            return "当前待办列表为空。"
        lines = []
        for i, t in enumerate(self.todos, 1):
            mark = "✅ [已完成]" if t.get("status") == "completed" else ("🔵 [进行中]" if t.get("status") == "in_progress" else "⬜ [待办]")
            lines.append(f"{i}. {mark} {t.get('text', '')}")
        done = sum(1 for t in self.todos if t.get("status") == "completed")
        return f"当前待办进度：{done}/{len(self.todos)} 已完成\n" + "\n".join(lines)

    def _tool_to_do_items(self, args: dict[str, Any]) -> ToolResult:
        action = str(args.get("action") or "view").lower()
        with self._state_lock:
            if action == "view":
                pass
            elif action == "set":
                raw_items = args.get("items")
                if isinstance(raw_items, list):
                    new_todos = []
                    for it in raw_items:
                        if isinstance(it, str):
                            new_todos.append({"text": it, "status": "pending"})
                        elif isinstance(it, dict):
                            st = it.get("status", "pending")
                            new_todos.append({"text": str(it.get("text") or it.get("title") or ""), "status": st if st in ("pending", "in_progress", "completed") else "pending"})
                    self.todos = new_todos
            elif action == "add":
                txt = str(args.get("task") or "").strip()
                if txt:
                    self.todos.append({"text": txt, "status": "pending"})
            elif action == "update":
                tid = args.get("id")
                try:
                    idx = int(tid) - 1
                except (TypeError, ValueError):
                    return ToolResult(model_text="update 需要提供整数 id（从 1 开始）", is_error=True)
                if not (0 <= idx < len(self.todos)):
                    return ToolResult(model_text=f"待办编号 {tid} 不存在（当前共 {len(self.todos)} 项）", is_error=True)
                st = str(args.get("status") or "").strip()
                if st in ("pending", "in_progress", "completed"):
                    self.todos[idx]["status"] = st
                if args.get("text"):
                    self.todos[idx]["text"] = str(args["text"])
            else:
                return ToolResult(model_text=f"不支持的 to-do-items action: {action}", is_error=True)
        self._save_plan_state()
        snap = self.plan_ui_snapshot()
        return ToolResult(
            model_text=self.todo_text_summary(),
            ui={"kind": "todo", "done": snap["done"], "total": snap["total"], "todos": snap["todos"]},
        )

    def _tool_goal(self, args: dict[str, Any]) -> ToolResult:
        action = str(args.get("action") or "view").lower()
        with self._state_lock:
            if action == "view":
                txt = self.goal.get("text") or "（尚未设置目标）"
                state_str = "已完成" if self.goal.get("completed") else "进行中"
            elif action == "create":
                g = str(args.get("goal") or "").strip()
                if not g:
                    return ToolResult(model_text="create 目标需要提供 goal 文本", is_error=True)
                self.goal = {"text": g, "completed": False}
            elif action == "update":
                g = str(args.get("goal") or "").strip()
                if not g:
                    return ToolResult(model_text="update 目标需要提供 goal 文本", is_error=True)
                self.goal["text"] = g
                self.goal["completed"] = False
            elif action == "complete":
                self.goal["completed"] = True
            else:
                return ToolResult(model_text=f"不支持的 goal action: {action}", is_error=True)
        self._save_plan_state()
        if action == "view":
            msg = f"当前目标（{state_str}）：{txt}"
        elif action == "complete":
            msg = f"目标已标记完成：{self.goal.get('text', '')}"
        else:
            msg = f"目标已{'创建' if action == 'create' else '更新'}：{self.goal.get('text', '')}"
        return ToolResult(model_text=msg, ui={"kind": "goal", **self.plan_ui_snapshot()["goal"]})

    def resolve_file(self, raw_path: str, write: bool, tool: str) -> tuple[Path | None, str | None]:
        if not raw_path or not str(raw_path).strip():
            return None, "路径参数不能为空"
        ws = self.config.workspace_root
        abs_path = normalize_real_path(raw_path, ws)
        if not is_within(abs_path, ws) and self.config.permission_mode != "unrestricted":
            ok = self.approvals.ask(
                grant_key=("out_of_bounds_write" if write else "out_of_bounds_read"),
                kind="out_of_bounds_write" if write else "out_of_bounds_read",
                reason="目标路径在工作区之外",
                tool=tool,
                summary=f"{'写入/修改' if write else '读取/访问'}：{abs_path}",
                detail=f"工作区目录：{ws}\n目标路径：{abs_path}",
                preview={"path": str(abs_path)},
            )
            if not ok:
                return None, f"用户拒绝了访问工作区外的路径：{abs_path}。请勿强行访问，请换一种方式或询问用户。"
        return abs_path, None

    def execute(self, name: str, arguments: dict[str, Any]) -> ToolResult:
        try:
            if name == "read_file":
                return self._read_file(arguments)
            if name == "write_file":
                return self._write_file(arguments)
            if name == "edit_file":
                return self._edit_file(arguments)
            if name == "list_dir":
                return self._list_dir(arguments)
            if name == "search_files":
                return self._search_files(arguments)
            if name == "apply_patch":
                return self._apply_patch(arguments)
            if name == "run_command":
                return self._run_command(arguments)
            if name == "web_search":
                return self._web_search(arguments)
            if name == "web_scrape":
                return self._web_scrape(arguments)
            if name == "to-do-items":
                return self._tool_to_do_items(arguments)
            if name == "goal":
                return self._tool_goal(arguments)
            return ToolResult(model_text=f"未知工具：{name}", ui={}, is_error=True)
        except Exception as exc:
            return ToolResult(model_text=f"工具 {name} 执行失败：{type(exc).__name__}: {exc}", ui={"error": str(exc)}, is_error=True)

    @staticmethod
    def _read_text_file(path: Path) -> str:
        raw = path.read_bytes()
        if b"\x00" in raw[:8192]:
            raise ValueError(f"这是二进制文件，不能作为文本读取：{path.name}")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("gb18030", errors="replace")

    def _read_file(self, args: dict[str, Any]) -> ToolResult:
        abs_path, err = self.resolve_file(str(args.get("path", "")), write=False, tool="read_file")
        if abs_path is None:
            return ToolResult(err or "路径无效", is_error=True)
        if not abs_path.exists():
            return ToolResult(model_text=f"文件不存在：{abs_path}", is_error=True)
        if abs_path.is_dir():
            return ToolResult(model_text=f"这是目录而不是文件：{abs_path}（请使用 list_dir）", is_error=True)
        try:
            text = self._read_text_file(abs_path)
        except ValueError as exc:
            return ToolResult(model_text=str(exc), is_error=True)
        lines = text.splitlines()
        total_lines = len(lines)
        start = max(1, int(args.get("start_line") or 1))
        end = int(args["end_line"]) if args.get("end_line") else total_lines
        end = min(end, total_lines)
        max_chars = max(500, min(int(args.get("max_chars") or MAX_READ_CHARS_DEFAULT), 80_000))
        selected = lines[start - 1 : max(start - 1, end)] if start <= total_lines else []
        out_lines: list[str] = []
        used_chars = 0
        last_emitted = max(0, start - 1)
        for idx, line in enumerate(selected, start=start):
            rendered = f"{idx:5d}→{line}"
            if used_chars + len(rendered) > max_chars:
                break
            out_lines.append(rendered)
            used_chars += len(rendered) + 1
            last_emitted = idx
        header = f"文件：{abs_path}（共 {total_lines} 行，本次显示第 {start}–{last_emitted} 行）\n"
        model_text = header + "\n".join(out_lines)
        if len(model_text) > MAX_MODEL_TEXT:
            model_text = model_text[:MAX_MODEL_TEXT] + "\n...[结果过长已截断，请用 start_line/end_line 分段读取]"
        return ToolResult(
            model_text=model_text,
            ui={
                "kind": "file",
                "path": str(abs_path),
                "start_line": start,
                "end_line": last_emitted,
                "total_lines": total_lines,
                "preview": "\n".join(selected[:60])[:6000],
            },
        )

    def _write_file(self, args: dict[str, Any]) -> ToolResult:
        raw_path = str(args.get("path", ""))
        content = str(args.get("content", ""))
        abs_path, err = self.resolve_file(raw_path, write=True, tool="write_file")
        if abs_path is None:
            return ToolResult(err or "路径无效", is_error=True)
        overwrite = args.get("overwrite", True)
        if isinstance(overwrite, str):
            overwrite = overwrite.lower() not in ("false", "0", "no")
        if abs_path.exists() and abs_path.is_dir():
            return ToolResult(model_text=f"目标是目录，无法作为文件写入：{abs_path}", is_error=True)
        if abs_path.exists() and not overwrite:
            return ToolResult(model_text=f"文件已存在且 overwrite=false，未覆盖：{abs_path}", is_error=True)

        existed = abs_path.is_file()
        old_text = self._read_text_file(abs_path) if existed else ""
        self.backups.ensure_baseline(abs_path)
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(content, encoding="utf-8")
        diff_lines, added, removed = build_unified_diff(old_text, content, abs_path.name)
        return ToolResult(
            model_text=f"已写入文件：{abs_path}（{len(content)} 字符，+{added} / -{removed} 行）",
            ui={
                "kind": "diff",
                "action": "create" if not existed else "write",
                "path": str(abs_path),
                "added": added,
                "removed": removed,
                "diff_lines": diff_lines[:400],
                "truncated": len(diff_lines) > 400,
            },
        )

    @staticmethod
    def _apply_edit_to_text(content: str, old_text: str, new_text: str, replace_all: bool, label: str) -> tuple[str, str | None]:
        if not old_text:
            return content, f"{label}：old_text 不能为空"
        count = content.count(old_text)
        if count == 0:
            hint = ""
            first_line = old_text.strip().splitlines()[0][:60] if old_text.strip() else ""
            if first_line and first_line[:20] in content:
                hint = "（文件中找到了部分相似首行，请先用 read_file 核对缩进、空格与换行）"
            return content, f"{label}：未找到要替换的 old_text。{hint}"
        if count > 1 and not replace_all:
            return content, f"{label}：old_text 匹配到 {count} 处，不唯一。请补充更多上下文使其唯一，或设置 replace_all=true。"
        new_content = content.replace(old_text, new_text) if replace_all else content.replace(old_text, new_text, 1)
        return new_content, None

    def _edit_file(self, args: dict[str, Any]) -> ToolResult:
        abs_path, err = self.resolve_file(str(args.get("path", "")), write=True, tool="edit_file")
        if abs_path is None:
            return ToolResult(err or "路径无效", is_error=True)
        if not abs_path.is_file():
            return ToolResult(model_text=f"文件不存在：{abs_path}（新建文件请用 write_file 或 apply_patch）", is_error=True)
        old_content = self._read_text_file(abs_path)
        replace_all = args.get("replace_all", False)
        if isinstance(replace_all, str):
            replace_all = replace_all.lower() in ("true", "1", "yes")
        new_content, edit_err = self._apply_edit_to_text(
            old_content,
            str(args.get("old_text", "")),
            str(args.get("new_text", "")),
            bool(replace_all),
            abs_path.name,
        )
        if edit_err:
            return ToolResult(model_text=edit_err, ui={"path": str(abs_path)}, is_error=True)
        self.backups.ensure_baseline(abs_path)
        abs_path.write_text(new_content, encoding="utf-8")
        diff_lines, added, removed = build_unified_diff(old_content, new_content, abs_path.name)
        return ToolResult(
            model_text=f"已修改 {abs_path}：+{added} / -{removed} 行。\n修改片段：\n{_diff_to_text(diff_lines, max_lines=60)}",
            ui={
                "kind": "diff",
                "action": "edit",
                "path": str(abs_path),
                "added": added,
                "removed": removed,
                "diff_lines": diff_lines[:400],
                "truncated": len(diff_lines) > 400,
            },
        )

    def _apply_patch(self, args: dict[str, Any]) -> ToolResult:
        ops = args.get("operations")
        if not isinstance(ops, list) or not ops:
            return ToolResult(model_text="apply_patch 需要非空 operations 数组", is_error=True)
        if len(ops) > 50:
            return ToolResult(model_text="单次 apply_patch 最多 50 个操作", is_error=True)

        planned: list[dict[str, Any]] = []
        virtual_fs: dict[str, str] = {}

        def read_virtual(p: Path) -> str | None:
            k = os.path.normcase(str(p))
            if k in virtual_fs:
                return virtual_fs[k]
            if p.is_file():
                return self._read_text_file(p)
            return None

        try:
            for idx, op in enumerate(ops, start=1):
                action = str(op.get("action", "")).lower()
                if action not in ("create", "update", "delete"):
                    return ToolResult(model_text=f"第 {idx} 项 action 无效：{action}（仅支持 create/update/delete）", is_error=True)
                abs_path, err = self.resolve_file(str(op.get("path", "")), write=True, tool="apply_patch")
                if abs_path is None:
                    return ToolResult(model_text=f"第 {idx} 项路径被拒绝：{err}", is_error=True)
                cur = read_virtual(abs_path)
                if action == "create":
                    if cur is not None:
                        return ToolResult(model_text=f"第 {idx} 项预检失败：文件已存在，create 不允许覆盖：{abs_path}（请改用 update）", is_error=True)
                    content = str(op.get("content") or "")
                    virtual_fs[os.path.normcase(str(abs_path))] = content
                    planned.append({"action": "create", "path": abs_path, "new": content, "old": ""})
                elif action == "update":
                    if cur is None:
                        return ToolResult(model_text=f"第 {idx} 项预检失败：文件不存在：{abs_path}", is_error=True)
                    new_text, edit_err = self._apply_edit_to_text(cur, str(op.get("old_text") or ""), str(op.get("new_text") or ""), False, abs_path.name)
                    if edit_err:
                        return ToolResult(model_text=f"第 {idx} 项预检失败：{edit_err}", is_error=True)
                    virtual_fs[os.path.normcase(str(abs_path))] = new_text
                    planned.append({"action": "update", "path": abs_path, "old": cur, "new": new_text})
                else:
                    if cur is None or abs_path.is_dir():
                        return ToolResult(model_text=f"第 {idx} 项预检失败：删除目标不存在或是目录（不支持删目录）：{abs_path}", is_error=True)
                    planned.append({"action": "delete", "path": abs_path, "old": cur, "new": ""})
        except ValueError as exc:
            return ToolResult(model_text=f"预检读取文件失败：{exc}（未修改任何文件）", is_error=True)

        results: list[dict[str, Any]] = []
        model_lines: list[str] = []
        for item in planned:
            p: Path = item["path"]
            try:
                self.backups.ensure_baseline(p)
                if item["action"] == "delete":
                    p.unlink()
                else:
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(item["new"], encoding="utf-8")
                diff_lines, added, removed = build_unified_diff(item["old"], item["new"], p.name)
                ui_item = {
                    "kind": "diff",
                    "action": item["action"],
                    "path": str(p),
                    "added": added,
                    "removed": removed,
                    "diff_lines": diff_lines[:300],
                }
                results.append(ui_item)
                model_lines.append(f"{item['action']} {p}：+{added} / -{removed} 行")
            except Exception as exc:
                model_lines.append(f"{item['action']} {p} 失败：{exc}（注意：前面已列出的操作已成功执行）")
                results.append({"kind": "error", "path": str(p), "error": str(exc)})

        has_error = any(r.get("kind") == "error" for r in results)
        return ToolResult(
            model_text="补丁执行结果：\n" + "\n".join(model_lines),
            ui={"kind": "patch", "items": results},
            is_error=has_error,
        )

    def _list_dir(self, args: dict[str, Any]) -> ToolResult:
        target = str(args.get("path") or ".")
        abs_path, err = self.resolve_file(target, write=False, tool="list_dir")
        if abs_path is None:
            return ToolResult(err or "路径无效", is_error=True)
        if not abs_path.exists() or not abs_path.is_dir():
            return ToolResult(model_text=f"目录不存在：{abs_path}", is_error=True)
        max_depth = max(1, min(int(args.get("max_depth") or 2), 4))
        max_entries = max(10, min(int(args.get("max_entries") or 200), 1000))
        lines: list[str] = [f"{abs_path}/"]
        state = {"count": 0, "truncated": False}

        def should_ignore(c: Path) -> bool:
            if c.is_dir() and c.name in IGNORED_DIRS:
                return True
            if c.is_dir() and c.name == "backups" and c.parent.name == "data":
                return True
            return False

        def walk(d: Path, prefix: str, depth: int) -> None:
            if state["count"] >= max_entries:
                state["truncated"] = True
                return
            try:
                children = sorted([c for c in d.iterdir() if not should_ignore(c)], key=lambda c: (not c.is_dir(), c.name.lower()))
            except OSError as exc:
                lines.append(f"{prefix}[无法读取目录：{exc}]")
                return
            for c in children:
                if state["count"] >= max_entries:
                    state["truncated"] = True
                    return
                state["count"] += 1
                if c.is_dir():
                    lines.append(f"{prefix}📁 {c.name}/")
                    if depth < max_depth:
                        walk(c, prefix + "  ", depth + 1)
                else:
                    try:
                        size_kb = c.stat().st_size / 1024
                        lines.append(f"{prefix}   {c.name} ({size_kb:.1f} KB)")
                    except OSError:
                        lines.append(f"{prefix}   {c.name}")

        walk(abs_path, "  ", 1)
        if state["truncated"]:
            lines.append(f"...[条目过多，已截断在 {max_entries} 项]")
        return ToolResult(model_text="\n".join(lines)[:MAX_MODEL_TEXT], ui={"kind": "dir", "path": str(abs_path), "text": "\n".join(lines[:120])})

    def _search_files(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query") or "")
        if not query:
            return ToolResult(model_text="query 不能为空", is_error=True)
        abs_path, err = self.resolve_file(str(args.get("path") or "."), write=False, tool="search_files")
        if abs_path is None:
            return ToolResult(err or "路径无效", is_error=True)
        glob = str(args.get("glob") or "")
        is_regex = args.get("is_regex", False)
        if isinstance(is_regex, str):
            is_regex = is_regex.lower() in ("true", "1", "yes")
        max_results = max(1, min(int(args.get("max_results") or 50), 200))

        rg_path = shutil.which("rg")
        matches: list[dict[str, Any]] = []
        used_rg = False
        if rg_path:
            cmd = [rg_path, "-n", "--no-heading", "--color", "never", "--max-filesize", "2M",
                   "-g", "!node_modules", "-g", "!.git", "-g", "!__pycache__"]
            if not is_regex:
                cmd.append("-F")
            if glob:
                cmd.extend(["-g", glob])
            cmd.extend(["--", query, str(abs_path)])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
                used_rg = True
                for line in proc.stdout.splitlines():
                    m = re.match(r"^(.*):(\d+):(.*)$", line)
                    if m:
                        matches.append({"path": m.group(1), "line": int(m.group(2)), "text": m.group(3)[:200]})
                        if len(matches) >= max_results:
                            break
            except (OSError, subprocess.TimeoutExpired):
                matches = []

        if not used_rg:
            try:
                pattern = re.compile(query) if is_regex else None
            except re.error as exc:
                return ToolResult(model_text=f"正则表达式无效：{exc}", is_error=True)
            files_to_scan: list[Path] = []
            if abs_path.is_file():
                files_to_scan = [abs_path]
            elif abs_path.is_dir():
                for root, dirs, files in os.walk(abs_path):
                    dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
                    for fn in files:
                        if glob and not Path(fn).match(glob):
                            continue
                        fp = Path(root) / fn
                        try:
                            if fp.stat().st_size > MAX_FILE_SIZE_SEARCH:
                                continue
                        except OSError:
                            continue
                        files_to_scan.append(fp)
                        if len(files_to_scan) >= 5000:
                            break
            for fp in files_to_scan:
                if len(matches) >= max_results:
                    break
                try:
                    raw = fp.read_bytes()
                    if b"\x00" in raw[:4096]:
                        continue
                    text = raw.decode("utf-8", errors="ignore")
                except OSError:
                    continue
                for lineno, line in enumerate(text.splitlines(), start=1):
                    hit = bool(pattern.search(line)) if pattern else (query.lower() in line.lower())
                    if hit:
                        matches.append({"path": str(fp), "line": lineno, "text": line.strip()[:200]})
                        if len(matches) >= max_results:
                            break

        if not matches:
            return ToolResult(model_text=f"未找到匹配 {query!r} 的内容（范围：{abs_path}）。", ui={"kind": "search", "query": query, "matches": []})
        lines = [f"共找到 {len(matches)} 处匹配（范围：{abs_path}）："]
        for m in matches:
            lines.append(f"{m['path']}:{m['line']}: {m['text']}")
        return ToolResult(model_text="\n".join(lines), ui={"kind": "search", "query": query, "matches": matches[:100]})

    def run_shell(
        self,
        command: str,
        cwd: Path,
        timeout_seconds: int,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        shell = find_shell(self.config.pwsh_path)
        encoding_prefix = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; $OutputEncoding=[System.Text.Encoding]::UTF8; "
        script = encoding_prefix + command
        cmd_args = [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script]
        # Never pop up a visible terminal window for pwsh/powershell/rg/taskkill
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0  # SW_HIDE
        t0 = time.monotonic()
        proc = subprocess.Popen(
            cmd_args,
            cwd=str(cwd),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creation_flags,
            startupinfo=startupinfo,
        )
        with self._proc_lock:
            self._active_procs.append(proc)

        out_q: queue.Queue[tuple[str, str]] = queue.Queue()

        def reader(stream: Any, label: str) -> None:
            try:
                for line in iter(stream.readline, ""):
                    out_q.put((label, line))
            except Exception:
                pass
            finally:
                out_q.put((label, ""))

        threading.Thread(target=reader, args=(proc.stdout, "stdout"), daemon=True).start()
        threading.Thread(target=reader, args=(proc.stderr, "stderr"), daemon=True).start()

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        state = {"out_done": False, "err_done": False, "timed_out": False, "cancelled": False, "killed_at": 0.0}

        try:
            while True:
                now = time.monotonic()
                if cancel_event.is_set() and not state["cancelled"]:
                    state["cancelled"] = True
                    state["killed_at"] = now
                    _kill_process_tree(proc)
                if (now - t0) > timeout_seconds and not state["timed_out"]:
                    state["timed_out"] = True
                    state["killed_at"] = now
                    _kill_process_tree(proc)
                try:
                    while True:
                        label, chunk = out_q.get_nowait()
                        if label == "stdout":
                            if chunk == "":
                                state["out_done"] = True
                            else:
                                stdout_parts.append(chunk)
                        else:
                            if chunk == "":
                                state["err_done"] = True
                            else:
                                stderr_parts.append(chunk)
                except queue.Empty:
                    pass

                if proc.poll() is not None:
                    if state["out_done"] and state["err_done"]:
                        break
                    if not state.get("exit_seen_at"):
                        state["exit_seen_at"] = now
                    elif (now - state["exit_seen_at"]) > 0.5:
                        break
                else:
                    time.sleep(0.02)

                if state["killed_at"] and (now - state["killed_at"]) > 4.0:
                    break
        finally:
            if state["timed_out"] or state["cancelled"] or proc.poll() is None:
                _kill_process_tree(proc)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except Exception:
                    pass
            with self._proc_lock:
                if proc in self._active_procs:
                    self._active_procs.remove(proc)

        duration_ms = int((time.monotonic() - t0) * 1000)
        exit_code = proc.returncode
        if exit_code is None:
            exit_code = -1 if state["timed_out"] else -2
        return {
            "shell": Path(shell).name,
            "command": command,
            "cwd": str(cwd),
            "stdout": "".join(stdout_parts),
            "stderr": "".join(stderr_parts),
            "exit_code": exit_code,
            "timed_out": state["timed_out"],
            "cancelled": state["cancelled"],
            "duration_ms": duration_ms,
        }

    def _run_command(self, args: dict[str, Any]) -> ToolResult:
        command = str(args.get("command") or "").strip()
        if not command:
            return ToolResult(model_text="command 不能为空", is_error=True)
        cwd = normalize_real_path(str(args.get("cwd") or self.config.workspace_root), self.config.workspace_root)
        if not cwd.exists() or not cwd.is_dir():
            return ToolResult(model_text=f"执行目录不存在：{cwd}", is_error=True)
        try:
            timeout_val = int(args.get("timeout_seconds")) if args.get("timeout_seconds") is not None else self.config.command_timeout
        except (TypeError, ValueError):
            timeout_val = self.config.command_timeout
        timeout_val = max(5, min(timeout_val, 600))

        if self.config.permission_mode != "unrestricted":
            cwd_outside = not is_within(cwd, self.config.workspace_root)
            if cwd_outside:
                # Out-of-workspace cwd uses its own grant dimension so shell_exec session grant cannot bypass workspace sandbox via cwd
                ok_cwd = self.approvals.ask(
                    grant_key="out_of_bounds_shell_cwd",
                    kind="out_of_bounds_write",
                    reason="命令执行目录 cwd 在工作区之外",
                    tool="run_command",
                    summary=f"越界目录执行：{cwd}",
                    detail=f"工作区目录：{self.config.workspace_root}\n目标执行目录：{cwd}\n命令：{command}",
                    preview={"command": command, "cwd": str(cwd), "timeout": timeout_val},
                )
                if not ok_cwd:
                    return ToolResult(
                        model_text=f"用户拒绝在越界目录执行命令（cwd={cwd}）。请在工作区内执行，不要尝试绕过目录限制。",
                        ui={"kind": "shell", "command": command, "cwd": str(cwd), "stdout": "", "stderr": "越界工作目录被拒绝", "exit_code": None, "denied": True, "duration_ms": 0},
                        is_error=True,
                    )
            if not is_readonly_command(command):
                ok = self.approvals.ask(
                    grant_key="shell_exec",
                    kind="shell_exec",
                    reason="命令可能修改文件、系统状态或执行外部程序",
                    tool="run_command",
                    summary=f"Bash: {command[:140]}",
                    detail=command,
                    preview={"command": command, "cwd": str(cwd), "timeout": timeout_val},
                )
                if not ok:
                    return ToolResult(
                        model_text=f"用户拒绝了执行命令：{command}\n请不要重复尝试同一命令；如需修改文件，请改用 write_file / edit_file 工具，或向用户说明原因。",
                        ui={"kind": "shell", "command": command, "cwd": str(cwd), "stdout": "", "stderr": "用户拒绝了本次执行", "exit_code": None, "denied": True, "duration_ms": 0},
                        is_error=True,
                    )

        res = self.run_shell(command, cwd, timeout_val, self.approvals.cancel_event)
        out = res["stdout"].strip()
        err = res["stderr"].strip()
        parts: list[str] = []
        if res["timed_out"]:
            parts.append(f"命令超时（>{timeout_val}s），已强制终止整棵进程树。")
        if res["cancelled"]:
            parts.append("命令被用户取消/停止。")
        parts.append(f"Exit code: {res['exit_code']}（耗时 {res['duration_ms']} ms）")
        parts.append(f"stdout:\n{out}" if out else "")
        parts.append(f"stderr:\n{err}" if err else "")
        if not out and not err:
            parts.append("（命令无输出）")
        model_text = "\n".join(p for p in parts if p)
        if len(model_text) > MAX_MODEL_TEXT:
            model_text = model_text[:13000] + "\n\n...[中间输出过长已截断]...\n\n" + model_text[-6000:]
        ui = {"kind": "shell", **res, "stdout": res["stdout"][:80_000], "stderr": res["stderr"][:40_000]}
        is_err = bool(res["timed_out"] or (res["exit_code"] not in (0, None) and not res["cancelled"]))
        return ToolResult(model_text=model_text, ui=ui, is_error=is_err)

    def _web_search(self, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query") or "")
        try:
            limit_i = int(args.get("limit", 5))
        except (TypeError, ValueError):
            limit_i = 5
        try:
            text, items = self._get_firecrawl().search(query, limit=limit_i)
        except FirecrawlError as exc:
            return ToolResult(model_text=f"联网搜索失败：{exc}", ui={"kind": "web", "error": str(exc)}, is_error=True)
        return ToolResult(model_text=text, ui={"kind": "web", "mode": "search", "query": query, "items": items})

    def _web_scrape(self, args: dict[str, Any]) -> ToolResult:
        url = str(args.get("url") or "")
        try:
            text = self._get_firecrawl().scrape(url)
        except FirecrawlError as exc:
            return ToolResult(model_text=f"网页抓取失败：{exc}", ui={"kind": "web", "error": str(exc)}, is_error=True)
        return ToolResult(
            model_text=text,
            ui={"kind": "web", "mode": "scrape", "url": url, "preview": text[:1500]},
        )
