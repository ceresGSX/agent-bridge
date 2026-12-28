"""README 与代码保持一致：工具清单、提到的文件和命令。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def assert_eq(got, want, label: str) -> None:
    if got != want:
        raise AssertionError(f"[FAIL] {label}: got={got!r}, want={want!r}")
    print(f"  [PASS] {label}")


def main() -> int:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    table = text.split("## 4.")[1].split("## 5.")[0]
    listed = set(re.findall(r"`([a-z_]+)`", "\n".join(ln for ln in table.splitlines() if ln.startswith("|"))))
    shell = (ROOT / "client" / "mcp_shell.py").read_text(encoding="utf-8")
    assert_eq(listed, set(re.findall(r"@mcp\.tool\(\)\ndef (\w+)", shell)), "README 列出全部工具，不多不少")

    links = {m for m in re.findall(r"\]\(([^)]+\.md)\)", text)}
    scripts = set(re.findall(r"([a-z_]+\.py)\b", text))
    assert_eq([p for p in links if not (ROOT / p).is_file()], [], "链接的文档都存在")
    assert_eq([p for p in scripts if not any((ROOT / d / p).is_file() for d in ("client", "tests"))], [], "提到的脚本都存在")
    npm = json.loads((ROOT / "hub" / "package.json").read_text(encoding="utf-8"))["scripts"]
    assert_eq([s for s in re.findall(r"npm run ([\w:]+)", text) if s not in npm], [], "提到的 npm 命令都存在")

    out = subprocess.run([sys.executable, str(ROOT / "client" / "activate.py"), "--help"], capture_output=True, check=False).stdout.decode("utf-8", "replace")
    assert_eq([f for f in re.findall(r"activate\.py (--[a-z]+)", text) if f not in out], [], "activate.py 的参数都存在")

    hub = (ROOT / "hub" / "src" / "config.js").read_text(encoding="utf-8")
    ver = lambda s: tuple(map(int, s.split(".")))  # noqa: E731
    recommended = ver(re.search(r'RECOMMENDED_CLIENT_VERSION = "v([\d.]+)"', hub)[1])
    current = ver(re.search(r'CLIENT_VERSION = "v([\d.]+)"', (ROOT / "client" / "hub_api.py").read_text(encoding="utf-8"))[1])
    assert_eq((2, 11, 1) <= recommended <= current, True, "Hub 推荐的客户端版本不低于上次发布，也不超过当前代码")
    print("ALL DOC TESTS PASSED!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
