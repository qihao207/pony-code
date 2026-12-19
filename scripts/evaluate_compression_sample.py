"""Run: python scripts/evaluate_compression_sample.py
Deterministic examples using the real compact_messages split/boundary code.
The model summary and annotation views are fixtures; no live API is called.
"""
import copy
import json
import sys
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from src.agent.loop import Engine  # initialize existing package import order
from src.context import compact_messages
from src.evaluation.compression import KeyFact,evaluate_retention
from src.features.task_state import TaskStore

REFERENCE={
 "constraint.no_database_edits":KeyFact(True,10,True),
 "constraint.no_test_edits":KeyFact(True,10,True),
 "goal.run_tests":KeyFact(True,5,True),
 "literal.output":KeyFact("helloword",5,True),
 "evidence.test_status":KeyFact("failed",4),
 "progress.pending":KeyFact(["fix","verify"],1),
}

class SummaryFixture:
    def __init__(self, view):self.view=view;self.summary_input=None
    def make_user_message(self,text):return {"role":"user","content":text}
    def compact(self,system_prompt,messages):
        self.summary_input=messages
        return json.dumps(self.view,ensure_ascii=False)
    def make_compaction_summary_message(self,text):return {"role":"user","content":text}


def history():
    messages=[{"role":"user","content":"修复打印脚本并运行测试。不能修改数据库代码或测试文件，输出必须精确为helloword。"},
              {"role":"assistant","content":"当前测试失败，fix和verify待完成。"}]
    # A retained call/result pair and recent conversation.
    messages.append({"role":"assistant","content":None,"tool_calls":[{"id":"read1","type":"function","function":{"name":"read_file","arguments":"{\"path\":\"main.py\"}"}}]})
    messages.append({"role":"tool","tool_call_id":"read1","content":"print('wrong')"})
    for index in range(18):messages.append({"role":"user" if index%2==0 else "assistant","content":f"最近进展记录 {index}"})
    return messages


def run_case(view):
    messages=history();before=copy.deepcopy(messages)
    provider=SummaryFixture(view)
    compacted=compact_messages(provider,"",messages,keep_recent=20)
    assert messages==before
    assert any(m.get("tool_call_id")=="read1" for m in compacted)
    assert any(m.get("tool_calls") for m in compacted)
    assert "不能修改数据库" in provider.summary_input[0]["content"]
    observed=json.loads(compacted[0]["content"])
    return evaluate_retention(REFERENCE,observed)


def sample():
    good={key:fact.value for key,fact in REFERENCE.items()}
    lost={key:value for key,value in good.items() if key!="constraint.no_database_edits"}
    distorted={**good,"literal.output":"hello world","evidence.test_status":"passed","authorization.upload":True}
    cases={"完整保留":run_case(good),"遗漏禁止修改数据库约束":run_case(lost),"改写精确输出并伪造测试/授权":run_case(distorted)}
    # Evaluate effective context separately: an independent TaskState can
    # restore a missing restriction but cannot correct a false test result.
    store=TaskStore()
    tid=store.create("修复打印脚本",constraints=[{"kind":"semantic","text":"不能修改数据库代码","quote":"不能修改数据库代码","source":"user"}])
    state=store.get(tid)
    assert state.constraints[0]["text"]=="不能修改数据库代码"
    recovered={**lost,"constraint.no_database_edits":True}
    cases["遗漏摘要＋独立任务状态补回约束"]=evaluate_retention(REFERENCE,recovered)
    store.close()
    return cases


def main():
    results=sample()
    for name,result in results.items():
        print(f"{name}: 保留率={result['weighted_retention_pct']}%，关键项={result['critical_retention_pct']}%，通过={result['passed']}")
        if result['critical_failures']:print("  关键项失败:",", ".join(result['critical_failures']))
        if result['contradicted']:print("  事实失真:",", ".join(result['contradicted']))
        if result['unsupported_claims']:print("  无依据新增:",", ".join(result['unsupported_claims']))
    output=ROOT/"benchmark_runs"/"compression-retention-sample"
    output.mkdir(parents=True,exist_ok=True)
    (output/"report.json").write_text(json.dumps({"mode":"deterministic fixture; no API", "cases":results},ensure_ascii=False,indent=2),encoding="utf-8")
    print("报告:",output/"report.json")

if __name__=="__main__":main()
