"""在线热更新下载加速：多通道回退 / 通道记忆 / sha256 强制校验 / 超时有下限。

背景：在线更新曾是「宿主网关先查 api.github.com，再直连 release 资产」，
国内多数机器两段都会卡住，把请求拖过系统 nginx 的 60s 阈值，页面只剩
「HTTP 504」。改成「直拼 release 路径 + 直连/国内反代多通道 + 总预算硬截断」
后，这里把行为钉住。
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import tarfile
import time
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "webui_gateway_accel", Path(__file__).resolve().parents[1] / "webui_gateway.py")
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


def _make_pkg(version: str = "2.7.11", payload: bytes = b"x = 1\n") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        man = json.dumps({"version": version, "restart": ["host"]}).encode()
        info = tarfile.TarInfo("MANIFEST.json")
        info.size = len(man)
        tf.addfile(info, io.BytesIO(man))
        info = tarfile.TarInfo("payload/proxy/x.py")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


def _sha_line(pkg: bytes) -> bytes:
    return (hashlib.sha256(pkg).hexdigest() + "  fnmusic-ext-hotfix.tar.gz\n").encode()


@pytest.fixture(autouse=True)
def _reset_mirror_memory(monkeypatch):
    monkeypatch.setattr(_MOD, "_MIRROR_LAST_OK", [])
    monkeypatch.setattr(_MOD, "_DIRECT_STATE", {"ok": True})


def test_direct_fail_falls_back_to_mirror(monkeypatch):
    """直连挂掉时必须换反代，且拿到包后能正常解出 payload。"""
    pkg = _make_pkg()
    seen: list[str] = []

    def fake_download(url, token="", timeout=8.0):
        seen.append(url)
        if url.startswith("https://github.com/"):
            raise OSError("connection reset by peer")
        return _sha_line(pkg) if url.endswith(".sha256") else pkg

    monkeypatch.setattr(_MOD, "_http_download", fake_download)
    out = _MOD._fetch_hotfix_package("2.7.11")

    assert out["restart"] == ["host"]
    assert out["files"]["proxy/x.py"] == b"x = 1\n"
    hits = [u for u in seen if "ghfast.top" in u or "gh-proxy.com" in u]
    assert hits, f"没有回退到反代，实际请求：{seen}"
    assert _MOD._MIRROR_LAST_OK, "成功的通道没有被记住"


def test_direct_success_skips_mirrors(monkeypatch):
    """直连能通时不该白试反代（省掉每次固定的等待）。"""
    pkg = _make_pkg()
    seen: list[str] = []

    def fake_download(url, token="", timeout=8.0):
        seen.append(url)
        return _sha_line(pkg) if url.endswith(".sha256") else pkg

    monkeypatch.setattr(_MOD, "_http_download", fake_download)
    _MOD._fetch_hotfix_package("2.7.11")
    assert all(u.startswith("https://github.com/") for u in seen), seen


def test_all_channels_fail_raises_readable_error(monkeypatch):
    """全通道失败要抛可读异常（调用方转 502），而不是静默或挂死。"""
    def boom(url, token="", timeout=8.0):
        raise OSError("timed out")

    monkeypatch.setattr(_MOD, "_http_download", boom)
    monkeypatch.setattr(_MOD, "_http_get_json", lambda *a, **k: None)

    with pytest.raises(_MOD._HotfixFetchError) as ei:
        _MOD._fetch_hotfix_package("9.9.9")
    msg = str(ei.value)
    assert "timed out" in msg or "通道" in msg


def test_sha_mismatch_is_rejected(monkeypatch):
    """反代回来的包必须与官方 .sha256 逐字节一致，不一致直接拒绝应用。"""
    pkg = _make_pkg()

    def fake_download(url, token="", timeout=8.0):
        return b"0" * 64 + b"  fnmusic-ext-hotfix.tar.gz\n" if url.endswith(".sha256") else pkg

    monkeypatch.setattr(_MOD, "_http_download", fake_download)
    with pytest.raises(_MOD._HotfixFetchError) as ei:
        _MOD._fetch_hotfix_package("2.7.11")
    assert "sha256" in str(ei.value)


def test_channel_order_prefers_last_success():
    _MOD._remember_channel("https://gh-proxy.com/")
    _MOD._remember_channel("https://ghfast.top/")
    order = _MOD._channel_order()
    assert order[0] == "", "直连可用时应排第一"
    assert order[1] == "https://ghfast.top/", "最近成功的通道应排到直连之后"
    assert len(order) == 1 + len(_MOD.RELEASE_MIRRORS)


def test_direct_is_demoted_after_timeout(monkeypatch):
    """直连超时一次后必须沉到队尾：否则 tar 和 sha 各空等一次，白耗十几秒。"""
    pkg = _make_pkg()

    def fake_download(url, token="", timeout=8.0):
        if url.startswith("https://github.com/"):
            raise OSError("The read operation timed out")
        return _sha_line(pkg) if url.endswith(".sha256") else pkg

    monkeypatch.setattr(_MOD, "_http_download", fake_download)
    _MOD._fetch_hotfix_package("2.7.11")

    order = _MOD._channel_order()
    assert order[0] != "", "直连刚失败过，不该继续排第一"
    assert order[-1] == "", "直连应降到队尾兜底"


def test_remaining_is_clamped_to_positive():
    """预算耗尽时超时必须兜到 1s，不能让 urlopen 收到非正数。"""
    assert _MOD._remaining(time.monotonic() - 100) == 1.0
    assert _MOD._remaining(time.monotonic() + 100) == _MOD.HOTFIX_CHANNEL_TIMEOUT
    # 各段超时必须明显小于系统网关阈值，否则又会变成 504
    assert _MOD.HOTFIX_DIRECT_TIMEOUT < 60
    assert _MOD.HOTFIX_FETCH_BUDGET < 60
    assert _MOD.HOTFIX_FETCH_BUDGET + 10 < 60
