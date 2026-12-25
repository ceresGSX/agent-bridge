"""
Agent Bridge Thin Watch Launcher —— 固定外壳

【本文件不随版本更新】新功能写进快照里的 watch_task.py；验签、健康检查和回滚写在 auto_updater.py。
改动本文件意味着所有机主都要手动升级一次，发布工具会要求显式确认。

职责：
1. 作为 AGY / CC 后台任务长期稳定的外层入口：窗口永远只跑固定命令，无需因监督策略更新而手动重改各任务窗口；
2. 每次从 client/ACTIVE 原子快照拉起对应版本的 watch_task.py，并在其以退出码 75（RELOAD）退出时原地无缝切换新版；
3. 严格防孤儿进程：
   - POSIX/Windows 透传 SIGTERM/SIGINT 并等待子进程释放 .lock；
   - Windows 使用 Job Object (JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)，即使被强制 TerminateProcess 也能联动销毁子进程；
   - 向子进程传入 --parent-pid，子进程每轮自检父进程存活，防 SIGKILL 留孤儿；
4. 继承剩余 max_runtime 时长 + 10 秒内连续 3 次快速失败熔断（防死循环）；
5. v2.9.0：定期在独立子进程里检查签名升级；对自动升级的新版做健康检查，失败时单向回滚并恢复游标。
   升级相关的任何异常都不影响监督本身；提示一律写 stderr，stdout 只留给唤醒 JSON。
"""

from __future__ import annotations

import ctypes
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

CLIENT_DIR = Path(__file__).resolve().parent
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

import runtime_versions  # noqa: E402

try:
    import auto_updater  # noqa: E402
except ImportError:  # 旧安装只复制了部分文件：照常监督，不启用自动升级
    auto_updater = None  # type: ignore[assignment]

RELOAD_EXIT_CODE = 75
CIRCUIT_WINDOW_SEC = 10.0
CIRCUIT_MAX_RELOADS = 3


class _WindowsJobGuard:
    """Windows Job Object (KILL_ON_JOB_CLOSE)：外层 launcher 被强杀时操作系统自动终止子进程树。"""

    def __init__(self) -> None:
        self._handle = None
        if os.name != "nt":
            return
        try:
            kernel32 = ctypes.windll.kernel32
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
            JobObjectExtendedLimitInformation = 9
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if ok:
                self._handle = job
            else:
                kernel32.CloseHandle(job)
        except Exception:
            self._handle = None

    def assign(self, proc: subprocess.Popen) -> None:
        if not self._handle or os.name != "nt":
            return
        try:
            ctypes.windll.kernel32.AssignProcessToJobObject(self._handle, int(proc._handle))
        except Exception:
            pass

    def close(self) -> None:
        if self._handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


def _extract_opt_value(argv: list[str], opt: str) -> str | None:
    for i, a in enumerate(argv):
        if a == opt and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(opt + "="):
            return a.split("=", 1)[1]
    return None


def _strip_opts(argv: list[str], opts_with_val: set[str], opts_optional_val: set[str] | None = None) -> list[str]:
    out: list[str] = []
    opt_val = opts_optional_val or set()
    i = 0
    while i < len(argv):
        a = argv[i]
        matched = False
        for o in opts_with_val:
            if a == o:
                i += 2
                matched = True
                break
            if a.startswith(o + "="):
                i += 1
                matched = True
                break
        if matched:
            continue
        for o in opt_val:
            if a == o:
                i += 1
                if i < len(argv) and not argv[i].startswith("-"):
                    i += 1
                matched = True
                break
            if a.startswith(o + "="):
                i += 1
                matched = True
                break
        if matched:
            continue
        out.append(a)
        i += 1
    return out


def _is_parent_alive(parent_pid: int) -> bool:
    if parent_pid <= 0:
        return True
    if os.name != "nt":
        return os.getppid() == parent_pid
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(parent_pid))
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok and exit_code.value == 259)
    except Exception:
        return False


def _log(msg: str) -> None:
    print(f"[watch_launcher] {msg}", file=sys.stderr, flush=True)


