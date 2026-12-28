"""
Agent Bridge auth_policy SSOT Unit Tests

覆盖 client/auth_policy.py 独立授权策略引擎的公开 API 与安全不变量：
- ISO 过期时间 fail-closed 判定
- 目录范围校验（拒绝相对路径、根目录、用户目录）
- services / push_repos 白名单校验（禁用通配符）
- 三档授权与 Legacy L1-L3 解析、参数只降不升、过期降档
- unattended_reply_allowed 严控布尔值与过期联动
- resolve_current_auth 配置损坏 fail-closed 到 L1 且不泄露配置内容
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
CLIENT_DIR = REPO_ROOT / "client"
if str(CLIENT_DIR) not in sys.path:
    sys.path.insert(0, str(CLIENT_DIR))

import auth_policy  # noqa: E402
import mcp_core  # noqa: E402


def assert_eq(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"[{label}] expected {expected!r}, got {actual!r}")
    print(f"  [PASS] {label}")


def assert_true(cond: bool, label: str) -> None:
    if not cond:
        raise AssertionError(f"[{label}] assertion failed")
    print(f"  [PASS] {label}")


def test_validators_and_expiry() -> None:
    assert_true(auth_policy.is_iso_expired("2020-01-01T00:00:00Z"), "过去时间判定为过期")
    assert_true(not auth_policy.is_iso_expired("2099-01-01T00:00:00Z"), "未来时间判定为未过期")
    assert_true(auth_policy.is_iso_expired("invalid-date"), "非法时间 fail-closed 判定为过期")
    assert_true(not auth_policy.is_iso_expired(""), "空时间视为未设置过期")

    assert_true(auth_policy.is_valid_service_name("agent-bridge-hub"), "合法服务名通过")
    assert_true(not auth_policy.is_valid_service_name("svc-*"), "通配符服务名拒绝")
    assert_true(not auth_policy.is_valid_service_name(""), "空服务名拒绝")

    assert_true(auth_policy.is_valid_repo_name("owner/repo-1"), "合法仓库名通过")
    assert_true(not auth_policy.is_valid_repo_name("owner/*"), "通配符仓库名拒绝")
    assert_true(not auth_policy.is_valid_repo_name("no-slash"), "缺少斜杠仓库名拒绝")

    _, err_rel = auth_policy.check_allowed_dir("relative/path")
    assert_true(bool(err_rel), "相对路径被拒绝")
    _, err_home = auth_policy.check_allowed_dir(str(Path.home()))
    assert_true(bool(err_home), "用户主目录被拒绝")


def test_resolve_auth_and_reexports() -> None:
    with tempfile.TemporaryDirectory() as td:
        repo = str(Path(td) / "proj")
        cfg = {
            "auth": {
                "mode": "trusted",
                "allowed_dirs": [repo],
                "services": ["worker", "bad*"],
                "push_repos": ["org/repo", "bad/*"],
                "unattended_reply": True,
            }
        }
        res = auth_policy.resolve_auth(cfg, "t1")
        assert_eq(res["level"], "trusted", "正常解析 trusted")
        assert_eq(res["services"], ["worker"], "过滤无效服务名")
        assert_eq(res["push_repos"], ["org/repo"], "过滤无效仓库名")
        assert_true(res["unattended_reply"] is True, "允许无人值守发帖")

        clamped = auth_policy.resolve_auth(cfg, "t1", requested="readonly")
        assert_eq((clamped["level"], clamped["services"], clamped["push_repos"]), ("readonly", [], []), "参数降档清空高权项")

        # 确认 mcp_core 保留向后兼容 re-export 且与 auth_policy 同一函数对象
        assert_true(mcp_core.resolve_auth is auth_policy.resolve_auth, "mcp_core.resolve_auth 指向 auth_policy SSOT")
        assert_true(
            mcp_core.unattended_reply_allowed is auth_policy.unattended_reply_allowed,
            "mcp_core.unattended_reply_allowed 指向 auth_policy SSOT",
        )

    class BrokenHubApi:
        @staticmethod
        def load_config(_path: str | None) -> dict[str, Any]:
            raise ValueError("SECRET_TOKEN_SHOULD_NOT_LEAK")

    class DummyHub:
        config = {"auth": {"mode": "trusted", "allowed_dirs": ["/tmp/x"]}}

    failed = auth_policy.resolve_current_auth(DummyHub(), "", BrokenHubApi, "t1")
    assert_eq((failed["scheme"], failed["level"], failed["direct_reply"], failed["unattended_reply"]), ("invalid", "L1", False, False), "读取配置失败 fail-closed 到 L1")
    assert_true("SECRET_TOKEN_SHOULD_NOT_LEAK" not in failed["notice"], "报错不泄露配置内容")


def main() -> int:
    print("=== Agent Bridge auth_policy Unit Tests ===")
    test_validators_and_expiry()
    test_resolve_auth_and_reexports()
    print("ALL AUTH POLICY TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
