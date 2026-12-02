"""source_runtime 单元测试：元数据解析、下载防护、stdio 协议（FakeProc）、SourceManager 状态机。

Node 沙箱端到端（bridge.js 真进程）仅在环境有 node 时执行。
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import signal
import sys
from pathlib import Path

import httpx
import pytest

import source_runtime as sr
from conftest import STUB_SCRIPT

NODE_BIN = shutil.which("node")

_VALID_HEADER = (
    "/*!\n"
    " * @name 测试源\n"
    " * @version 1.2.3\n"
    " * @author someone\n"
    " * @description a test source\n"
    " * @homepage https://example.com/src\n"
    " */\n"
    "console.log('boot')\n"
)


# ------------------------------------------------------------------ 元数据 ---

def test_parse_script_meta_fields():
    meta = sr.parse_script_meta(_VALID_HEADER)
    assert meta["name"] == "测试源"
    assert meta["version"] == "1.2.3"
    assert meta["author"] == "someone"
    assert meta["description"] == "a test source"
    assert meta["homepage"] == "https://example.com/src"


def test_parse_script_meta_requires_header_block():
    with pytest.raises(sr.SourceError) as ei:
        sr.parse_script_meta("// @name x\nvar a = 1")
    assert ei.value.category == "invalid"


def test_parse_script_meta_requires_name():
    with pytest.raises(sr.SourceError) as ei:
        sr.parse_script_meta("/*\n * @version 1.0.0\n */\nvar a = 1")
    assert ei.value.category == "invalid"


def test_parse_script_meta_truncates_long_fields():
    script = f"/*\n * @name {'x' * 40}\n * @author {'y' * 80}\n */\n"
    meta = sr.parse_script_meta(script)
    # 超长字段截断为 limit 长度 + "..."
    assert meta["name"] == "x" * 24 + "..."
    assert meta["author"] == "y" * 56 + "..."


def test_parse_script_meta_ignores_unknown_keys():
    script = "/*\n * @name ok\n * @unknown whatever\n */\n"
    meta = sr.parse_script_meta(script)
    assert meta == {"name": "ok"}


# ------------------------------------------------------------------ 档位映射 ---

def test_script_quality_for_tier_preferences():
    assert sr.script_quality_for_tier("lossless", ["128k", "320k", "flac", "flac24bit"]) == "flac"
    # flac24bit 在无 flac 时兜底
    assert sr.script_quality_for_tier("lossless", ["flac24bit", "hires"]) == "flac24bit"
    assert sr.script_quality_for_tier("high", ["128k", "320k"]) == "320k"
    assert sr.script_quality_for_tier("standard", ["flac", "128k"]) == "128k"
    assert sr.script_quality_for_tier("lossless", ["128k"]) is None
    assert sr.script_quality_for_tier("high", ["128k", "flac"]) is None


def test_build_music_info_platform_keys():
    item = {
        "id": "lx:kg:KGHASH", "_identifier": "KGHASH", "title": "晴天", "artist": "周杰伦",
        "album": "叶惠美", "duration_s": 269, "cover_url": "https://img/1.jpg", "hash": "KGHASH",
    }
    item["album_id"] = "966846"
    info = sr.build_music_info(item, "kg")
    assert info["hash"] == "KGHASH"
    assert info["songmid"] == "KGHASH"  # 部分脚本读 songmid
    assert info["id"] == "KGHASH"
    assert info["albumId"] == "966846"  # 六音酷狗 musicUrl 解构 albumId
    assert info["interval"] == "269"  # 官方 musicInfo.interval 是纯秒数字符串
    assert info["meta"]["picUrl"] == "https://img/1.jpg"

    kw = sr.build_music_info({"_identifier": "228908", "rid": "228908", "title": "t"}, "kw")
    assert kw["rid"] == "228908"
    wy = sr.build_music_info({"_identifier": "186016", "song_id": "186016"}, "wy")
    assert wy["songId"] == "186016"
    mg = sr.build_music_info(
        {"_identifier": "600929", "copyright_id": "600929", "album_id": "11094"}, "mg",
    )
    assert mg["copyrightId"] == "600929"  # 主流洛雪源 mg 解构 copyrightId
    assert mg["albumId"] == "11094"
    tx = sr.build_music_info(
        {"_identifier": "MID", "songmid": "MID", "str_media_mid": "MEDIA", "album_id": "8220"},
        "tx",
    )
    assert tx["songmid"] == "MID"
    assert tx["strMediaMid"] == "MEDIA"  # 与 songmid 不是同一个字段
    assert tx["albumId"] == "8220"
    assert "strMediaMid" not in sr.build_music_info({"_identifier": "MID", "songmid": "MID"}, "tx")
    assert sr.build_music_info({"_identifier": "1"}, "wy")["meta"]["picUrl"] is None
    assert sr.build_music_info({"_identifier": "1", "duration_s": 61.6}, "kg")["interval"] == "61"


# ------------------------------------------------------------------ 下载防护 ---

def _patch_http(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(**kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(sr.httpx, "AsyncClient", factory)


def test_download_script_ok(monkeypatch):
    def handler(request):
        return httpx.Response(200, text=_VALID_HEADER)

    _patch_http(monkeypatch, handler)
    script = asyncio.run(sr.download_script("https://src.test/1.js"))
    assert script == _VALID_HEADER


def test_download_script_rejects_non_http_scheme():
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("ftp://src.test/1.js"))
    assert ei.value.category == "download"


def test_download_script_http_error(monkeypatch):
    _patch_http(monkeypatch, lambda r: httpx.Response(404))
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("https://src.test/missing.js"))
    assert ei.value.category == "download"


def test_download_script_redirect_limit(monkeypatch):
    def handler(request):
        return httpx.Response(302, headers={"Location": str(request.url)})

    _patch_http(monkeypatch, handler)
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("https://loop.test/1.js"))
    assert "重定向" in str(ei.value)


def test_download_script_declared_size_limit(monkeypatch):
    _patch_http(monkeypatch, lambda r: httpx.Response(200, headers={"Content-Length": "9000001"}))
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("https://big.test/1.js"))
    assert ei.value.category == "download"


def test_download_script_body_size_limit(monkeypatch):
    _patch_http(monkeypatch, lambda r: httpx.Response(200, content=b"x" * (sr.SCRIPT_MAX_BYTES + 1)))
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("https://big.test/1.js"))
    assert ei.value.category == "download"


def test_download_script_invalid_utf8(monkeypatch):
    _patch_http(monkeypatch, lambda r: httpx.Response(200, content=b"\xff\xfe\xfa"))
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("https://bin.test/1.js"))
    assert ei.value.category == "invalid"


def test_download_script_missing_header(monkeypatch):
    _patch_http(monkeypatch, lambda r: httpx.Response(200, text="var noHeader = 1"))
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("https://bad.test/1.js"))
    assert ei.value.category == "invalid"


# ------------------------------------------------------------ file:// 与上传 ---

def test_download_script_file_url(tmp_path):
    target = tmp_path / "my-source.js"
    target.write_text(_VALID_HEADER, encoding="utf-8")
    script = asyncio.run(sr.download_script(f"file://{target}"))
    assert script == _VALID_HEADER


def test_download_script_file_url_requires_absolute_path():
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script("file://relative/x.js"))
    assert ei.value.category == "download"


def test_download_script_file_url_missing_file(tmp_path):
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script(f"file://{tmp_path / 'nope.js'}"))
    assert ei.value.category == "download"


def test_download_script_file_url_invalid_script(tmp_path):
    target = tmp_path / "bad.js"
    target.write_text("var noHeader = 1", encoding="utf-8")
    with pytest.raises(sr.SourceError) as ei:
        asyncio.run(sr.download_script(f"file://{target}"))
    assert ei.value.category == "invalid"


def test_is_source_url_accepts_http_and_file():
    assert sr.is_source_url("https://a.test/1.js")
    assert sr.is_source_url("http://a.test/1.js")
    assert sr.is_source_url("file:///data/lxmusic/uploads/x.js")
    assert not sr.is_source_url("ftp://a.test/1.js")
    assert not sr.is_source_url("")
    assert not sr.is_source_url("/data/lxmusic/uploads/x.js")


def test_sanitize_upload_filename():
    assert sr.sanitize_upload_filename("../../etc/passwd") == "passwd.js"
    assert sr.sanitize_upload_filename("我的源 v1.js") == "我的源_v1.js"  # 空格净化为下划线
    assert sr.sanitize_upload_filename("no ext") == "no_ext.js"
    assert sr.sanitize_upload_filename("  ") == "source.js"
    assert sr.sanitize_upload_filename("a/b\\c:d.js") == "b_c_d.js"  # basename 先剥掉 a/（Linux）


def test_save_upload_roundtrip_and_collision(tmp_path):
    path1, url1 = sr.save_upload(tmp_path, "首次上传.js", _VALID_HEADER)
    assert path1.startswith(str(tmp_path / "uploads")) and path1.endswith(".js")
    assert url1 == f"file://{path1}"
    assert asyncio.run(sr.download_script(url1)) == _VALID_HEADER
    # 同名二次上传：不覆盖，追加时间戳后缀
    path2, url2 = sr.save_upload(tmp_path, "首次上传.js", _VALID_HEADER)
    assert path2 != path1 and url2 != url1


def test_save_upload_rejects_invalid_script(tmp_path):
    with pytest.raises(sr.SourceError):
        sr.save_upload(tmp_path, "bad.js", "var noHeader = 1")


# ------------------------------------------------------------ stdio 协议（FakeProc） ---

class FakeReader:
    def __init__(self):
        self._q: asyncio.Queue = asyncio.Queue()

    async def readline(self) -> bytes:
        item = await self._q.get()
        return b"" if item is None else item

    def feed(self, line: bytes):
        self._q.put_nowait(line)

    def eof(self):
        self._q.put_nowait(None)


class FakeStdin:
    def __init__(self, sink: list):
        self.sink = sink
        self.closed = False

    def write(self, data: bytes):
        self.sink.append(data)

    async def drain(self):
        return None

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self):
        self.stdout = FakeReader()
        self.stderr = FakeReader()
        self.lines_in: list[bytes] = []
        self.stdin = FakeStdin(self.lines_in)
        self.returncode = None
        self.spawn_args = None
        self.pid = 424242
        self.signals: list[int] = []

    def terminate(self):
        self.returncode = 0
        self.stdout.eof()
        self.stderr.eof()

    def kill(self):
        self.returncode = -9
        self.stdout.eof()
        self.stderr.eof()

    def send_signal(self, sig):
        # SIGTERM → terminate，SIGKILL → kill：与真实子进程语义一致
        self.signals.append(int(sig))
        if int(sig) == signal.SIGKILL:
            self.kill()
        else:
            self.terminate()

    async def wait(self):
        return self.returncode


def _inited_line(sources=None, status=True) -> bytes:
    payload = {
        "status": status,
        "sources": sources if sources is not None else {
            "kw": {"name": "酷我", "actions": ["musicUrl"], "qualitys": ["128k", "320k", "flac"]},
            "xx": {"name": "未知", "actions": ["musicUrl"], "qualitys": ["128k"]},  # 非法平台被忽略
        },
    }
    return (json.dumps({"type": "event", "name": "inited", "payload": payload}) + "\n").encode()


@pytest.fixture
def fake_spawn(monkeypatch):
    procs: list[FakeProc] = []

    async def spawn(*args, **kwargs):
        proc = FakeProc()
        proc.spawn_args = args
        procs.append(proc)
        return proc

    monkeypatch.setattr(sr.asyncio, "create_subprocess_exec", spawn)
    return procs


def _new_runtime(tmp_path):
    meta = sr.parse_script_meta(STUB_SCRIPT)
    return sr.UserSource(STUB_SCRIPT, meta, script_dir=str(tmp_path))


async def _respond(proc, *, result=None, error=None):
    while not proc.lines_in:
        await asyncio.sleep(0.001)
    msg = json.loads(proc.lines_in.pop(0))
    resp = {"id": msg["id"]}
    if error is not None:
        resp.update(ok=False, error=error)
    else:
        resp.update(ok=True, result=result)
    proc.stdout.feed((json.dumps(resp) + "\n").encode())


async def _drain_one(proc) -> dict:
    while not proc.lines_in:
        await asyncio.sleep(0.001)
    return json.loads(proc.lines_in.pop(0))


def test_user_source_start_and_platforms(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line())

        feed_task = asyncio.create_task(feeder())
        await rt.start()
        await feed_task
        proc = fake_spawn[0]
        assert set(rt.platforms) == {"kw"}  # xx 平台被 MUSIC_PLATFORMS 过滤
        assert rt.platforms["kw"]["qualitys"] == ["128k", "320k", "flac"]
        assert rt.running is True
        assert proc.spawn_args[0] == "node"
        assert proc.spawn_args[1].endswith("bridge.js")
        meta_json = json.loads(proc.spawn_args[3])
        assert meta_json.get("name") == "test-src"

        info = {"songmid": "42", "name": "晴天", "singer": "周杰伦", "interval": "04:29"}
        resp_task = asyncio.create_task(_respond(proc, result="https://media.test/a.flac"))
        url = await rt.music_url(info, "320k", platform="kw", timeout=2.0)
        await resp_task
        return url

    assert asyncio.run(run()) == "https://media.test/a.flac"


def test_user_source_request_payload_shape(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line())

        feed_task = asyncio.create_task(feeder())
        await rt.start()
        await feed_task
        proc = fake_spawn[0]
        info = {"songmid": "7", "name": "n", "singer": "s", "interval": "03:00"}
        call = asyncio.create_task(rt.music_url(info, "128k", platform="kw", timeout=2.0))
        sent = await _drain_one(proc)  # 先取走请求行，再回写响应
        proc.stdout.feed((json.dumps({"id": sent["id"], "ok": True, "result": "https://m/x.flac"}) + "\n").encode())
        url = await call
        return url, sent

    url, sent = asyncio.run(run())
    assert url == "https://m/x.flac"
    assert sent["type"] == "request"
    assert sent["source"] == "kw"
    assert sent["action"] == "musicUrl"
    assert sent["info"]["type"] == "128k"
    assert sent["info"]["musicInfo"]["songmid"] == "7"


def test_user_source_script_error(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line())

        feed_task = asyncio.create_task(feeder())
        await rt.start()
        await feed_task
        resp_task = asyncio.create_task(_respond(fake_spawn[0], error="cannot resolve"))
        try:
            await rt.music_url({"songmid": "1"}, "128k", platform="kw", timeout=2.0)
        except sr.SourceError as exc:
            await resp_task
            return exc
        await resp_task
        return None

    exc = asyncio.run(run())
    assert exc is not None and exc.category == "resolve"
    assert "cannot resolve" in str(exc)


def test_user_source_timeout(fake_spawn, tmp_path, monkeypatch):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line())

        feed_task = asyncio.create_task(feeder())
        await rt.start()
        await feed_task
        try:
            await rt.music_url({"songmid": "1"}, "128k", platform="kw", timeout=0.05)
        except sr.SourceError as exc:
            return exc
        return None

    exc = asyncio.run(run())
    assert exc is not None and exc.category == "resolve"
    assert "超时" in str(exc)


def test_user_source_rejects_non_http_result(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line())

        feed_task = asyncio.create_task(feeder())
        await rt.start()
        await feed_task
        resp_task = asyncio.create_task(_respond(fake_spawn[0], result="javascript:alert(1)"))
        try:
            await rt.music_url({"songmid": "1"}, "128k", platform="kw", timeout=2.0)
        except sr.SourceError as exc:
            await resp_task
            return exc
        await resp_task
        return None

    exc = asyncio.run(run())
    assert exc is not None and exc.category == "resolve"


def test_user_source_init_status_false(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line(status=False))

        feed_task = asyncio.create_task(feeder())
        try:
            await rt.start()
        except sr.SourceError as exc:
            return exc
        finally:
            await feed_task
        return None

    exc = asyncio.run(run())
    assert exc is not None and exc.category == "init"
    assert "status" in str(exc)


def test_user_source_init_timeout(fake_spawn, tmp_path, monkeypatch):
    monkeypatch.setattr(sr, "INIT_TIMEOUT_S", 0.05)
    state = {}

    async def run():
        rt = _new_runtime(tmp_path)
        try:
            await rt.start()
        except sr.SourceError as exc:
            state["exc"] = exc
            state["proc"] = fake_spawn[0] if fake_spawn else None

    asyncio.run(run())
    assert state["exc"].category == "init"
    proc = state["proc"]
    assert proc is not None and proc.returncode is not None  # 已 terminate


def test_user_source_no_music_platform(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            # 只声明歌词 action：无 musicUrl → 不可用
            fake_spawn[0].stdout.feed(_inited_line(sources={
                "kw": {"name": "kw", "actions": ["lyric"], "qualitys": ["128k"]},
            }))

        feed_task = asyncio.create_task(feeder())
        try:
            await rt.start()
        except sr.SourceError as exc:
            await feed_task
            return exc
        await feed_task
        return None

    exc = asyncio.run(run())
    assert exc is not None and exc.category == "init"


def test_user_source_process_exit_fails_pending(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line())

        feed_task = asyncio.create_task(feeder())
        await rt.start()
        await feed_task
        proc = fake_spawn[0]
        call = asyncio.create_task(rt.music_url({"songmid": "1"}, "128k", platform="kw", timeout=3.0))
        while not proc.lines_in:
            await asyncio.sleep(0.001)
        proc.stdout.eof()  # Node 进程退出
        try:
            await call
        except sr.SourceError as exc:
            return exc
        return None

    exc = asyncio.run(run())
    assert exc is not None and exc.category == "resolve"


def test_user_source_stop_cleans_script(fake_spawn, tmp_path):
    async def run():
        rt = _new_runtime(tmp_path)

        async def feeder():
            while not fake_spawn:
                await asyncio.sleep(0.001)
            fake_spawn[0].stdout.feed(_inited_line())

        feed_task = asyncio.create_task(feeder())
        await rt.start()
        await feed_task
        script_path = rt._script_path
        assert script_path is not None and script_path.exists()
        await rt.stop()
        return script_path

    script_path = asyncio.run(run())
    assert not script_path.exists()


# ------------------------------------------------------------------ SourceManager ---

class FakeUserSource:
    instances: list["FakeUserSource"] = []

    def __init__(self, script: str, meta: dict, *, script_dir=None):
        self.script = script
        self.meta = meta
        self.stopped = False
        self.running = True
        FakeUserSource.instances.append(self)

    async def start(self):
        return None

    async def stop(self):
        self.stopped = True
        self.running = False

    def qualitys(self, platform):
        return ["128k", "320k", "flac"]

    def music_platforms(self):
        return ["kw"]

    async def music_url(self, info, quality, *, platform, timeout=10.0):
        return "https://media.test/a.flac"

    def describe(self):
        return {"name": self.meta.get("name"), "running": self.running}


@pytest.fixture
def fake_user_source(monkeypatch):
    FakeUserSource.instances = []
    monkeypatch.setattr(sr, "UserSource", FakeUserSource)

    async def fake_download(url):
        return STUB_SCRIPT

    monkeypatch.setattr(sr, "download_script", fake_download)
    return FakeUserSource


def test_manager_activate_persists_state(fake_user_source, tmp_path):
    mgr = sr.SourceManager(state_dir=str(tmp_path))
    asyncio.run(mgr.activate("https://src.test/one.js"))
    state = mgr.read_state()
    assert state["url"] == "https://src.test/one.js"
    assert mgr.script_cache.read_text(encoding="utf-8") == STUB_SCRIPT
    assert mgr.active_url == "https://src.test/one.js"
    assert mgr.get() is FakeUserSource.instances[0]

    # 二次激活：旧运行时停用
    asyncio.run(mgr.activate("https://src.test/two.js"))
    assert FakeUserSource.instances[0].stopped is True
    assert mgr.get() is FakeUserSource.instances[1]
    assert mgr.read_state()["url"] == "https://src.test/two.js"


def test_manager_load_prefers_state_over_seed(fake_user_source, tmp_path, monkeypatch):
    mgr = sr.SourceManager(state_dir=str(tmp_path), seed_url="https://src.test/seed.js")
    mgr.state_path.write_text(json.dumps({"url": "https://src.test/state.js"}), encoding="utf-8")
    asyncio.run(mgr.load())
    assert mgr.active_url == "https://src.test/state.js"


def test_manager_load_falls_back_to_cached_script(fake_user_source, tmp_path, monkeypatch):
    async def failing_download(url):
        raise sr.SourceError("download", "下载失败: network down")

    monkeypatch.setattr(sr, "download_script", failing_download)
    mgr = sr.SourceManager(state_dir=str(tmp_path), seed_url="https://src.test/gone.js")
    # 上次激活留下的缓存脚本
    mgr.state_path.write_text(json.dumps({"url": "https://src.test/gone.js"}), encoding="utf-8")
    mgr.script_cache.write_text(STUB_SCRIPT, encoding="utf-8")
    asyncio.run(mgr.load())
    assert mgr.get() is not None
    assert mgr.last_error.startswith("download:")


def test_manager_load_without_anything_is_silent(fake_user_source, tmp_path):
    mgr = sr.SourceManager(state_dir=str(tmp_path))
    asyncio.run(mgr.load())
    assert mgr.get() is None
    assert mgr.active_url == ""
    assert mgr.last_error == ""


def test_manager_get_returns_none_after_stop(fake_user_source, tmp_path):
    mgr = sr.SourceManager(state_dir=str(tmp_path))
    asyncio.run(mgr.activate("https://src.test/one.js"))
    runtime = mgr.get()
    asyncio.run(mgr.shutdown())
    assert mgr.get() is None


def test_manager_state_dir_fallback_when_unwritable(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")
    mgr = sr.SourceManager(state_dir=str(blocker / "sub"))
    assert mgr.state_dir != blocker / "sub"
    assert mgr.state_dir.exists()


# ----------------------------------------------------- 沙箱 console 完整性 ---

# 洛雪桌面端给脚本的是完整 console；野生源脚本普遍调用 group/table/count/time 等，
# 桥里缺任何一个方法都会让脚本抛 "console.xxx is not a function" 直接打断解析
# （真实事故：全豆要/ikun 源调用 console.group 导致 musicUrl 全挂）。宿主无 node，
# 用静态结构断言锁住方法集。
REQUIRED_CONSOLE_METHODS = (
    "log", "info", "warn", "error", "debug",
    "group", "groupCollapsed", "groupEnd",
    "table", "dir", "dirxml", "trace",
    "count", "countReset", "assert",
    "time", "timeLog", "timeEnd",
    "clear", "profile", "profileEnd", "timeStamp", "context",
)


def test_bridge_console_exposes_full_standard_api():
    bridge = Path(sr.__file__).with_name("js") / "bridge.js"
    text = bridge.read_text(encoding="utf-8")
    start = text.index("const sandboxConsole = {")
    end = text.index("};", start)
    block = text[start:end]
    defined = set(re.findall(r"^\s{2}(\w+):", block, re.M))
    missing = [m for m in REQUIRED_CONSOLE_METHODS if m not in defined]
    assert not missing, f"bridge.js sandboxConsole 缺少方法: {missing}"


def test_bridge_request_body_aligns_with_desktop_json_parsing():
    """桌面版 lx.request 对可 JSON 解析的响应体自动转对象（官方 preload.js 行为），
    野生脚本普遍直接读 body.code 等字段；桥必须保持一致，否则脚本 undefined 崩溃。
    行为级验证见 js/test_bridge.js（需 node）；本断言在无 node 环境仍然生效。"""
    bridge = Path(sr.__file__).with_name("js") / "bridge.js"
    text = bridge.read_text(encoding="utf-8")
    assert re.search(r"=\s*JSON\.parse\(text\)", text), \
        "bridge.js 响应体必须尝试 JSON.parse（失败保持字符串）"
    # httpFetch 内只允许一处 let body（外层请求体）：循环内再声明同名变量会触发
    # let TDZ，带 body/form 的 POST 在发送前即 ReferenceError（2.1.1 修复的回归）
    start = text.index("async function httpFetch")
    end = text.index("\n}", start)
    block = text[start:end]
    assert len(re.findall(r"\blet body\b", block)) == 1, \
        "httpFetch 内出现第二处 let body（TDZ 会打断带请求体的请求）"


def test_bridge_sandbox_aligns_with_desktop_contract():
    """沙箱契约关键点静态断言（行为级验证见 js/test_bridge.js，需 node）：
    - rsaEncrypt 必须 NO_PADDING + 左零填充（官方 preload 精确复刻，网易 weapi 依赖）
    - 沙箱必须提供桌面渲染上下文里脚本惯用的 Web API（缺任一个即 ReferenceError）
    - lx.request 默认超时/重定向上限对齐桌面版（60s / 10 跳）
    """
    bridge = Path(sr.__file__).with_name("js") / "bridge.js"
    text = bridge.read_text(encoding="utf-8")
    assert "RSA_NO_PADDING" in text, "rsaEncrypt 必须使用官方 NO_PADDING 语义"
    assert "Buffer.alloc(128 - " in text, "rsaEncrypt 必须左零填充到 128 字节"
    sandbox_start = text.index("const sandbox = {")
    sandbox_end = text.index("};", sandbox_start)
    sandbox_block = text[sandbox_start:sandbox_end]
    for api in ("setInterval", "atob", "btoa", "TextEncoder", "TextDecoder",
                "fetch", "performance", "webcrypto"):
        assert re.search(rf"\b{api}\b", sandbox_block), f"沙箱缺少桌面版可用的 {api}"
    assert "Math.min(Number(options.timeout), 60000)" in text, \
        "lx.request 超时必须对齐桌面版 60s 上限"


# ------------------------------------------------------------------ Node 集成 ---

@pytest.mark.skipif(NODE_BIN is None, reason="node runtime not available")
def test_bridge_end_to_end_with_stub_script(tmp_path):
    stub = (
        "/*!\n"
        " * @name test-source\n"
        " * @version 1.0.0\n"
        " * @author tester\n"
        " * @description node sandbox integration stub\n"
        " */\n"
        "lx.on(lx.EVENT_NAMES.request, ({ source, action, info }) => {\n"
        "  if (action !== 'musicUrl') return Promise.reject(new Error('unsupported action'))\n"
        "  return new Promise((resolve) => {\n"
        "    setTimeout(() => resolve('https://example.com/' + source + '/' + info.type + '.flac'), 5)\n"
        "  })\n"
        "})\n"
        "lx.send(lx.EVENT_NAMES.inited, {\n"
        "  status: true,\n"
        "  sources: { kw: { name: '酷我', actions: ['musicUrl'], qualitys: ['128k', '320k', 'flac'] } },\n"
        "})\n"
        "console.log('stub source booted')\n"
    )

    async def run():
        meta = sr.parse_script_meta(stub)
        rt = sr.UserSource(stub, meta, script_dir=str(tmp_path))
        try:
            await rt.start()
            assert rt.music_platforms() == ["kw"]
            assert rt.qualitys("kw") == ["128k", "320k", "flac"]
            url = await rt.music_url(
                {"songmid": "42", "name": "晴天", "singer": "周杰伦", "interval": "04:29"},
                "320k", platform="kw", timeout=10.0,
            )
            assert url == "https://example.com/kw/320k.flac"
        finally:
            await rt.stop()

    asyncio.run(run())


# ------------------------------------------------------------------ 孤儿 bridge 清扫（issue #29）


def _write_fake_proc(root, pid, cmdline_args, ppid, extra_pids):
    """构造最小 /proc 伪条目：cmdline（NUL 分隔）+ stat（ppid 在右括号后第 1 字段）。"""
    proc = root / str(pid)
    proc.mkdir(parents=True)
    (proc / "cmdline").write_bytes(
        b"\0".join(a.encode() for a in cmdline_args) + b"\0"
    )
    (proc / "stat").write_text(f"{pid} (node) S {ppid} ...")
    for extra in extra_pids:
        (root / str(extra)).mkdir(parents=True, exist_ok=True)


def test_reap_orphan_bridges_kills_only_path_matched_orphans(tmp_path, monkeypatch):
    """只清：引用本服务 bridge.js 路径且父进程已死的进程；父在/自子/异路径一律不动。"""
    import os as _os

    bridge = tmp_path / "srv" / "js" / "bridge.js"
    bridge.parent.mkdir(parents=True)
    bridge.write_text("//bridge", encoding="utf-8")
    other = tmp_path / "other" / "bridge.js"
    other.parent.mkdir(parents=True)
    other.write_text("//other", encoding="utf-8")

    proc = tmp_path / "proc"
    # 孤儿：引用目标路径且父进程不存在（pid 9999 不在 proc 里）→ 杀
    _write_fake_proc(proc, 100, ["node", str(bridge), "{}"], 9999, extra_pids=[])
    # 父进程尚在（pid 500 存在）→ 保守跳过
    _write_fake_proc(proc, 101, ["node", str(bridge), "{}"], 500, extra_pids=[500])
    # 托孤（ppid=1）→ 杀
    _write_fake_proc(proc, 102, ["node", str(bridge), "{}"], 1, extra_pids=[])
    # 引用其他部署路径 → 不动
    _write_fake_proc(proc, 103, ["node", str(other), "{}"], 1, extra_pids=[])
    # 非进程目录（数字外的名字）与非法 stat → 忽略不抛
    (proc / "self").mkdir()
    _write_fake_proc(proc, 104, ["node", str(bridge), "{}"], "x", extra_pids=[])

    killed = []
    monkeypatch.setattr(_os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(sr.os, "getpid", lambda: 4242)

    result = sr.reap_orphan_bridges(bridge_path=bridge, proc_root=proc)
    # /proc 目录迭代顺序随文件系统不同（CI runner 与本地不一致），杀掉的集合才是契约
    assert sorted(result) == [100, 102]
    assert sorted(killed) == [(100, 15), (102, 15)]


def test_reap_orphan_bridges_skips_own_children(tmp_path, monkeypatch):
    """ppid 指向本进程的孩子归 UserSource 生命周期管，绝不清扫。"""
    import os as _os

    bridge = tmp_path / "bridge.js"
    bridge.write_text("//b", encoding="utf-8")
    proc = tmp_path / "proc"
    _write_fake_proc(proc, 200, ["node", str(bridge)], 777, extra_pids=[])
    monkeypatch.setattr(_os, "kill", lambda pid, sig: (_ for _ in ()).throw(AssertionError("must not kill")))
    monkeypatch.setattr(sr.os, "getpid", lambda: 777)
    assert sr.reap_orphan_bridges(bridge_path=bridge, proc_root=proc) == []


# ------------------------------------------------- 结束整棵进程树（issue #61）

async def _started_runtime(tmp_path, fake_spawn):
    """拉起 UserSource 并喂 inited 事件，返回 (runtime, proc)。"""
    rt = _new_runtime(tmp_path)

    async def feeder():
        while not fake_spawn:
            await asyncio.sleep(0.001)
        fake_spawn[0].stdout.feed(_inited_line())

    feed_task = asyncio.create_task(feeder())
    await rt.start()
    await feed_task
    return rt, fake_spawn[0]

def test_stop_closes_stdin_and_ends_bridge(fake_spawn, tmp_path):
    """切源/试运行必须真正收掉 bridge：先关 stdin（EOF 自杀），进程确实结束。"""
    async def run():
        rt, proc = await _started_runtime(tmp_path, fake_spawn)
        await rt.stop()
        assert proc.stdin.closed is True
        assert proc.returncode is not None

    asyncio.run(run())


def test_stop_signals_bridge_process_group(fake_spawn, tmp_path, monkeypatch):
    """POSIX 下按进程组收树：nodejs_wheel 垫片不转发信号，只打 proc 会漏真 node。

    容器里 /usr/local/bin/node 是 Python 垫片，它 subprocess.run 再起真 node；
    垫片被 SIGTERM 打死后真 node 被托孤，继续按旧脚本内存服务（改了不生效）。
    """
    monkeypatch.setattr(sr, "_HAS_PROC_GROUPS", True)
    monkeypatch.setattr(sr.os, "getpgid", lambda pid: pid)  # start_new_session → pgid == pid
    group_signals: list[tuple[int, int]] = []
    monkeypatch.setattr(sr.os, "killpg", lambda pgid, sig: group_signals.append((pgid, sig)))

    async def run():
        rt, proc = await _started_runtime(tmp_path, fake_spawn)
        await rt.stop()
        return proc

    proc = asyncio.run(run())
    assert group_signals == [(proc.pid, signal.SIGTERM)]
    assert proc.signals == []          # 组内已覆盖，不再单发


def test_stop_falls_back_to_single_signal_without_own_group(fake_spawn, tmp_path, monkeypatch):
    """拿不到自属进程组（旧进程/Windows）时退回单进程信号，绝不 killpg 本进程组。"""
    monkeypatch.setattr(sr, "_HAS_PROC_GROUPS", True)
    monkeypatch.setattr(sr.os, "getpgid", lambda pid: 999)  # 与本进程同组，不可 killpg
    monkeypatch.setattr(
        sr.os, "killpg",
        lambda pgid, sig: (_ for _ in ()).throw(AssertionError("must not killpg foreign group")),
    )

    async def run():
        rt, proc = await _started_runtime(tmp_path, fake_spawn)
        await rt.stop()
        return proc

    proc = asyncio.run(run())
    assert proc.signals == [signal.SIGTERM]


def test_activate_reaps_orphans_before_starting(tmp_path, monkeypatch):
    """每次切源先清扫旧版本残留（父进程在的一律不动），再拉起新运行时。"""
    order: list[str] = []
    monkeypatch.setattr(
        sr, "reap_orphan_bridges", lambda *a, **k: order.append("reap") or []
    )

    class StubRuntime:
        def __init__(self, *a, **k):
            pass

        async def start(self):
            order.append("start")

        async def stop(self):
            pass

    monkeypatch.setattr(sr, "UserSource", StubRuntime)
    mgr = sr.SourceManager(state_dir=str(tmp_path))
    asyncio.run(mgr.activate("http://example.com/src.js", script=STUB_SCRIPT))
    assert order == ["reap", "start"]
