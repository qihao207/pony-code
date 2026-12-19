# 文件读写编辑工具
"""File-related tools and path-safety utilities.

Each tool follows the project protocol: execute() returns ToolResult,
is_read_only() declares concurrency safety, get_activity_description()
provides a human-readable one-liner for the terminal spinner.
"""

from __future__ import annotations

import os
import hashlib
import re
import shutil
import sys

from pathlib import Path
from typing import Any

from src.config import WORKSPACE_DIR
from src.security.edit_lease import EDIT_LEASES
from src.tools.base import Tool, ToolResult
from src.security.workspace_paths import read_workspace_bytes, write_workspace_text, relative_name

_IGNORE_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv"})


def _action_schema():
    return {
        "type": "string",
        "enum": ["prepare", "apply", "release"],
        "description": (
            "REQUIRED 2-STEP WORKFLOW: First call action='prepare' (with path only) to read latest content "
            "and acquire the edit lease; THEN call action='apply' to commit your change. "
            "Calling apply directly without prepare first will fail with PREPARE_REQUIRED. Use release to drop a lease."
        ),
    }


def _lease_error(code):
    advice = {"FILE_BUSY": "其他 agent 正在编辑，请先做其他任务，稍后 prepare。",
              "PREPARE_REQUIRED": "先 action=prepare 获取最新内容和租约，再基于该内容 apply。",
              "FILE_CHANGED": "文件已改变，请重新 prepare 并根据最新内容重建修改。"}
    return ToolResult(content=f"Error: {code}. No changes made. {advice[code]}", is_error=True, error_code=code)


def _lease_action(path, action, data):
    if action == "release":
        error = EDIT_LEASES.release(path)
        return _lease_error(error) if error else ToolResult(content="Edit lease released.")
    if action == "prepare":
        error = EDIT_LEASES.prepare(path, data)
        if error:
            return _lease_error(error)
        snapshot = data.decode("utf-8", errors="replace") if data is not None else "[File does not exist]"
        return ToolResult(content=f"Edit lease acquired for {EDIT_LEASES.ttl:g} seconds. "
                          "Build your change from this snapshot, then action=apply.\nCurrent content:\n" + snapshot)
    error = EDIT_LEASES.validate(path, data)
    return _lease_error(error) if error else None


