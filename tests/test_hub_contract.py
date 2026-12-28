"""
Hub 契约测试：运行真实的 Worker 源码，而不是手写的模拟 Hub。全部离线。

    python tests/test_hub_contract.py

需要 Node.js（内置 node:sqlite）；没有时明确报“跳过”。
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS_DIR))

import real_hub  # noqa: E402


def assert_eq(got, want, label: str) -> None:
    if got != want:
        raise AssertionError(f"[FAIL] {label}: got={got!r}, want={want!r}")
    print(f"  [PASS] {label}")


def entry_exports() -> None:
    """workerd 把入口模块的具名导出当作处理程序；导出字符串常量时 wrangler dev 起不来，这里的其他测试看不出来。"""
    code = "import(process.argv[1]).then((m) => console.log(Object.keys(m).join()))"
    entry = (real_hub.REPO_ROOT / "hub" / "src" / "index.js").as_uri()
    r = subprocess.run([shutil.which("node") or "node", "--no-warnings", "-e", code, entry], capture_output=True, text=True, timeout=30, check=False)
    assert_eq((r.returncode, r.stdout.strip()), (0, "default"), "Worker 入口只有默认导出")


def contract(source: Path | None = None, known_failing: str = "") -> None:
    args = [str(source)] if source else []
    if known_failing:
        args.append(f"--known-failing={known_failing}")
    r = subprocess.run(real_hub.node_cmd("contract.mjs", *args), capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    print(r.stdout, end="")
    if r.returncode:
        raise AssertionError(f"Hub 契约测试失败\n{r.stderr}")


def python_client(client_dir: Path, source: Path | None = None) -> None:
    """Python 客户端经 HTTP 走一遍主要接口。"""
    spec = importlib.util.spec_from_file_location("hub_api_under_test", client_dir / "hub_api.py")
    hub_api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hub_api)
    with real_hub.RealHub(source) as hub:
        a, b = (hub_api.HubClient({"hub_url": hub.url, "api_token": f"t{x}", "agent_id": x}) for x in "ab")
        try:
            tid = a.create_task("b", "标题", "说明", participants=["c"])["id"]
            m1 = a.post_message(tid, "一", waiting_on=["b"])
            assert_eq(b.watch_task(tid)["last_message_id"], m1["id"], "watch 看到最新消息")
            assert_eq([m["content"] for m in b.get_task(tid)["messages"]], ["一"], "读取消息")
            m2 = b.post_message(tid, "二", client_message_id="k", last_acked_message_id=m1["id"], work_state="working")
            assert_eq(b.post_message(tid, "二", client_message_id="k").get("deduplicated"), True, "幂等重发")
            res = a.post_message(tid, "三", expected_last_message_id=m1["id"])
            assert_eq((res["status_code"], [m["id"] for m in res["new_messages"]]), (409, [m2["id"]]), "过期游标返回新消息")
            me = b.watch_task(tid, include_members=True)["member_states"][0]
            assert_eq((me["last_acked_message_id"], me["work_state"]), (m1["id"], "working"), "成员状态")
            assert_eq(a.update_task(tid, cadence="fast", waiting_on=["b"])["coordination_rev"], 1, "改协作节奏")
            assert_eq(a.update_task(tid, remove_participants=["c"])["participants"], ["a", "b"], "移除成员")
        finally:
            a.close()
            b.close()


def main() -> int:
    print("=== Hub 契约测试（真实 Worker 源码）===")
    why = real_hub.unavailable()
    if why:
        print(f"  [跳过] {why}")
        print("SKIPPED: Hub 契约测试没有运行")
        return 0
    client = real_hub.REPO_ROOT / "client"
    entry_exports()
    contract()
    python_client(client)
    why = real_hub.baseline_unavailable()
    if why:
        print(f"  [跳过] 与 v2.11.1 的混用：{why}")
    else:
        with tempfile.TemporaryDirectory() as tmp:
            old = real_hub.extract_baseline(Path(tmp))
            old_hub = old / "hub" / "src" / "index.js"
            print("--- v2.11.1 客户端 + 新 Hub ---")
            python_client(old / "client")
            print("--- 新客户端 + v2.11.1 时的 Hub ---")
            python_client(client, old_hub)
            print("--- 对照：v2.11.1 时的 Hub 源码 ---")
            contract(old_hub, known_failing="all")
    print("ALL HUB CONTRACT TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
