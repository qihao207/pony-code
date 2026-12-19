"""Run all SWE-bench Lite dev issues in WSL and write official predictions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "benchmark_runs/swebench-linux-dev-v2"
TASKS = ROOT / "benchmark_runs/swebench_lite_dev.json"
WSL_ROOT = "/mnt/d/infra/dc/pony-code"


def run(argv, timeout):
    return subprocess.run(argv, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def save(results, predictions):
    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT / "predictions.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in predictions), encoding="utf-8")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    tasks = json.loads(TASKS.read_text(encoding="utf-8"))
    results = []
    predictions = []
    for index, task in enumerate(tasks, 1):
        name = task["instance_id"]
        case = OUT / name
        case.mkdir(exist_ok=True)
        source = case / "source"
        record = {"instance_id": name, "repo": task["repo"], "base_commit": task["base_commit"]}
        print(f"CASE {index}/{len(tasks)} {name}", flush=True)
        started = time.monotonic()
        patch = ""
        try:
            if not source.exists():
                clone = run(["git", "clone", "--quiet", "--filter=blob:none",
                             f"https://github.com/{task['repo']}.git", str(source)], 180)
                if clone.returncode:
                    raise RuntimeError(f"clone: {clone.stderr[-500:]}")
            checkout = run(["git", "-C", str(source), "checkout", "--detach", "--force",
                            task["base_commit"]], 120)
            if checkout.returncode:
                raise RuntimeError(f"checkout: {checkout.stderr[-500:]}")
            prompt = task["problem_statement"] + (
                "\n\n请修复这个问题，修改当前工作目录中的代码。完成后说明修改与验证情况。")
            (case / "issue.txt").write_text(prompt, encoding="utf-8")
            wsl_case = f"{WSL_ROOT}/benchmark_runs/swebench-linux-dev-v2/{name}"
            agent = run(["wsl", "-d", "Ubuntu-D", "-u", "hq", "--",
                         "/home/qwen/pony-venv/bin/python",
                         f"{WSL_ROOT}/scripts/swebench_linux_launch.py", wsl_case], 360)
            (case / "stdout.txt").write_text(agent.stdout, encoding="utf-8")
            (case / "stderr.txt").write_text(agent.stderr, encoding="utf-8")
            record["agent_returncode"] = agent.returncode
            diff = run(["git", "-C", str(source), "diff", "--", "."], 30)
            if diff.returncode:
                raise RuntimeError(f"diff: {diff.stderr[-500:]}")
            patch = diff.stdout
            record["patch_bytes"] = len(patch.encode("utf-8"))
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            record["error"] = f"{type(exc).__name__}: {str(exc)[:500]}"
        record["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (case / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        results.append(record)
        predictions.append({"instance_id": name, "model_name_or_path": "pony-code-DeepSeek-V4-Pro-Linux",
                            "model_patch": patch})
        save(results, predictions)
        print(f"RESULT {name} patch_bytes={record.get('patch_bytes', 0)} "
              f"error={record.get('error', '')[:80]}", flush=True)


if __name__ == "__main__":
    main()