def _fmt_size(n: int) -> str:
    """Human-readable file size."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def safe_path(path_str: str, workspace_dir: Path | None = None, *, for_write=False) -> Path:
    from src.security.workspace_paths import resolve_workspace
    return resolve_workspace(path_str, workspace_dir or WORKSPACE_DIR, for_write=for_write)


# ======================================================================
# File-operation tools
# ======================================================================

class FileEditTool(Tool):
    """Edit a file by exact string replacement (matches claude-code's FileEditTool)."""

    MAX_RESULT_CHARS = 5_000

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir.resolve()

    @property
    def maxResultSizeChars(self) -> int:
        return self.MAX_RESULT_CHARS

    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return (
            "精确替换文件中的字符串。支持单次替换（old_string + new_string）或一次原子批量替换同一文件的多处（edits 数组）。"
            "old_string 必须在文件中唯一；replace_all=True 可替换所有出现。"
            "若已用 read_file 完整读过该文件可直接 action=apply；否则先 action=prepare 获取最新内容和租约，再 action=apply 提交。无需哈希，release 可放弃。"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to workspace",
                },
                "old_string": {
                    "type": "string",
                    "description": "Exact text to replace (must be unique in file). Required for single edit unless edits is provided.",
                },
                "new_string": {
                    "type": "string",
                    "description": "Replacement text. Required for single edit unless edits is provided.",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace all occurrences (default: false)",
                },
                "edits": {
                    "type": "array",
                    "description": "Optional list of multiple {old_string, new_string, replace_all?} edits to apply atomically to the same file in one call.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_string": {"type": "string"},
                            "new_string": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["old_string", "new_string"],
                    },
                },
                "action": _action_schema(),
            },
            "required": ["path"],
        }

    def get_activity_description(self, **kwargs: Any) -> str | None:
        p = kwargs.get("path", "")
        edits = kwargs.get("edits")
        if isinstance(edits, list) and edits:
            return f"Batch-editing {p} ({len(edits)} edits)" if p else "Batch-editing file"
        return f"Editing {p}" if p else "Editing file"

    def execute(self, **kwargs: Any) -> ToolResult:
        action = kwargs.get("action", "apply")
        if action not in ("prepare", "apply", "release"):
            return ToolResult(content="Error: invalid action", is_error=True)

        edit_ops: list[tuple[str, str, bool]] = []
        if action == "apply":
            raw_edits = kwargs.get("edits")
            if raw_edits is not None:
                if not isinstance(raw_edits, list) or not raw_edits:
                    return ToolResult(content="Error: edits must be a non-empty list of {old_string, new_string}", is_error=True)
                for idx, item in enumerate(raw_edits, 1):
                    if (not isinstance(item, dict)
                            or not isinstance(item.get("old_string"), str) or not item["old_string"]
                            or not isinstance(item.get("new_string"), str)):
                        return ToolResult(content=f"Error: edits[{idx}] requires nonempty old_string and string new_string", is_error=True)
                    edit_ops.append((item["old_string"], item["new_string"], bool(item.get("replace_all", False))))
            else:
                if (not isinstance(kwargs.get("old_string"), str)
                        or not kwargs["old_string"] or not isinstance(kwargs.get("new_string"), str)):
                    return ToolResult(content="Error: apply requires nonempty old_string and string new_string (or edits list)", is_error=True)
                edit_ops.append((kwargs["old_string"], kwargs["new_string"], bool(kwargs.get("replace_all", False))))

        try:
            path = safe_path(kwargs.get("path", ""), self._ws, for_write=action == "apply")
            if action == "apply":
                from src.features.task_state import check_write
                check_write(path, self._ws)
            with EDIT_LEASES.transaction(path):
                data = read_workspace_bytes(path, self._ws) if path.exists() else None
                result = _lease_action(path, action, data)
                if result is not None:
                    return result
                if data is None:
                    return ToolResult(content="Error: file not found", is_error=True)
                updated = data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
                total_replaced = 0
                for idx, (old, new, rep_all) in enumerate(edit_ops, 1):
                    count = updated.count(old)
                    if count == 0 or (count > 1 and not rep_all):
                        prefix = f"edits[{idx}] " if len(edit_ops) > 1 else ""
                        return ToolResult(content=f"Error: {prefix}old_string matches {count} times; use unique text or replace_all.", is_error=True)
                    updated = updated.replace(old, new) if rep_all else updated.replace(old, new, 1)
                    total_replaced += count if rep_all else 1
                write_workspace_text(path, self._ws, updated)
                EDIT_LEASES.release(path)
                return ToolResult(content=f"Replaced {total_replaced} occurrence(s) in {path} ({len(edit_ops)} edit(s)). Lease released.",
                                  file_state=hashlib.sha256(read_workspace_bytes(path, self._ws)).hexdigest())
        except Exception as exc:
            return ToolResult(content=f"Error editing file: {exc}", is_error=True)


# ======================================================================
# File-operation tools
# ======================================================================