class _NoGuard:
    """缺少 auto_updater.py 的旧安装：照常监督，不做升级检查。"""

    monitor = None

    def child_env(self) -> None:
        return None

    def before_start(self, version_id: str, first: bool) -> None:
        return None

    def tick(self) -> str:
        return ""

    def after_exit(self, rc: int, timed_out: bool) -> str:
        return ""

    def close(self) -> None:
        return None


def run_snapshot_script(client_dir: Path, name: str, argv: list[str], parent_env: str) -> int:
    """
    运行当前快照里的常驻脚本；它以 75 退出时换成新快照重新启动。
    子进程可用环境变量 parent_env 里的 PID 判断外层是否还在。
    """
    job = _WindowsJobGuard()
    proc: subprocess.Popen | None = None
    stop_code = 0

    def on_stop(signum: int, _frame) -> None:
        nonlocal stop_code
        stop_code = 130 if signum == signal.SIGINT else 143
        if proc is not None and proc.poll() is None:
            proc.terminate()

    signal.signal(signal.SIGTERM, on_stop)
    signal.signal(signal.SIGINT, on_stop)
    reloads: list[float] = []
    try:
        while not stop_code:
            _, code_dir = runtime_versions.resolve_code_dir(client_dir)
            script = code_dir / name
            if not script.is_file():
                script = client_dir / name
            proc = subprocess.Popen(
                [sys.executable, str(script), *argv], env={**os.environ, parent_env: str(os.getpid())}
            )
            job.assign(proc)
            if stop_code:  # 信号恰好在启动期间到达
                proc.terminate()
            rc = proc.wait()
            if stop_code or rc != RELOAD_EXIT_CODE:
                return stop_code or rc
            now = time.monotonic()
            reloads = [t for t in reloads if now - t <= CIRCUIT_WINDOW_SEC] + [now]
            if len(reloads) >= CIRCUIT_MAX_RELOADS:
                _log(f"{name} 连续换版 {len(reloads)} 次，已停止")
                return 3
        return stop_code
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        job.close()


