"""Save new Markdown plans in a fixed workspace directory, never arbitrary paths."""
import re
from pathlib import Path

from src.agent.cancellation import check_cancelled
from src.security.edit_lease import EDIT_LEASES, current_owner
from src.security.workspace_paths import resolve_workspace, write_workspace_text
from src.tools.base import Tool, ToolResult


class SavePlanTool(Tool):
    name = "save_plan"
    description = (
        "将方案保存为工作区 .pony/plans/ 下的新 Markdown 文件，Plan 模式也可用。"
        "filename 只传英文或数字开头、含字母数字下划线短横线的 .md 文件名，不能传目录。"
        "仅新建，不覆盖同名文件；方案更新请另存新版本。仅保存文本，不执行方案。"
    )
    MAX_CONTENT = 100_000
    FILENAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}\.md$"

    def __init__(self, workspace_dir):
        self._ws = Path(workspace_dir).resolve(strict=True)

    @property
    def input_schema(self):
        return {
            "type": "object", "additionalProperties": False,
            "properties": {
                "filename": {"type": "string", "pattern": self.FILENAME_PATTERN,
                             "maxLength": 83, "description": "例如 implementation-plan.md；不要包含目录"},
                "content": {"type": "string", "minLength": 1, "maxLength": self.MAX_CONTENT,
                            "description": "完整 Markdown 方案文本"},
            },
            "required": ["filename", "content"],
        }

    def get_activity_description(self, **kwargs):
        return f"Saving plan: {kwargs.get('filename', '')}"

    def execute(self, **kwargs):
        filename, content = kwargs.get("filename"), kwargs.get("content")
        if (set(kwargs) - {"filename", "content"} or not isinstance(filename, str)
                or re.fullmatch(self.FILENAME_PATTERN, filename) is None
                or not isinstance(content, str) or not content.strip() or len(content) > self.MAX_CONTENT):
            return ToolResult("Invalid filename or Markdown content; only filename and content are accepted.",
                              True, error_code="INVALID_ARGUMENTS")
        relative = f".pony/plans/{filename}"
        try:
            check_cancelled()
            # Anchor to the workspace, not a resolved plans directory: otherwise
            # a substituted .pony/plans symlink could become a trusted root.
            path = resolve_workspace(relative, self._ws, for_write=True)
            from src.features.task_state import check_write
            check_write(path, self._ws)
            with EDIT_LEASES.transaction(path):
                if path.exists():
                    return ToolResult("Plan already exists; choose a new version filename. Nothing overwritten.",
                                      True, error_code="PLAN_EXISTS")
                lease = EDIT_LEASES.get(path)
                if lease and lease.owner != current_owner():
                    return ToolResult("Another agent holds the edit lease; choose another filename or try later.",
                                      True, error_code="FILE_BUSY")
                # O_EXCL / CREATE_NEW also rejects an external process racing
                # to create the target after the existence check.
                write_workspace_text(path, self._ws, content, exclusive=True)
                EDIT_LEASES.release(path)
            return ToolResult(f"Plan saved: {relative}. Only the Markdown plan was saved; no implementation executed.")
        except FileExistsError:
            return ToolResult("Plan already exists; choose a new version filename. Nothing overwritten.",
                              True, error_code="PLAN_EXISTS")
        except (ValueError, PermissionError) as exc:
            return ToolResult(f"Plan path denied: {exc}", True, error_code="PLAN_PATH_DENIED")
        except OSError as exc:
            return ToolResult(f"Cannot save plan: {exc}", True, error_code="PLAN_WRITE_FAILED")
