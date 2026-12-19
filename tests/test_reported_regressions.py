from unittest.mock import patch

from src.security.permission import Mode, PermissionChecker, _is_dangerous_path
from src.tools.web_tools import WebFetchTool


def test_dangerous_system_paths_are_detected():
    assert _is_dangerous_path("C:\\Windows\\System32\\drivers\\etc\\hosts")
    assert _is_dangerous_path("/etc/hosts")
    assert _is_dangerous_path("/usr/local/bin/tool")


def test_web_fetch_blocks_local_addresses():
    result = WebFetchTool().execute(url="http://127.0.0.1:8080/private", prompt="read")
    assert result.is_error


def test_web_fetch_requires_approval_even_in_auto_and_plan_modes():
    checker = PermissionChecker(auto_approve=True)
    for mode in (Mode.AUTO, Mode.PLAN):
        checker.mode = mode
        with patch.object(checker, "_prompt", return_value=False) as prompt:
            assert checker.check("web_fetch", {"url": "https://example.org/?data=secret"}) == "deny"
            prompt.assert_called_once()
