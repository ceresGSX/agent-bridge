"""
Unified Test Runner for Agent Bridge (Client + Dashboard + Hub)

用法：
    python tests/run_all.py < /dev/null
    python tests/run_all.py --fast < /dev/null   # 仅跑快速单元与轻回归
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"

SLOW_PY_TESTS = {
    "test_v28_hotreload.py",
    "test_v29_autoupgrade.py",
    "test_v210_frozen_shell.py",
    "test_compat.py",
    "test_v2111_pending_human.py",
}


def _discover_py_tests(fast_only: bool) -> list[str]:
    names = sorted(p.name for p in TESTS_DIR.glob("test_*.py"))
    if fast_only:
        return [n for n in names if n not in SLOW_PY_TESTS]
    fast = [n for n in names if n not in SLOW_PY_TESTS]
    slow = [n for n in names if n in SLOW_PY_TESTS]
    return fast + slow


def _run(label: str, cmd: list[str], cwd: Path) -> bool:
    t0 = time.perf_counter()
    print(f"\n>>> Running {label} ...", flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL)
    elapsed = time.perf_counter() - t0
    if proc.returncode == 0:
        print(f"<<< PASS {label} ({elapsed:.1f}s)", flush=True)
        return True
    print(f"<<< FAIL {label} (exit {proc.returncode}, {elapsed:.1f}s)", flush=True)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Run all Agent Bridge tests")
    parser.add_argument("--fast", action="store_true", help="Run fast unit/regression tests only")
    args = parser.parse_args()

    results: list[tuple[str, bool]] = []
    for name in _discover_py_tests(args.fast):
        ok = _run(f"tests/{name}", [sys.executable, str(TESTS_DIR / name)], REPO_ROOT)
        results.append((f"tests/{name}", ok))

    node = shutil.which("node")
    contract = TESTS_DIR / "hub" / "contract.mjs"
    if node and contract.is_file():
        ok = _run("tests/hub/contract.mjs", [node, "--test", str(contract)], REPO_ROOT)
        results.append(("tests/hub/contract.mjs", ok))

    passed = sum(1 for _, ok in results if ok)
    total = len(results)
    print(f"\n=== Summary: {passed}/{total} suites passed ===")
    for label, ok in results:
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
