"""
Agent Bridge Entry Check (v2.10.0) —— 只读检查：下次启动时实际会运行哪个入口

    python client/entry_check.py                        # 检查本文件所在的 client/
    python client/entry_check.py --client-dir <目录>    # 检查另一处正在使用的安装

回答“旧进程或 launchd 会不会一直把旧入口拉起来”。只列出和本 client/ 目录有关的条目，
只输出脚本名和结论，不输出完整命令（其中可能有任务 ID 或密钥路径）。不启停任何进程，也不改任何配置。
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parent
STABLE = ("mcp_server.py", "watch_launcher.py", "codex_watch_runner.py")
INNER = ("watch_task.py", "mcp_shell.py", "codex_watch_runner.py")  # 由固定入口从 versions/ 里拉起
IGNORED = ("activate.py", "auto_updater.py", "release.py", "entry_check.py")
_SHELL = re.compile(r"[\"']?(?:\S*[\\/])?-?(?:zsh|bash|sh|dash|fish|cmd|powershell|pwsh)(?:\.exe)?[\"']?(?:\s|$)", re.I)
_ELAPSED = re.compile(r"(?:(?:(\d+)-)?(\d+):)?(\d+):(\d+)")


def script_of(command: str, client_dir: Path) -> str:
    """命令里位于本目录下的第一个 .py（相对路径，正斜杠）；与本目录无关则返回空。"""
    root = str(client_dir).replace("\\", "/")
    text = command.replace("\\", "/")
    if os.name == "nt":
        root, text = root.lower(), text.lower()
    # 解释器通常也在本目录的 .venv 里，要跳过它，找真正的脚本参数
    for part in text.split(root + "/")[1:]:
        m = re.match(r"([^\"']*?\.py)(?=[\"'\s]|$)", part)
        if m and not re.search(r"(?:^|/)(?:bin|scripts)/python", m.group(1), re.I):
            return m.group(1)
    return ""


def classify(rel: str, client_dir: Path, started: float | None) -> tuple[str, str]:
    name = rel.rsplit("/", 1)[-1]
    if rel.startswith("versions/") and name in INNER:
        return "ok", "快照内的程序，自动换新"
    if rel in STABLE:
        path = client_dir / rel
        if started is not None and path.is_file() and started < path.stat().st_mtime:
            return "old_process", "入口正确，但进程早于当前文件；下次启动时自然换新"
        return "ok", "固定入口"
    return "legacy_entry", "不是固定入口，不会自动升级；需机主同意后改用 get_watch_plan 给出的命令"


def _processes() -> list[tuple[float, str]]:
    now = datetime.datetime.now().timestamp()
    if os.name == "nt":
        ps = (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | ForEach-Object { "
            "[string][int]((Get-Date) - $_.CreationDate).TotalSeconds + ' ' + ($_.CommandLine -replace '[\\r\\n]',' ') }"
        )
        raw = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=60, check=True).stdout
        rows = [ln.split(" ", 1) for ln in raw.decode("utf-8-sig", "replace").splitlines() if " " in ln]
        return [(now - int(age), cmd) for age, cmd in rows if age.isdigit()]
    raw = subprocess.run(["ps", "-axww", "-o", "etime=,command="], capture_output=True, timeout=30, check=True).stdout
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        age, _, cmd = line.strip().partition(" ")
        m = _ELAPSED.fullmatch(age)
        if m:
            d, h, mi, s = (int(x or 0) for x in m.groups())
            out.append((now - (((d * 24 + h) * 60 + mi) * 60 + s), cmd))
    return out


def _launch_agents(folder: Path) -> tuple[list[tuple[str, str]], int]:
    """返回（条目，读不了的配置数）。"""
    out: list[tuple[str, str]] = []
    unreadable = 0
    for p in sorted(folder.glob("*.plist")) if folder.is_dir() else ():
        try:
            data = plistlib.loads(p.read_bytes())
            argv = data.get("ProgramArguments") or [data.get("Program") or ""]
            out.append((p.name, " ".join(map(str, argv))))
        except (OSError, ValueError, AttributeError, plistlib.InvalidFileException):
            unreadable += 1
    return out, unreadable


def check(client_dir: Path, processes: list[tuple[float, str]], agents: list[tuple[str, str]], unreadable: int = 0) -> dict:
    entries: dict[tuple[str, str, str], dict] = {}
    others = 0
    # shell 的命令文本里可能只是提到了脚本名；真正运行的 python 进程会单独列出
    processes = [(started, cmd) for started, cmd in processes if not _SHELL.match(cmd)]
    rows = [("process", "", started, cmd) for started, cmd in processes] + [("launchd", n, None, cmd) for n, cmd in agents]
    for kind, label, started, cmd in rows:
        rel = script_of(cmd, client_dir)
        if not rel:
            others += any(re.search(rf"[\\/]{re.escape(n)}(?=[\"'\s]|$)", cmd) for n in (*STABLE, *INNER))
            continue
        if rel in IGNORED:
            continue
        verdict, detail = classify(rel, client_dir, started)
        e = entries.setdefault((kind, label, rel + verdict), {
            "kind": kind, **({"label": label} if label else {}), "script": rel, "verdict": verdict, "detail": detail, "count": 0})
        e["count"] += 1
    items = list(entries.values())
    out = {
        "client_dir": str(client_dir), "scanned_processes": len(processes),
        "needs_owner": any(e["verdict"] == "legacy_entry" for e in items), "entries": items,
    }
    if unreadable:
        out["incomplete"] = f"有 {unreadable} 个 launchd 配置读不了，没有检查"
    if others:  # 空列表不等于没问题：很可能查错了目录
        out["warning"] = f"另有 {others} 个 agent-bridge 进程不在这个目录下运行；请用 --client-dir 指定实际使用的目录"
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Agent Bridge Entry Check（只读）")
    parser.add_argument("--client-dir", default=str(CLIENT_DIR), help="要检查的 client/ 目录，默认为本文件所在目录")
    client_dir = Path(parser.parse_args().client_dir).resolve()
    if not (client_dir / "watch_launcher.py").is_file():
        parser.error(f"{client_dir} 里没有 watch_launcher.py，不是 client/ 目录")
    try:
        processes = _processes()
    except (OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": f"无法读取进程列表: {type(exc).__name__}"}, ensure_ascii=False))
        return 1
    if not processes:
        print(json.dumps({"error": "进程列表为空，无法判断"}, ensure_ascii=False))
        return 1
    folder = Path.home() / "Library" / "LaunchAgents"
    agents, unreadable = _launch_agents(folder) if sys.platform == "darwin" else ([], 0)
    print(json.dumps(check(client_dir, processes, agents, unreadable), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