def main() -> int:
    raw_args = sys.argv[1:]
    custom_client_dir = _extract_opt_value(raw_args, "--client-dir")
    client_dir = Path(custom_client_dir).resolve() if custom_client_dir else CLIENT_DIR
    custom_state_dir = _extract_opt_value(raw_args, "--state-dir")
    effective_state_dir = str(Path(custom_state_dir).resolve()) if custom_state_dir else str(client_dir / ".watch_state")
    raw_parent = _extract_opt_value(raw_args, "--parent-pid")
    outer_parent_pid = int(raw_parent) if raw_parent and raw_parent.isdigit() else 0

    raw_max_rt = _extract_opt_value(raw_args, "--max-runtime")
    try:
        total_runtime = max(10, int(raw_max_rt)) if raw_max_rt else 3600
    except ValueError:
        total_runtime = 3600

    deadline_wall = time.time() + total_runtime
    deadline_mono = time.monotonic() + total_runtime

    job_guard = _WindowsJobGuard()
    current_proc: subprocess.Popen | None = None
    stopping = False
    stop_exit_code = 143

    def _handle_stop(signum: int, _frame) -> None:
        nonlocal stopping, stop_exit_code
        stopping = True
        stop_exit_code = 130 if signum == signal.SIGINT else 143
        proc = current_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    reload_timestamps: list[float] = []
    iteration = 0
    guard = auto_updater.UpgradeGuard(client_dir, Path(effective_state_dir), raw_args, _log) if auto_updater else _NoGuard()

    try:
        while True:
            remaining = int(min(deadline_wall - time.time(), deadline_mono - time.monotonic()))
            if remaining <= 0:
                print(
                    json.dumps(
                        {
                            "event": "timeout",
                            "launcher": True,
                            "max_runtime_sec": total_runtime,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 2

            ver_id, code_dir = runtime_versions.resolve_code_dir(client_dir)
            watcher_script = code_dir / "watch_task.py"
            if not watcher_script.is_file():
                watcher_script = client_dir / "watch_task.py"
                ver_id = "source"

            # 首次启动保留用户传入的所有参数（含 --ack-and-watch / --ack-up-to），
            # 热切换重启时剥离一次性 ack 参数并传入剩余 max_runtime，避免重复 ack 或重置超时
            if iteration == 0:
                pass_args = _strip_opts(
                    raw_args, {"--max-runtime", "--client-dir", "--state-dir", "--parent-pid", "--active-version"}
                )
            else:
                pass_args = _strip_opts(
                    raw_args,
                    {"--max-runtime", "--client-dir", "--state-dir", "--parent-pid", "--active-version", "--ack-up-to"},
                    opts_optional_val={"--ack-and-watch"},
                )

            cmd = [
                sys.executable,
                str(watcher_script),
                *pass_args,
                "--client-dir",
                str(client_dir),
                "--state-dir",
                effective_state_dir,
                "--parent-pid",
                str(os.getpid()),
                "--active-version",
                ver_id,
                "--max-runtime",
                str(max(10, remaining)),
            ]

            first_run = iteration == 0
            guard.before_start(ver_id, first_run)
            if stopping:
                return stop_exit_code
            iteration += 1
            current_proc = subprocess.Popen(cmd, env=guard.child_env())
            job_guard.assign(current_proc)
            fault = ""

            while True:
                rc = current_proc.poll()
                if rc is not None:
                    break
                fault = guard.tick()
                if fault:
                    current_proc.terminate()
                    try:
                        rc = current_proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        current_proc.kill()
                        rc = current_proc.wait(timeout=2.0)
                    break
                if stopping or not _is_parent_alive(outer_parent_pid):
                    try:
                        current_proc.terminate()
                        current_proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        current_proc.kill()
                        current_proc.wait(timeout=2.0)
                    except Exception:
                        pass
                    return stop_exit_code if stopping else 143
                time.sleep(0.15)

            current_proc = None
            if stopping:
                return stop_exit_code

            timed_out = min(deadline_wall - time.time(), deadline_mono - time.monotonic()) <= 5
            if not fault:
                fault = guard.after_exit(rc, timed_out)
            if fault == "retry":
                continue
            if fault:
                outcome = guard.recover(fault)
                if first_run:
                    iteration = 0  # 首次启动就失败：--ack-and-watch 可能没生效，换回旧版后重新执行（重复确认是幂等的）
                if outcome.get("halted"):
                    print(json.dumps({"event": "auto_upgrade_halted", "reason": fault, "active_version": ver_id},
                                     ensure_ascii=False, indent=2))
                    return 3
                # 唤醒内容已写到 stdout：照常退出让会话处理，下次启动即为回滚后的版本
                if rc == 0:
                    return 0
                continue

            if rc == RELOAD_EXIT_CODE:
                now = time.monotonic()
                reload_timestamps = [t for t in reload_timestamps if now - t <= CIRCUIT_WINDOW_SEC]
                reload_timestamps.append(now)
                if len(reload_timestamps) >= CIRCUIT_MAX_RELOADS:
                    if guard.monitor is not None and guard.recover("reload_loop").get("result") == "rolled_back":
                        reload_timestamps.clear()
                        continue
                    print(
                        json.dumps(
                            {
                                "event": "reload_circuit_open",
                                "detail": f"{CIRCUIT_WINDOW_SEC:.0f}s 内连续热切换达 {CIRCUIT_MAX_RELOADS} 次，已熔断停止防止死循环",
                                "active_version": ver_id,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return 3
                continue

            # 其余所有退出码（0 唤醒 / 2 超时 / 3 错误 / 4 已有存活锁 / 1 参数错）原样透传
            return rc
    finally:
        if current_proc is not None and current_proc.poll() is None:
            try:
                current_proc.terminate()
                current_proc.wait(timeout=2.0)
            except Exception:
                try:
                    current_proc.kill()
                except Exception:
                    pass
        guard.close()
        job_guard.close()


if __name__ == "__main__":
    raise SystemExit(main())
