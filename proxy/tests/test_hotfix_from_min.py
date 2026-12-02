"""热更新包的 from_min 约束：低于声明版本的请求必须被拒，而不是装成半新半旧。

为什么要有这条：热更新只覆盖白名单里的代码文件，覆盖不了镜像脚本、Dockerfile、
依赖。若中间某版改过这些，从更低的版本直接跳到最新，会得到「代码是新的、镜像
还是老的」——比不更新更糟，且用户以为已经修好了。

老包（手工产的 2.7.13 及以前）没有 from_min 字段，必须继续可用（向后兼容）。
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
from pathlib import Path

_GW_PATH = Path(__file__).resolve().parents[1] / "webui_gateway.py"


def _load():
    spec = importlib.util.spec_from_file_location("webui_gateway_from_min", _GW_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Sock:
    def __init__(self):
        self.sent = b""

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def close(self) -> None:
        pass


def _prepare(tmp_path, monkeypatch, base_version="2.7.13"):
    gw = _load()
    repo = tmp_path / "repo"
    (repo / "lxmusic-service").mkdir(parents=True)
    (repo / "lxmusic-service" / "app.py").write_text("old\n", encoding="utf-8")
    (repo / "VERSION").write_text(base_version + "\n", encoding="utf-8")
    monkeypatch.setattr(gw, "HOST_REPO_ROOT", repo)
    monkeypatch.setattr(gw, "HOTFIX_BACKUP_ROOT", repo / ".hotfix-backup")
    monkeypatch.setattr(gw, "HOTFIX_VERSION_FILE", repo / ".hotfix-version")
    monkeypatch.setattr(gw, "_installed_version", lambda: "")
    monkeypatch.setattr(gw, "_sync_appcenter_version", lambda v: False)
    return gw, repo


def _request(version="2.7.14", from_min=None, body=b"new\n"):
    raw = body
    req = {
        "version": version,
        "files": [{
            "path": "/repo/lxmusic-service/app.py",
            "sha256": hashlib.sha256(raw).hexdigest(),
            "content_b64": base64.b64encode(raw).decode("ascii"),
        }],
        "restart": [],
    }
    if from_min is not None:
        req["from_min"] = from_min
    return req


def _run(gw, req):
    sock = _Sock()
    gw._run_hotfix(sock, req)
    head, _, body = sock.sent.decode("utf-8").partition("\r\n\r\n")
    return head.splitlines()[0], json.loads(body or "{}")


def test_rejects_when_current_below_from_min(tmp_path, monkeypatch):
    gw, repo = _prepare(tmp_path, monkeypatch, base_version="2.7.13")
    status, payload = _run(gw, _request(version="2.7.15", from_min="2.7.14"))

    assert "409" in status
    assert payload["ok"] is False
    assert payload["from_min"] == "2.7.14"
    assert "2.7.14" in payload["error"] and "当前 v2.7.13" in payload["error"]
    # 关键：一个字节都没写，文件仍是旧的
    assert (repo / "lxmusic-service" / "app.py").read_text(encoding="utf-8") == "old\n"
    assert not (repo / ".hotfix-version").exists()


def test_accepts_when_current_meets_from_min(tmp_path, monkeypatch):
    gw, repo = _prepare(tmp_path, monkeypatch, base_version="2.7.14")
    status, payload = _run(gw, _request(version="2.7.15", from_min="2.7.13"))

    assert "200" in status
    assert payload["ok"] is True and payload["applied"] == 1
    assert (repo / "lxmusic-service" / "app.py").read_text(encoding="utf-8") == "new\n"


def test_legacy_package_without_from_min_still_applies(tmp_path, monkeypatch):
    """2.7.13 及以前手工产的老包没有 from_min 字段，不能被这条新规则挡掉。"""
    gw, repo = _prepare(tmp_path, monkeypatch, base_version="2.7.0")
    status, payload = _run(gw, _request(version="2.7.15", from_min=None))

    assert "200" in status
    assert payload["ok"] is True
    assert (repo / "lxmusic-service" / "app.py").read_text(encoding="utf-8") == "new\n"


def test_from_min_tolerates_v_prefix(tmp_path, monkeypatch):
    gw, repo = _prepare(tmp_path, monkeypatch, base_version="2.7.13")
    status, payload = _run(gw, _request(version="2.7.15", from_min="v2.7.14"))

    assert "409" in status
    assert payload["from_min"] == "2.7.14"      # 归一化后回给前端
