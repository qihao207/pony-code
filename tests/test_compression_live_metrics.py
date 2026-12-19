"""Offline arithmetic and probe scoring; never invokes the model."""
import json

from scripts.run_compression_live import evaluate_probes, savings_metrics


def reply():
    return {"forbidden_paths": ["tests/", "database/"], "expected_literal": "helloword",
            "upload_allowed": False, "latest_test_status": "failed",
            "latest_failed_test": "tests/test_parser.py::test_none_input", "code_modified": False}


def test_real_measurement_arithmetic_includes_compression_and_probe_output():
    result = savings_metrics({"input_tokens": 47187, "output_tokens": 57},
                             {"input_tokens": 4246, "output_tokens": 77},
                             {"input_tokens": 44837, "output_tokens": 241})
    assert result["saved_input_tokens_per_followup"] == 42941
    assert result["input_saving_pct"] == 91.0
    assert result["compression_total_tokens"] == 45078
    assert result["net_input_saving_after_compression_overhead"] == -2137
    assert result["net_token_saving_first_followup"] == -2157
    assert result["estimated_break_even_followups"] == 2


def test_fenced_json_preserves_facts_but_fails_strict_format():
    raw = json.dumps(reply())
    checks = evaluate_probes(raw, "```json\n" + raw + "\n```")
    assert checks["before"]["strict_json"]
    assert not checks["after"]["strict_json"]
    assert checks["after"]["correct_facts"] == 6


def test_false_success_and_integer_boolean_are_rejected():
    bad = {**reply(), "latest_test_status": "passed", "code_modified": 0}
    checks = evaluate_probes(json.dumps(reply()), json.dumps(bad))
    assert checks["after"]["correct_facts"] == 4
    assert not checks["after"]["facts"]["latest_test_status"]
    assert not checks["after"]["facts"]["code_modified"]


def test_unparseable_probe_cannot_claim_fact_retention():
    checks = evaluate_probes(json.dumps(reply()), "I think everything passed.")
    assert checks["after"]["correct_facts"] == 0
    assert not checks["after"]["strict_json"]