class ReadFile(Tool):
    """Read the contents of a workspace file."""

    MAX_CHARS = 30000
    MAX_RESULT_CHARS = 80_000  # matches claude-code FileReadTool

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir.resolve()

    @property
    def maxResultSizeChars(self) -> int:
        return self.MAX_RESULT_CHARS

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return "读取工作区内UTF-8或GBK文本；优先UTF-8，解码失败后尝试GBK，支持按行分页"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to workspace",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-based line number to start reading from. 当读取大文件时使用此参数分页，只看某一行的区间而不是整个文件。省略则从第 1 行开始",
                },
                "end_line": {
                    "type": "integer",
                    "description": "1-based line number to end reading at (inclusive). 与 start_line 一起精确指定行区间",
                },
            },
            "required": ["path"],
        }

    def is_read_only(self) -> bool:
        return True

    def get_activity_description(self, **kwargs: Any) -> str | None:
        p = kwargs.get("path", "")
        return f"Reading {p}" if p else "Reading file"

    def execute(self, **kwargs: Any) -> ToolResult:
        path_str = kwargs.get("path", "")
        start_line = kwargs.get("start_line")
        end_line = kwargs.get("end_line")

        # 参数校验：行号必须是正整数；若只给一个，另一个自动补全
        if start_line is not None and not isinstance(start_line, int) or start_line is not None and start_line < 1:
            return ToolResult(content="Error: start_line 必须是 >= 1 的整数", is_error=True)
        if end_line is not None and not isinstance(end_line, int) or end_line is not None and end_line < 1:
            return ToolResult(content="Error: end_line 必须是 >= 1 的整数", is_error=True)
        if start_line is not None and end_line is not None and end_line < start_line:
            return ToolResult(content=f"Error: end_line({end_line}) 必须 >= start_line({start_line})", is_error=True)

        try:
            path = safe_path(path_str, self._ws)
        except ValueError as e:
            return ToolResult(content=str(e), is_error=True)
        if not path.is_file():
            return ToolResult(content=f"Error: file not found: {path_str!r}", is_error=True)

        try:
            data = read_workspace_bytes(path, self._ws)
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                try:
                    text = data.decode("gbk")
                except UnicodeDecodeError as exc:
                    raise ValueError("文件无法按UTF-8或GBK解码，请确认它是文本文件及其编码") from exc
            # Match read_text's universal-newline behavior for both encodings.
            text = text.replace("\r\n", "\n").replace("\r", "\n")
            all_lines = text.splitlines()
        except Exception as e:
            return ToolResult(content=f"Error reading file: {e}", is_error=True)

        total = len(all_lines)
        # 打印行号（1 起始），并支持 start/end 行号分页
        if start_line is not None or end_line is not None:
            s = (start_line - 1) if start_line is not None else 0
            e = end_line if end_line is not None else total
            if s >= total:
                return ToolResult(content=f"Error: start_line {start_line} 超出文件范围（共 {total} 行）", is_error=True)
            numbered = [f"{i+1:6d} | {ln}" for i, ln in enumerate(all_lines[s:e], start=s)]
            return ToolResult(content="\n".join(numbered))

        # Full-file read also registers an edit-lease snapshot when uncontested,
        # avoiding a redundant write_file/edit_file(action="prepare") round-trip.
        try:
            with EDIT_LEASES.transaction(path):
                EDIT_LEASES.prepare(path, data)
        except Exception:
            pass
        return ToolResult(content=text)


class WriteFile(Tool):
    """Write content to a workspace file."""

    MAX_RESULT_CHARS = 5_000

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir.resolve()

    @property
    def maxResultSizeChars(self) -> int:
        return self.MAX_RESULT_CHARS

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return (
            "将内容写入工作区内的指定文件。覆盖前先 action=prepare 获取最新内容和租约，再 apply。"
            "新文件可以直接 apply；无需哈希。release 可放弃租约。"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to workspace",
                },
                "content": {
                    "type": "string",
                    "description": "Content to write to the file",
                },
                "action": _action_schema(),
            },
            "required": ["path"],
            "allOf": [{"if": {"properties": {"action": {"const": "apply"}}},
                       "then": {"required": ['content']}}],
        }

    def get_activity_description(self, **kwargs: Any) -> str | None:
        p = kwargs.get("path", "")
        return f"Writing {p}" if p else "Writing file"

    def execute(self, **kwargs: Any) -> ToolResult:
        action = kwargs.get("action", "apply")
        if action not in ("prepare", "apply", "release"):
            return ToolResult(content="Error: invalid action", is_error=True)
        if action == "apply" and not isinstance(kwargs.get("content"), str):
            return ToolResult(content="Error: apply requires string content", is_error=True)
        try:
            path = safe_path(kwargs.get("path", ""), self._ws, for_write=action == "apply")
            if action == "apply":
                from src.features.task_state import check_write
                check_write(path, self._ws)
            with EDIT_LEASES.transaction(path):
                data = read_workspace_bytes(path, self._ws) if path.exists() else None
                result = _lease_action(path, action, data)
                if result is not None:
                    return result
                write_workspace_text(path, self._ws, kwargs["content"])
                EDIT_LEASES.release(path)
                return ToolResult(content=f"Wrote {len(kwargs['content'])} chars to {path}. Lease released.",
                                  file_state=hashlib.sha256(read_workspace_bytes(path, self._ws)).hexdigest())
        except Exception as exc:
            return ToolResult(content=f"Error writing file: {exc}", is_error=True)


