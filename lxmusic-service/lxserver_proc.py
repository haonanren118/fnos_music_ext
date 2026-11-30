"""lxmusic-service/lxserver_proc.py
lxserver 子进程守护（#55 公共歌单发现层）。

背景（2026-11-30 反馈：管理页选「酷我」拉榜单报 `歌单加载失败：HTTP 500`，网易正常）：
镜像里一直装着 /srv/lxserver，但**从来没人拉起它** —— 2.7.5 的 supervisord.conf 与
entrypoint.sh 里有 `[program:lxserver]` 和「先起 lxserver 再起 lxmusic」，这两段在
「恢复自包含 COPY 版 Dockerfile」那次改动中被连带删掉了，于是：

- 公共歌单的洛雪侧（酷我/酷狗/QQ/咪咕）全部走 lxserver 8005，连不上就 500；
- 网易走 musicbox，不碰 lxserver，所以「用网易的可以」；
- 早年建过容器/镜像的老用户（lxserver 还在 supervisor 里跑着）一切正常 ——
  这就是「我这台可以、网友那台不行」的全部原因。

为什么由 lxmusic 自己管，而不是把 supervisord 段补回去：
1. `container/` 不在热更新白名单内（改它必须重建镜像），补回去只能救全新安装，
   已经装了 2.7.9 的网友仍然要重装 fpk 才能好；这里改的是 lxmusic-service，热更新即可生效；
2. lxmusic 是 lxserver 唯一的消费方，进程生死跟着它走最直接：lxmusic 被 stop 时
   进程组一起收（supervisord 的 stopasgroup/killasgroup 已覆盖子进程）。

若容器里已有 supervisor 版的 lxserver 在跑（老镜像），is_alive() 会认出来，不会重复拉起。
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil

logger = logging.getLogger("fnmusic.lxserver.proc")

DEFAULT_HOME = "/srv/lxserver"
DEFAULT_DATA_DIR = "/data/lxserver"
DEFAULT_BIND_IP = "127.0.0.1"
DEFAULT_PORT = "8005"
# 容器里 lxserver 起来到 /api/status 可用实测 1~3s；留足余量给 ARM 首次启动。
_STARTUP_WAIT_S = 15.0
_POLL_INTERVAL_S = 10.0
_RETRY_BACKOFF_S = 30.0


def config_text(bind_ip: str = DEFAULT_BIND_IP, port: str | int = DEFAULT_PORT) -> str:
    """lxserver 初始配置。

    ⚠️ 必须把 bindIP 钉在回环上：lxserver 只认 PORT 环境变量，BIND_IP 在它的代码里
    是注释掉的，缺配置时 zip 自带的 config.js 是 0.0.0.0:9527，会被复制进数据目录。
    """
    return (
        "module.exports = {\n"
        '  serverName: "fnmusic-lxserver",\n'
        f'  bindIP: "{bind_ip}",\n'
        f"  port: {int(port)},\n"
        '  "player.enableAuth": false,\n'
        '  "subsonic.enable": false,\n'
        '  "webdav.enable": false\n'
        "};\n"
    )


class LxServerProcess:
    """按需拉起并看护 lxserver（node index.js），不依赖 supervisor 段。"""

    def __init__(
        self,
        client,
        home: str = "",
        data_dir: str = "",
        bind_ip: str = "",
        port: str = "",
        poll_interval: float = _POLL_INTERVAL_S,
        retry_backoff: float = _RETRY_BACKOFF_S,
    ):
        self.client = client
        self.home = (home or os.environ.get("LXSERVER_HOME") or DEFAULT_HOME).rstrip("/")
        self.data_dir = (data_dir or os.environ.get("DATA_PATH") or DEFAULT_DATA_DIR).rstrip("/")
        self.bind_ip = bind_ip or os.environ.get("BIND_IP") or DEFAULT_BIND_IP
        self.port = str(port or os.environ.get("PORT") or DEFAULT_PORT)
        self.entry = os.path.join(self.home, "index.js")
        self.poll_interval = poll_interval
        self.retry_backoff = retry_backoff
        self._proc: "asyncio.subprocess.Process | None" = None
        self._reader: "asyncio.Task | None" = None
        self._next_try = 0.0
        self._missing_logged = False
        self._fail_count = 0
        self._spawned_by_us = False

    # ------------------------------------------------------------------ 状态 --
    def describe(self) -> dict:
        proc = self._proc
        return {
            "managed": self._spawned_by_us,
            "pid": proc.pid if proc is not None and proc.returncode is None else 0,
            "home": self.home,
            "entry_exists": os.path.isfile(self.entry),
            "data_dir": self.data_dir,
            "fails": self._fail_count,
        }

    async def _external_alive(self) -> bool:
        try:
            return bool(await self.client.is_alive())
        except Exception:  # noqa: BLE001  # 探活失败按「没起」处理，别把守护线程打挂
            return False

    # -------------------------------------------------------------- 配置文件 --
    def config_path(self) -> str:
        return os.environ.get("CONFIG_PATH") or os.path.join(self.data_dir, "config.js")

    def write_config(self) -> str:
        """数据目录缺 config.js 时写入回环配置；已存在则不动（保留用户改过的项）。"""
        path = self.config_path()
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(config_text(self.bind_ip, self.port))
                logger.info("lxserver 初始配置已写入 %s", path)
        except OSError as exc:
            logger.warning("lxserver 配置写入失败（沿用 lxserver 自带默认值）: %s", exc)
        return path

    # ------------------------------------------------------------------ 启动 --
    def _child_env(self, cfg_path: str) -> dict:
        env = os.environ.copy()
        env.update({
            "DATA_PATH": self.data_dir,
            "CONFIG_PATH": cfg_path,
            "PORT": self.port,
            "BIND_IP": self.bind_ip,
        })
        return env

    async def _pump(self, proc: asyncio.subprocess.Process) -> None:
        """把子进程输出转进日志，避免 stdout 管道写满后子进程被阻塞。"""
        assert proc.stdout is not None
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                logger.info("lxserver| %s", line.decode("utf-8", "replace").rstrip())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass

    async def spawn(self) -> bool:
        if not os.path.isfile(self.entry):
            if not self._missing_logged:
                self._missing_logged = True
                logger.info(
                    "未找到 %s，跳过 lxserver 自启（宿主模式/精简镜像下公共歌单发现不可用）",
                    self.entry,
                )
            return False
        node = shutil.which("node") or "/usr/bin/node"
        cfg_path = self.write_config()
        try:
            proc = await asyncio.create_subprocess_exec(
                node, "index.js",
                cwd=self.home,
                env=self._child_env(cfg_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("lxserver 启动失败: %s", exc)
            return False
        self._proc = proc
        self._spawned_by_us = True
        self._reader = asyncio.create_task(self._pump(proc))
        # 等它真的应答（子进程 fork 成功≠端口就绪），超时也不算失败：
        # 进程还在就继续等，真退出了才交给下一轮重试。
        deadline = asyncio.get_running_loop().time() + _STARTUP_WAIT_S
        while asyncio.get_running_loop().time() < deadline:
            if await self._external_alive():
                logger.info("lxserver 已就绪（pid %s）", proc.pid)
                return True
            if proc.returncode is not None:
                logger.warning("lxserver 进程退出（code %s），%ss 后重试", proc.returncode, int(self.retry_backoff))
                return False
            await asyncio.sleep(0.5)
        logger.warning("lxserver 启动 %ss 内未应答，继续等待", int(_STARTUP_WAIT_S))
        return True

    async def ensure(self) -> bool:
        """保证 lxserver 在线：已有实例（含 supervisor 拉起的）直接复用。"""
        if await self._external_alive():
            return True
        proc = self._proc
        if proc is not None and proc.returncode is None:
            return True  # 自己拉起的还活着，只是还没应答
        if asyncio.get_running_loop().time() < self._next_try:
            return False
        ok = await self.spawn()
        if not ok:
            self._fail_count += 1
            self._next_try = asyncio.get_running_loop().time() + self.retry_backoff
        else:
            self._fail_count = 0
        return ok

    async def run(self) -> None:
        """常驻看护：启动时补拉，之后按 poll_interval 巡检（崩溃自愈）。"""
        while True:
            try:
                await self.ensure()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("lxserver 看护异常: %s", exc)
            await asyncio.sleep(self.poll_interval)

    async def stop(self) -> None:
        """只收拾自己拉起的进程；supervisor 版由 supervisor 自己管。"""
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
        proc = self._proc
        self._proc = None
        if proc is None or proc.returncode is not None:
            return
        try:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
        except ProcessLookupError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("lxserver 停止异常: %s", exc)
