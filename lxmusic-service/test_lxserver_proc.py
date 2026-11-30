"""lxserver_proc 回归测试（不依赖 node/容器，只验配置与「已有实例不重复拉起」）。

背景：公共歌单洛雪侧（酷我/酷狗/QQ/咪咕）全靠 lxserver 8005，镜像里没人拉起它时
管理页直接 `歌单加载失败：HTTP 500`。这组用例守住三件事：
1. 初始配置必须钉在回环（lxserver 的 BIND_IP 环境变量实际不生效）；
2. 已有实例（老镜像的 supervisor 版）不再重复 fork；
3. 拉起失败要退避，不能每轮巡检都 fork 一次。
"""
import asyncio

from lxserver_proc import LxServerProcess, config_text


class _Client:
    def __init__(self, alive=True):
        self.alive = alive
        self.calls = 0

    async def is_alive(self):
        self.calls += 1
        return self.alive


def _proc(tmp_path, alive=False, **kwargs):
    return LxServerProcess(
        _Client(alive), home=str(tmp_path), data_dir=str(tmp_path / "data"), **kwargs
    )


def test_config_text_binds_loopback():
    text = config_text()
    assert 'bindIP: "127.0.0.1"' in text
    assert "port: 8005" in text


def test_config_text_follows_overrides():
    text = config_text("0.0.0.0", "8123")
    assert 'bindIP: "0.0.0.0"' in text
    assert "port: 8123" in text


def test_write_config_creates_file(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    proc = _proc(tmp_path)
    path = proc.write_config()
    assert path.endswith("config.js")
    with open(path, encoding="utf-8") as handle:
        assert 'bindIP: "127.0.0.1"' in handle.read()


def test_write_config_keeps_existing(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.js").write_text("module.exports = { port: 9999 };", encoding="utf-8")
    proc = LxServerProcess(_Client(False), home=str(tmp_path), data_dir=str(data))
    proc.write_config()
    assert "9999" in (data / "config.js").read_text(encoding="utf-8")


def test_ensure_reuses_external_instance(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    proc = _proc(tmp_path, alive=True)
    spawned = []

    async def fake_spawn():
        spawned.append(1)
        return True

    proc.spawn = fake_spawn
    assert asyncio.run(proc.ensure()) is True
    assert not spawned, "已有实例在跑时不得重复拉起 lxserver"


def test_ensure_backs_off_after_failure(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFIG_PATH", raising=False)
    proc = _proc(tmp_path, retry_backoff=60.0)
    calls = []

    async def fake_spawn():
        calls.append(1)
        return False

    proc.spawn = fake_spawn

    async def scenario():
        return await proc.ensure(), await proc.ensure()

    assert asyncio.run(scenario()) == (False, False)
    assert len(calls) == 1, "退避期内不应重复 fork"


def test_spawn_without_entry_is_noop(tmp_path):
    proc = LxServerProcess(_Client(False), home=str(tmp_path / "missing"), data_dir=str(tmp_path / "data"))
    assert asyncio.run(proc.spawn()) is False
