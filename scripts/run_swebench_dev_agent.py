"""Run pony-code on the SWE-bench Lite development split.

Requires benchmark_runs/swebench_lite_dev.parquet and duckdb. Each issue uses
its own repository checkout. The output is official-harness JSONL format.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import duckdb


PROJECT = Path(__file__).resolve().parents[1]
DATASET = PROJECT / "benchmark_runs/swebench_lite_dev.parquet"
OUTPUT = PROJECT / "benchmark_runs/swebench-lite-dev-agent"


def command(argv, timeout):
    return subprocess.run(argv, cwd=PROJECT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    cursor = duckdb.connect().execute(
        "SELECT instance_id, repo, base_commit, problem_statement "
        "FROM read_parquet(?) ORDER BY instance_id", [str(DATASET)])
    tasks = [dict(zip([column[0] for column in cursor.description], row))
             for row in cursor.fetchall()]
    predictions, results = [], []
    for index, task in enumerate(tasks, 1):
        name = task["instance_id"]
        case = OUTPUT / name
        case.mkdir(exist_ok=True)
        workspace = case / "source"
        record = {"instance_id": name, "repo": task["repo"], "base_commit": task["base_commit"]}
        print(f"CASE {index}/{len(tasks)} {name}", flush=True)
        started = time.monotonic()
        try:
            if not workspace.exists():
                clone = command(["git", "clone", "--quiet", "--filter=blob:none",
                                 f"https://github.com/{task['repo']}.git", str(workspace)], 180)
                if clone.returncode:
                    raise RuntimeError(f"clone failed: {clone.stderr[-500:]}")
            checkout = command(["git", "-C", str(workspace), "checkout", "--detach", "--force",
                                task["base_commit"]], 120)
            if checkout.returncode:
                raise RuntimeError(f"checkout failed: {checkout.stderr[-500:]}")
            prompt = task["problem_statement"] + (
                "\n\n请修复这个问题，修改当前工作目录中的代码。完成后说明修改与验证情况。")
            (case / "issue.txt").write_text(prompt, encoding="utf-8")
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            argv = [sys.executable, str(PROJECT / "main.py"), "--workspace", str(workspace),
                    "--log-dir", str(case / "logs"), "--memory-dir", str(case / "memory"),
                    "--mode", "auto", "--no-color", "--max-rounds", "15", prompt]
            agent = subprocess.run(argv, cwd=PROJECT, env=env, capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", timeout=360)
            (case / "stdout.txt").write_text(agent.stdout, encoding="utf-8")
            (case / "stderr.txt").write_text(agent.stderr, encoding="utf-8")
            record["agent_returncode"] = agent.returncode
            diff = command(["git", "-C", str(workspace), "diff", "--", "."], 30)
            if diff.returncode:
                raise RuntimeError(f"git diff failed: {diff.stderr[-500:]}")
            patch = diff.stdout
            record["patch_bytes"] = len(patch.encode("utf-8"))
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            patch = ""
        record["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (case / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        results.append(record)
        predictions.append({"instance_id": name, "model_name_or_path": "pony-code-DeepSeek-V4-Pro",
                            "model_patch": patch})
        (OUTPUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        (OUTPUT / "predictions.jsonl").write_text(
            "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in predictions), encoding="utf-8")
        print(f"RESULT {name} patch_bytes={record.get('patch_bytes', 0)} "
              f"error={record.get('error', '')[:100]}", flush=True)


if __name__ == "__main__":
    main()
