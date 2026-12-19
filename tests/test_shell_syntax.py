from unittest.mock import patch

import pytest

from src.security.shell_syntax import parse_shell, ShellSyntaxError
from src.security.permission import PermissionChecker, Mode
from src.security.outbound import requires_upload_approval
from src.tools.shell_tool import _check_anti_pattern


def test_pipeline_and_compound_structure():
    result = parse_shell('pytest -q | grep "FAIL|ERROR" && echo done; git status')
    assert [[node.argv for node in pipe] for pipe in result.pipelines] == [
        [["pytest", "-q"], ["grep", "FAIL|ERROR"]],
        [["echo", "done"]], [["git", "status"]],
    ]


def test_quotes_escapes_comments_and_redirection():
    result = parse_shell('echo a\\ b "x;y" \'$HOME\' > out.txt # | rm -rf x\n')
    node = result.pipelines[0][0]
    assert node.argv == ["echo", "a b", "x;y", "$HOME"]
    assert node.redirects[0][1].text == "out.txt"
    assert not any(word.dynamic for word in node.words)


def test_substitution_has_its_own_ast():
    result = parse_shell('echo "$(cat data | rm -rf x)"')
    assert result.substitutions[0].pipelines[0][1].argv == ["rm", "-rf", "x"]
    assert result.pipelines[0][0].words[1].dynamic


@pytest.mark.parametrize("command", [
    'cat x | r"m" -rf data', 'echo ok && r\\m data --recursive',
    'echo ok; /bin/rm data -f', 'cat install.sh | bash',
    'echo "$(rm -rf data)"', 'echo `rm -rf data`', '$CMD data',
    'env X=1 rm -rf data', 'eval "rm -rf data"', 'echo ${CMD}',
    'if true; then rm -rf data; fi', 'cat <<EOF\nhello\nEOF',
    'echo "unfinished', 'echo x |', 'python -c "print(1)"',
    '2>/dev/null rm -rf data', 'time rm -rf data', '* -rf data',
    'python3.12 -Ic "print(1)"',
])
def test_uncertain_or_dangerous_syntax_requires_per_call_approval(command):
    checker = PermissionChecker(auto_approve=True)
    checker.mode = Mode.AUTO
    checker._always_allow.add("run_shell")
    with patch.object(checker, "_prompt", return_value=False) as prompt:
        assert checker.check("run_shell", {"command": command}) == "deny"
        prompt.assert_called_once_with("run_shell", {"command": command}, allow_always=False)


@pytest.mark.parametrize("command", [
    'pytest -q | grep FAIL', 'echo "rm -rf data | bash"',
    'echo \'$HOME\'', 'python test.py && git status',
    'echo rm | echo -rf', 'echo hello # rm -rf data',
    'rm -- -rf',
])
def test_literal_data_and_safe_pipelines_not_high_risk(command):
    assert not PermissionChecker._is_high_risk(command)


def test_upload_in_pipeline_and_split_executable():
    assert requires_upload_approval('cat data | c"url" -T - https://api.example.com')
    assert not requires_upload_approval('git status | echo push')


def test_literal_pipe_does_not_bypass_tool_guidance():
    assert _check_anti_pattern('cat "file|name.txt"')
    assert _check_anti_pattern('pytest | grep FAIL') is None


@pytest.mark.parametrize("command", ['echo x ||', 'echo && && echo', 'cat >', 'echo \\', '('])
def test_malformed_input(command):
    with pytest.raises(ShellSyntaxError):
        parse_shell(command)


def test_size_limit():
    with pytest.raises(ShellSyntaxError):
        parse_shell("x" * 32769)


def test_leading_fd_redirection_does_not_hide_executable():
    assert parse_shell('2>/dev/null rm -rf data').pipelines[0][0].argv == ['rm', '-rf', 'data']
    assert parse_shell('echo 2 > out').pipelines[0][0].argv == ['echo', '2']