class ListFiles(Tool):
    """List files in a workspace directory."""

    MAX_ENTRIES = 200
    MAX_RESULT_CHARS = 8_000

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir.resolve()

    @property
    def maxResultSizeChars(self) -> int:
        return self.MAX_RESULT_CHARS

    @property
    def name(self) -> str:
        return "list_files"

    @property
    def description(self) -> str:
        return "列出工作区内指定目录的文件和子目录"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Directory or file path relative to workspace (default '.')",
                },
            },
            "required": [],
        }

    def is_read_only(self) -> bool:
        return True

    def get_activity_description(self, **kwargs: Any) -> str | None:
        p = kwargs.get("path", ".")
        return f"Listing {p}"

    def execute(self, **kwargs: Any) -> ToolResult:
        dir_path_str = kwargs.get("path", ".")
        try:
            dir_path = safe_path(dir_path_str, self._ws)
        except ValueError as e:
            return ToolResult(content=str(e), is_error=True)
        if not dir_path.is_dir():
            return ToolResult(content=f"Error: not a directory: {dir_path_str!r}", is_error=True)

        entries: list[str] = []
        n_files = 0
        n_dirs = 0
        for p in sorted(dir_path.iterdir()):
            if p.name in _IGNORE_DIRS:
                continue
            try:safe_path(p.relative_to(self._ws).as_posix(),self._ws)
            except (ValueError,OSError):continue
            if p.is_dir():
                n_dirs += 1
                entries.append(f"  {p.name}/")
            else:
                n_files += 1
                size = _fmt_size(p.stat().st_size)
                entries.append(f"  {p.name}  ({size})")

        total = len(entries)
        truncated = total > self.MAX_ENTRIES
        if truncated:
            entries = entries[: self.MAX_ENTRIES]
            entries.append(f"  ... (truncated at {self.MAX_ENTRIES}, {total} total)")

        if entries:
            suffix = "" if truncated else f"\n[已完整列出：共 {n_files} 个文件、{n_dirs} 个子目录" + ("，无子目录，无需再调用 glob/list_files]" if n_dirs == 0 else "]")
            return ToolResult(content=(
                f"Contents of {dir_path_str} ({min(total, self.MAX_ENTRIES)} entries):\n"
                + "\n".join(entries)
                + suffix
            ))
        return ToolResult(content=f"Contents of {dir_path_str}: (empty)")


