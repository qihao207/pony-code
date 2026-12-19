import copy
import pytest
from src.context import deduplicate_file_results
from test_fix_verify import CapturedSDK

@pytest.mark.parametrize("kind",["openai","anthropic"])
def test_duplicate_read_retains_ids_and_full_history(kind):
    provider=CapturedSDK(kind).provider()
    text="file evidence\n"*100
    messages=provider.make_tool_result_messages([("a","read_file",text),("b","read_file",text),("c","read_file",text+"changed")])
    before=copy.deepcopy(messages)
    compact=deduplicate_file_results(messages)
    assert messages==before
    raw=str(compact)
    contents = [m["content"] for m in compact] if kind == "openai" else [b["content"] for m in compact for b in m["content"]]
    assert contents[0] == text and contents[2] == text+"changed"
    assert "完全相同" in contents[1]
    assert "完全相同" in raw and "changed" in raw
    assert len(str(compact))<len(str(messages))

def test_errors_and_other_tools_are_not_deduplicated():
    messages=[{"role":"tool","_tool_name":"run_shell","tool_call_id":str(i),"content":"x"*1000} for i in range(2)]
    assert deduplicate_file_results(messages)==messages
