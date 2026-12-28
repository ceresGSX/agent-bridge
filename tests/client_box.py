"""一台“从机”：临时 client/ 目录 + 真实 Hub。命令都在子进程里跑，所以也能装 v2.11.1 的客户端。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import real_hub

CLIENT_DIR = real_hub.REPO_ROOT / "client"
sys.path.insert(0, str(CLIENT_DIR))

import hub_api  # noqa: E402

ME = "b"

TOOL_CODE = """
import json, sys
from pathlib import Path
client, cfg, name, kw = Path(sys.argv[1]), sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
sys.path.insert(0, str(client))
import runtime_versions
sys.path.insert(0, str(runtime_versions.resolve_code_dir(client)[1]))  # 与 mcp_server 一样，用当前激活的版本
import hub_api, mcp_core, watch_task
hub = hub_api.HubClient(hub_api.load_config(cfg), client_dir=client)
print(json.dumps(mcp_core.dispatch_tool(name, hub, client, cfg, hub_api, watch_task, **kw)))
"""


def assert_eq(got, want, label: str) -> None:
    if got != want:
        raise AssertionError(f"[FAIL] {label}: got={got!r}, want={want!r}")
    print(f"  [PASS] {label}")


def assert_true(cond, label: str) -> None:
    if not cond:
        raise AssertionError(f"[FAIL] {label}")
    print(f"  [PASS] {label}")


def answer(ack: str, reply: str = "", **over) -> dict:
    """模型的输出。"""
    return {"should_reply": bool(reply), "reply": reply, "waiting_on": [], "ack_up_to": ack, "needs_human": False, "blocked_reason": "", **over}


def install(client: Path, src: Path) -> None:
    """用 src 里的代码覆盖 client/，保留本机状态：等同于换版。"""
    client.mkdir(parents=True, exist_ok=True)
    for old in client.glob("*.py"):
        old.unlink()
    for f in [*src.glob("*.py"), src / "codex_watch_schema.json"]:
        shutil.copy2(f, client / f.name)


class Box:
    def __init__(self, root: Path, name: str, hub: real_hub.RealHub, src: Path = CLIENT_DIR, unattended: bool = True, empty: bool = False) -> None:
        self.dir = root / name
        self.client = self.dir / "client"
        install(self.client, src)
        self.peer = hub_api.HubClient({"hub_url": hub.url, "api_token": "ta", "agent_id": "a"})
        self.task = self.peer.create_task(ME, name, "说明")["id"]
        self.seed = "" if empty else self.say("seed", waiting_on=[])
        self.cfg = self.client / "config.json"
        self.cfg.write_text(json.dumps({"hub_url": hub.url, "api_token": "tb", "agent_id": ME,
                                        "auth": {"tasks": {self.task: {"direct_reply": unattended}}}}), encoding="utf-8")
        self.state_dir = self.client / ".watch_state" / ME
        self.calls = self.dir / "calls.txt"
        self.prompt = self.dir / "prompt.txt"

    def close(self) -> None:
        self.peer.close()

    # --- Hub 一侧
    def say(self, content: str, **kw) -> str:
        kw.setdefault("waiting_on", [ME])
        return self.peer.post_message(self.task, content, **kw)["id"]

    def posts(self) -> list[str]:
        """本节点发到 Hub 的全部正文。"""
        return [m["content"] for m in self.peer.get_task(self.task, limit=100)["messages"] if m["sender"] == ME]

    def member(self) -> dict:
        states = self.peer.watch_task(self.task, include_members=True)["member_states"]
        return next((m for m in states if m["agent_id"] == ME), {})

    # --- 本机一侧
    def file(self, suffix: str) -> Path:
        return self.state_dir / f"{self.task}.{suffix}"

    def read(self, suffix: str):
        p = self.file(suffix)
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None

    def cursor(self) -> str:
        return (self.read("default.json") or {}).get("acked_after_id", "")

    def pending(self) -> list[tuple[str, str]]:
        return [(i["message_id"], i["reason"]) for i in (self.read("pending_human.json") or {}).get("items", [])]

    def model_calls(self) -> int:
        return len(self.calls.read_text()) if self.calls.exists() else 0

    def python(self, *args: str, rc: int | None = 0, timeout: float = 40) -> str:
        r = subprocess.run([sys.executable, *args], capture_output=True, timeout=timeout, check=False,
                           env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"})
        out, err = r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")
        if rc is not None and r.returncode != rc:
            raise AssertionError(f"退出码 {r.returncode}，应为 {rc}\n{out[-1500:]}\n{err[-2500:]}")
        return out

    def watch(self, *more: str, rc: int = 0) -> dict:
        """经 watch_launcher.py 运行当前激活版本的 watch_task.py：默认只轮询一次。"""
        return json.loads(self.python(str(self.client / "watch_launcher.py"), "--config", str(self.cfg), "--task-id", self.task,
                                      "--wake-all", *(more or ("--once",)), rc=rc))

    def tool_args(self, name: str, **kw) -> list[str]:
        return ["-c", TOOL_CODE, str(self.client), str(self.cfg), name, json.dumps({"task_id": self.task, **kw})]

    def tool(self, name: str, *, rc: int | None = 0, **kw):
        """调用一个 MCP 工具。"""
        out = self.python(*self.tool_args(name, **kw), rc=rc)
        return json.loads(out) if out.strip() else None

    def runner_cmd(self, out: dict | None, *more: str, meanwhile: list[str] | None = None) -> list[str]:
        """codex_watch_runner.py；out 是假模型的输出，None 表示模型报错；meanwhile 是模型生成期间发生的另一条 Python 命令。"""
        stub = (
            (f"import subprocess, sys; subprocess.run([sys.executable, *{meanwhile!r}], check=True, stdout=subprocess.DEVNULL); " if meanwhile else "")
            + f"import sys; open({str(self.calls)!r}, 'a').write('x'); "
            f"open({str(self.prompt)!r}, 'w', encoding='utf-8').write(sys.stdin.buffer.read().decode('utf-8')); "
            + (f"open(sys.argv[1], 'w', encoding='utf-8').write({json.dumps(out)!r})" if out is not None else "sys.exit(5)")
        )
        return [str(self.client / "codex_watch_runner.py"), "--config", str(self.cfg), "--task-id", self.task, "--min-poll", "5",
                "--wake-all", "--codex-cmd-json", json.dumps([sys.executable, "-c", stub, "{output_file}"]), *more]

    def runner(self, out: dict | None, *more: str, rc: int | None = 0, meanwhile: list[str] | None = None) -> dict:
        text = self.python(*self.runner_cmd(out, *(more or ("--once",)), meanwhile=meanwhile), rc=rc)
        return json.loads(text.strip().splitlines()[-1]) if text.strip() else {}

    def activate(self, src: Path) -> None:
        """照机主的做法换版：替换 client/ 里的代码，再运行 activate.py。"""
        install(self.client, src)
        self.python(str(self.client / "activate.py"), "--force")

    def rollback(self) -> None:
        self.python(str(self.client / "activate.py"), "--rollback")

    def patch(self, name: str, old: str, new: str) -> None:
        """改这台从机上的源码，用来注入崩溃或缩短等待。old 必须恰好出现一次。"""
        p = self.client / name
        text = p.read_text(encoding="utf-8")
        assert text.count(old) == 1, (name, text.count(old), old)
        p.write_text(text.replace(old, new), encoding="utf-8")
