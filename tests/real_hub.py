"""在本机用 Node 运行真实的 Hub 源码（见 tests/hub/harness.mjs），供 Python 客户端测试使用。不联网。"""

from __future__ import annotations

import functools
import io
import json
import shutil
import subprocess
import tarfile
import urllib.request
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
BASELINE_TREE = "8939e66586babef5a1d19ce2a3ab347186815778"  # v2.11.1 r3：兼容测试里的“旧版”。用树哈希，各机器 git am 后都找得到


@functools.lru_cache(maxsize=None)
def unavailable() -> str:
    """不能运行真实 Hub 时返回原因。调用方必须把它作为“跳过”打印出来，不能当作通过。"""
    node = shutil.which("node")
    if not node:
        return "没有安装 Node.js"
    r = subprocess.run([node, "--no-warnings", "-e", "import('node:sqlite').catch(() => process.exit(1))"], capture_output=True, check=False)
    return "" if r.returncode == 0 else "Node.js 版本太旧，没有内置 node:sqlite（需要 22.13 或更新）"


def node_cmd(script: str, *args: str) -> list[str]:
    return [shutil.which("node") or "node", "--no-warnings", str(TESTS_DIR / "hub" / script), *args]


@functools.lru_cache(maxsize=None)
def _baseline_tar() -> bytes:
    r = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", BASELINE_TREE, "client", "hub"], capture_output=True, check=False)
    return r.stdout if r.returncode == 0 else b""


def baseline_unavailable() -> str:
    return "" if _baseline_tar() else "拿不到 v2.11.1 的代码（Git 历史里没有它的树）"


def extract_baseline(dest: Path) -> Path:
    """把 v2.11.1 的 client/ 和 hub/ 解到 dest，返回 dest。"""
    with tarfile.open(fileobj=io.BytesIO(_baseline_tar())) as tar:
        tar.extractall(dest, filter="data")
    return dest


class RealHub:
    """with RealHub() as hub: hub.url；令牌 ta/tb/tc 分别是节点 a/b/c。"""

    def __init__(self, source: Path | None = None, tokens: dict[str, str] | None = None) -> None:
        args = [str(source or REPO_ROOT / "hub" / "src" / "index.js")]
        if tokens:
            args.append(json.dumps(tokens))
        self.proc = subprocess.Popen(node_cmd("serve.mjs", *args), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        line = self.proc.stdout.readline().strip()
        if not line:
            raise RuntimeError("Hub 没有启动")
        self.url = f"http://127.0.0.1:{int(line)}"

    def control(self, **cmd) -> None:
        req = urllib.request.Request(self.url + "/__test", data=json.dumps(cmd).encode("utf-8"), method="POST")
        urllib.request.urlopen(req, timeout=10).read()

    def close(self) -> None:
        self.proc.stdin.close()  # Hub 进程随标准输入关闭退出；测试进程崩溃时同样不会残留
        self.proc.wait(timeout=10)
        self.proc.stdout.close()

    def __enter__(self) -> "RealHub":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
