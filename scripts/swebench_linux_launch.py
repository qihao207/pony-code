"""Invoke pony-code for one SWE-bench case inside WSL."""
from pathlib import Path
import sys

case = Path(sys.argv[1]).resolve()
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
sys.argv = [str(root / "main.py"), "--workspace", str(case / "source"),
            "--log-dir", str(case / "logs"), "--memory-dir", str(case / "memory"),
            "--mode", "auto", "--no-color", "--max-rounds", "15",
            (case / "issue.txt").read_text(encoding="utf-8")]
from main import main

main()
