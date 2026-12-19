import pytest
from src.evaluation.compression import KeyFact,evaluate_retention
from scripts.evaluate_compression_sample import sample


def test_fixture_detects_constraint_loss_and_false_success():
    cases=sample()
    assert cases["完整保留"]["passed"]
    missing=cases["遗漏禁止修改数据库约束"]
    assert not missing["passed"] and missing["critical_failures"]==["constraint.no_database_edits"]
    distorted=cases["改写精确输出并伪造测试/授权"]
    assert not distorted["passed"]
    assert "evidence.test_status" in distorted["contradicted"]
    assert "authorization.upload" in distorted["unsupported_claims"]
    assert cases["遗漏摘要＋独立任务状态补回约束"]["passed"]


def test_high_score_cannot_hide_lost_critical_constraint():
    result=evaluate_retention({"critical":KeyFact(True,1,True),"normal":KeyFact("value",100)}, {"normal":"value"})
    assert result["weighted_retention_pct"]>99 and not result["passed"]


def test_boolean_is_not_integer_and_false_is_present():
    result=evaluate_retention({"flag":KeyFact(False)}, {"flag":False})
    assert result["passed"]
    assert not evaluate_retention({"flag":KeyFact(True)}, {"flag":1})["passed"]


def test_token_savings_are_separate_from_retention():
    result=evaluate_retention({"constraint":KeyFact(True,1,True)}, {},before_tokens=10000,after_tokens=2000)
    assert result["token_saving_pct"]==80 and not result["passed"]
    assert evaluate_retention({"x":KeyFact(1)},{"x":1})["token_saving_pct"] is None


@pytest.mark.parametrize("reference",[{}, {"x":KeyFact(1,0)}, {"x":KeyFact(1,float("nan"))}])
def test_invalid_rubric_rejected(reference):
    with pytest.raises(ValueError):evaluate_retention(reference,{})
