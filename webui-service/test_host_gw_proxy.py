"""/api/host-* 转发：浏览器那条链路里，这些请求必须先回到宿主网关。

背景（线上实测）：fnOS 并不把 /app/fnmusic-ext/* 交给网关 socket，而是直接反代
到本服务（容器 8004 ← 宿主 127.0.0.1:8774）。前端 fetch 相对路径，剥前缀后落在
FastAPI 上，于是 2.7.16 点「在线更新」拿到 {"detail":"Not Found"}。本组测试锁住
三件事：路径/方法原样转发、注入管理员头、响应字节原样回传；以及 socket 缺失时
给出可读的 503，而不是让前端看见 FastAPI 的 404。
"""
from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

HERE = Path(__file__).resolve().parent


def _load_webui():
    spec = importlib.util.spec_from_file_location("webui_service_app_gw", HERE / "app.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["webui_service_app_gw"] = mod
    spec.loader.exec_module(mod)
    return mod


webui = _load_webui()


class FakeGw:
    """一个只服务一次请求的 unix socket「宿主网关」。"""

    def __init__(self, sock_path: Path, response: bytes, chunked: bool = False):
        self.sock_path = sock_path
        self.response = response
        self.chunked = chunked
        self.request_line = ""
        self.headers: dict[str, str] = {}
        self.body = b""
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(str(sock_path))
        self._srv.listen(1)
        self._srv.settimeout(10)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._thread.join(timeout=10)
        try:
            self._srv.close()
        except OSError:
            pass

    def _serve(self):
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        with conn:
            raw = b""
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                raw += chunk
            head, _, rest = raw.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            self.request_line = lines[0]
            for line in lines[1:]:
                name, _, value = line.partition(":")
                self.headers[name.strip().lower()] = value.strip()
            need = int(self.headers.get("content-length") or 0)
            while len(rest) < need:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                rest += chunk
            self.body = rest[:need]
            conn.sendall(self.response)


def _response(status: str, payload: bytes, ctype: str = "application/json") -> bytes:
    head = (f"HTTP/1.1 {status}\r\n"
            f"Content-Type: {ctype}\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n").encode("latin-1")
    return head + payload


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setitem(webui.CONF, "repo_dir", str(tmp_path))
    return tmp_path


def _client() -> TestClient:
    # 浏览器链路上 trim 会注入 X-Trim-Isadmin，换取 AuthMiddleware 放行
    return TestClient(webui.app, headers={"X-Trim-Isadmin": "true"})


def test_auto_update_forwarded_to_gateway(repo):
    body = json.dumps({"target": "2.7.17"}).encode()
    payload = json.dumps({"ok": True, "version": "2.7.17", "applied": 1}).encode()
    with FakeGw(repo / ".upgrade-gw.sock", _response("200 OK", payload)) as gw:
        resp = _client().post("/api/host-auto-update", content=body,
                              headers={"Content-Type": "application/json"})
        assert resp.status_code == 200
    assert resp.json()["version"] == "2.7.17"
    # 网关只认这两条完整路径（见 proxy/webui_gateway.py HOST_AUTO_UPDATE_PATHS）
    assert gw.request_line == "POST /app/fnmusic-ext/api/host-auto-update HTTP/1.1"
    assert gw.headers["x-trim-isadmin"] == "true"
    assert json.loads(gw.body) == {"target": "2.7.17"}


def test_desktop_prefix_is_stripped_before_forwarding(repo):
    """前端发的是 /app/fnmusic-ext/api/host-hotfix；剥前缀后本服务仍要转发到同一处。"""
    payload = b'{"ok": true, "applied": 2}'
    with FakeGw(repo / ".upgrade-gw.sock", _response("200 OK", payload)) as gw:
        resp = _client().post("/app/fnmusic-ext/api/host-hotfix", content=b"{}",
                              headers={"Content-Type": "application/json"})
        assert resp.status_code == 200
    assert gw.request_line == "POST /app/fnmusic-ext/api/host-hotfix HTTP/1.1"


def test_gateway_error_status_and_body_preserved(repo):
    payload = json.dumps({"ok": False, "error": "目标版本 v2.7.15 必须大于当前 v2.7.16"}).encode()
    with FakeGw(repo / ".upgrade-gw.sock", _response("409 Conflict", payload)):
        resp = _client().post("/api/host-auto-update", content=b'{"target":"2.7.15"}',
                              headers={"Content-Type": "application/json"})
    assert resp.status_code == 409
    assert resp.json()["error"].startswith("目标版本")


def test_chunked_response_is_dechunked(repo):
    payload = b'{"ok": true, "applied": 3}'
    chunked = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
               b"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
               b"%x\r\n%s\r\n0\r\n\r\n" % (len(payload), payload))
    with FakeGw(repo / ".upgrade-gw.sock", chunked, chunked=True):
        resp = _client().post("/api/host-hotfix-rollback", content=b"{}",
                              headers={"Content-Type": "application/json"})
        assert resp.status_code == 200
        assert resp.json()["applied"] == 3


def test_missing_socket_returns_readable_503(repo):
    resp = _client().post("/api/host-auto-update", content=b"{}",
                          headers={"Content-Type": "application/json"})
    assert resp.status_code == 503
    body = resp.json()
    assert body["ok"] is False and "宿主网关" in body["error"]


def test_only_whitelisted_paths_are_routed(repo):
    client = _client()
    for path in ("/api/host-evil", "/api/env/merge", "/api/status"):
        assert client.post(path, content=b"{}").status_code in (404, 405), path


def test_forward_paths_match_gateway_whitelist():
    """转发用的路径必须逐字命中宿主网关的白名单，否则 404 会原样回给用户。

    这条是「改了前缀、网关不认」的护栏：以前只能靠人工比对两处常量。
    """
    spec = importlib.util.spec_from_file_location(
        "webui_gateway_paths", HERE.parent / "proxy" / "webui_gateway.py")
    gw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gw)

    allowed = {
        "host-file": gw.HOST_FILE_PATHS,
        "host-hotfix": gw.HOST_HOTFIX_PATHS,
        "host-hotfix-rollback": gw.HOST_HOTFIX_ROLLBACK_PATHS,
        "host-auto-update": gw.HOST_AUTO_UPDATE_PATHS,
        "host-upgrade": gw.HOST_UPGRADE_PATHS,
        "host-publish": gw.HOST_PUBLISH_PATHS,
    }
    assert set(allowed) == set(webui._HOST_GW_TARGETS)
    for name, paths in allowed.items():
        assert f"{webui._HOST_GW_PREFIX}{name}" in paths, name