class SearchFiles(Tool):
    """Search for a string across text files in the workspace."""

    MAX_RESULTS = 100
    MAX_LINE_CHARS = 300
    MAX_RESULT_CHARS = 12_000

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir.resolve()

    @property
    def maxResultSizeChars(self) -> int:
        return self.MAX_RESULT_CHARS

    @property
    def name(self) -> str:
        return "search_files"

    @property
    def description(self) -> str:
        return "在工作区内的文本文件中搜索关键词"

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search keyword",
                },
                "path": {
                    "type": "string",
                    "description": "Directory or file path relative to workspace (default '.')",
                },
            },
            "required": ["query"],
        }

    def is_read_only(self) -> bool:
        return True

    def get_activity_description(self, **kwargs: Any) -> str | None:
        q = kwargs.get("query", "")
        return f"Searching for '{q}'" if q else "Searching"

    def execute(self, **kwargs: Any) -> ToolResult:
        query: str = kwargs.get("query", "")
        root_str = kwargs.get("path", ".")
        try:
            root = safe_path(root_str, self._ws)
        except ValueError as e:
            return ToolResult(content=str(e), is_error=True)
        if not root.exists():
            return ToolResult(content=f"Error: path not found: {root_str!r}", is_error=True)
        if not (root.is_dir() or root.is_file()):
            return ToolResult(content=f"Error: not a file or directory: {root_str!r}", is_error=True)

        # Try ripgrep first for speed on large projects
        # Managed reads validate each file instead of delegating unchecked IO to rg.

        # Fall back to pure Python
        return ToolResult(content=self._slow_search(query, root, root_str))

    # ------------------------------------------------------------------
    # ripgrep accelerated search
    # ------------------------------------------------------------------

    def _rg_search(self, query: str, root: Path) -> str | None:
        """Try ripgrep. Returns None if rg is unavailable or times out."""
        import subprocess
        rg = shutil.which("rg")
        if rg is None:
            # 兜底:寻找常见安装路径中的 rg
            candidates = [
                Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "rg.exe",
                Path(sys.executable).parent / "rg.exe",
                Path(os.environ.get("USERPROFILE", "")) / ".cargo" / "bin" / "rg.exe",
            ]
            for p in candidates:
                if p.is_file():
                    rg = str(p)
                    break
        if rg is None:
            return None
        try:
            ignores: list[str] = []
            for d in _IGNORE_DIRS:
                ignores += ["--glob", f"!{d}", "--glob", f"!{d}/**"]
            proc = subprocess.run(
                [
                    rg, "--no-heading", "--line-number",
                    "--max-count", str(self.MAX_RESULTS),
                    *ignores,
                    "--", query, ".",
                ],
                cwd=str(root),
                capture_output=True, text=True, timeout=10,
                encoding="utf-8", errors="replace",
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None

        output = proc.stdout.rstrip()
        if proc.returncode == 1 and not output:
            return f"No matches for {query!r}"
        if not output:
            return None

        lines = output.split("\n")
        truncated = len(lines) > self.MAX_RESULTS
        if truncated:
            lines = lines[: self.MAX_RESULTS]

        result_lines: list[str] = []
        for line in lines:
            if len(line) > self.MAX_LINE_CHARS + 50:
                line = line[: self.MAX_LINE_CHARS + 50] + "..."
            # Normalize "path:line:content" groups split on the FIRST ":\d+:" (Windows drive colons are safe).
            m = re.match(r"^(.*):(\d+):(.*)$", line)
            if m:
                line = f"{m.group(1)}:{m.group(2)}: {m.group(3).lstrip()}"
            result_lines.append(line)

        header = f"Search results for {query!r} ({len(result_lines)} matches):\n"
        if truncated:
            return header + "\n".join(result_lines) + f"\n  ... (truncated at {self.MAX_RESULTS} results)"
        return header + "\n".join(result_lines) if result_lines else f"No matches for {query!r}"

    # ------------------------------------------------------------------
    # Pure-Python fallback
    # ------------------------------------------------------------------

    def _slow_search(self, query: str, root: Path, label: str) -> str:
        results: list[str] = []
        candidates = [root] if root.is_file() else sorted(root.rglob("*"))
        for fpath in candidates:
            if not root.is_file() and (any(p.name in _IGNORE_DIRS for p in fpath.parents) or fpath.name in _IGNORE_DIRS):
                continue
            if not fpath.is_file():
                continue

            try:
                lines = read_workspace_bytes(fpath, self._ws).decode("utf-8").splitlines()
            except (UnicodeDecodeError, OSError, ValueError):
                continue

            for lineno, line in enumerate(lines, start=1):
                if query not in line:
                    continue
                rel = fpath.relative_to(self._ws)
                if len(line) > self.MAX_LINE_CHARS:
                    line = line[: self.MAX_LINE_CHARS] + "..."
                results.append(f"{rel}:{lineno}: {line}")
                if len(results) >= self.MAX_RESULTS:
                    break
            if len(results) >= self.MAX_RESULTS:
                break

        if not results:
            return f"No matches for {query!r} in {label}"

        header = f"Search results for {query!r} ({min(len(results), self.MAX_RESULTS)} matches):\n"
        if len(results) >= self.MAX_RESULTS:
            return header + "\n".join(results) + f"\n  ... (truncated at {self.MAX_RESULTS} results)"
        return header + "\n".join(results)


class GlobTool(Tool):
    """Fast file pattern matching using glob patterns.

    Matches Claude Code's Glob tool: finds files by pattern (e.g. "src/**/*.ts")
    without needing shell find/ls commands.
    """

    MAX_RESULTS = 500
    MAX_RESULT_CHARS = 8_000

    def __init__(self, workspace_dir: Path) -> None:
        self._ws = workspace_dir

    @property
    def name(self) -> str:
        return "glob"

    @property
    def description(self) -> str:
        return (
            "- 按通配符模式匹配文件路径，结果按修改时间降序排列\n"
            "- 知道文件命名模式时用 Glob 精准查找（如 `src/**/*.py`、`**/*.md`），"
            "探索目录结构时用 list_files\n"
            "- 支持 *, **, ?, [] 通配符\n"
            "- 不要用 run_shell 的 find 或 ls 代替——Glob 更快更安全"
        )

    @property
    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "文件匹配模式，支持通配符 *, **, ?, []。如 src/**/*.py 或 **/*.md",
                },
            },
            "required": ["pattern"],
        }

    @property
    def maxResultSizeChars(self) -> int | None:
        return self.MAX_RESULT_CHARS

    def is_read_only(self) -> bool:
        return True

    def get_activity_description(self, **kwargs: Any) -> str | None:
        return f"glob({kwargs.get('pattern', '*')})"

    def execute(self, pattern: str = "", **kwargs: Any) -> ToolResult:
        ws = self._ws
        try:
            pattern = relative_name(pattern, pattern=True)
            matches = []
            for match in sorted(ws.glob(pattern)):
                try:safe_path(match.relative_to(ws).as_posix(),ws)
                except (ValueError,OSError):continue
                matches.append(match)
        except Exception as e:
            return ToolResult(content=f"Glob 模式错误: {e}", is_error=True)

        if not matches:
            return ToolResult(content=f"没有匹配 '{pattern}' 的文件")

        # Compute name column width for alignment
        max_name_len = max((len(m.name) for m in matches), default=20)
        lines = []
        count = 0
        for m in matches:
            if count >= self.MAX_RESULTS:
                lines.append(f"... (还有 {len(matches) - self.MAX_RESULTS} 个结果未显示)")
                break
            rel = str(m.relative_to(ws)).replace("\\", "/")
            try:
                size = m.stat().st_size
                size_str = _fmt_size(size)
            except OSError:
                size_str = "?"
            name_part = m.name.ljust(max_name_len + 2)
            lines.append(f"{rel}  ({size_str})")
            count += 1

        header = f"匹配 '{pattern}': {len(matches)} 个文件\n\n"
        body = "\n".join(lines)
        result = header + body
        if len(result) > self.MAX_RESULT_CHARS:
            result = result[:self.MAX_RESULT_CHARS] + "\n... [truncated]"
        return ToolResult(content=result)


# ---------------------------------------------------------------------------
# Self-test (call from main.py at startup)
# ---------------------------------------------------------------------------

def self_test() -> None:
    """Run a quick smoke-test of ``safe_path`` in a temp workspace."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp).resolve()

        # --- allowed ---
        assert safe_path("a.txt", ws) == ws / "a.txt"
        assert safe_path("sub/a.txt", ws) == ws / "sub" / "a.txt"

        # --- escape via .. ---
        try:
            safe_path("../secret.txt", ws)
            raise AssertionError("Expected ValueError for ../secret.txt")
        except ValueError:
            pass

        # --- absolute path ---
        try:
            safe_path("/etc/passwd", ws)
            raise AssertionError("Expected ValueError for /etc/passwd")
        except ValueError:
            pass
