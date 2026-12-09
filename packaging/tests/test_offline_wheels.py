"""离线安装的 ARM 可行性测试（proxy/wheels 是离线模式唯一的依赖来源）。

背景：离线包安装时 ensure_proxy_deps.sh 先走 `pip install --no-index --find-links
proxy/wheels`。wheels 里若缺少当前平台的二进制轮子，pip 会跳过不兼容轮子并报
"No matching distribution found for pydantic-core==2.46.5"，整个离线安装失败，
随后回退在线源——网友的机器完全不能访问外网，就卡死在这里。实测现场：RK3399
（aarch64 / Debian 12 / python 3.11）。

守住的四件事：
1. 每个二进制依赖都必须同时提供 x86_64 与 aarch64 轮子；
2. 轮子版本必须与 pydantic 锁定的 pydantic-core 精确版本一致（否则解析不上）；
3. pydantic_core 必须覆盖宿主机常见 python ABI（cp311 / cp312 / cp313）——网友
   机器型号与系统版本不可预期，只给 cp311 时 python 3.12/3.13 的机器断网必然装不上；
4. 用 pip 的跨平台解析（--platform/--python-version/--only-binary）真实模拟
   3 个 python 版本 × 2 个架构 从这套 wheels 离线解析 requirements.txt 能成功；
5. 断网时必须快速失败（先探测在线源，不通就直接报错），不能空转 8 分钟。

另外验证 health_tries 的等待窗口换算（FNMUSIC_HEALTH_TIMEOUT 覆盖语义）。
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WHEELS = REPO_ROOT / "proxy" / "wheels"
REQ = REPO_ROOT / "proxy" / "requirements.txt"
INSTALL_COMMON = REPO_ROOT / "proxy" / "install_common.sh"
ENSURE_DEPS = REPO_ROOT / "ensure_proxy_deps.sh"
BASH = shutil.which("bash")

TARGET_PYS = ("3.11", "3.12", "3.13")  # Debian 12 / 未来 fnOS / 新版发行版
WHEEL_PLATFORMS = {
    "x86_64": "manylinux2014_x86_64",
    "aarch64": "manylinux2014_aarch64",
}


def _binary_wheels():
    """{归一化包名: [wheel 文件名]}，只取带平台 tag 的二进制轮子。"""
    out = {}
    for f in sorted(WHEELS.glob("*.whl")):
        parts = f.name[: -len(".whl")].split("-")
        if len(parts) < 5 or parts[-1] == "any":
            continue
        out.setdefault(parts[0].lower().replace("_", "-"), []).append(f.name)
    return out


def test_binary_wheels_cover_both_architectures():
    missing = {}
    for name, files in _binary_wheels().items():
        joined = " ".join(files)
        if "x86_64" not in joined or "aarch64" not in joined:
            missing[name] = files
    assert not missing, (
        "以下二进制依赖缺少某一架构的轮子，该平台离线安装必然失败：\n"
        + "\n".join(f"  {k}: {v}" for k, v in missing.items())
    )
    assert "pydantic-core" in _binary_wheels(), "wheels 里没有 pydantic_core（离线必然失败）"


def _pydantic_core_pin():
    pyd = sorted(WHEELS.glob("pydantic-*.whl"))
    assert pyd, "wheels 里没有 pydantic"
    with zipfile.ZipFile(pyd[0]) as z:
        meta = next(n for n in z.namelist() if n.endswith(".dist-info/METADATA"))
        for line in z.read(meta).decode("utf-8", "replace").splitlines():
            m = re.match(r"Requires-Dist:\s*pydantic-core\s*==\s*([0-9][\w.]*)", line, re.I)
            if m:
                return m.group(1)
    return None


@pytest.mark.parametrize("pyver", TARGET_PYS)
@pytest.mark.parametrize("arch", sorted(WHEEL_PLATFORMS))
def test_pydantic_core_wheels_match_pydantic_pin(pyver, arch):
    """版本必须等于 pydantic 的锁定值，且每个 python ABI × 架构都要有。"""
    pin = _pydantic_core_pin()
    assert pin, "无法从 pydantic 的 METADATA 读出 pydantic-core 精确版本"
    cp = "cp" + pyver.replace(".", "")
    got = [f.name for f in WHEELS.glob(f"pydantic_core-{pin}-{cp}-{cp}-*{arch}*.whl")]
    assert got, (
        f"缺 pydantic_core {pin} 的 {cp}/{arch} 轮子：该组合的机器断网必然装不上"
        f"（pydantic 锁定 {pin}，其他版本解析不上）"
    )


def _pip_can_resolve(platform_tag, pyver, target_dir):
    """跨平台离线解析：不下载、不安装，只让 pip 从 wheels 解出一份可装清单。"""
    cp = "cp" + pyver.replace(".", "")
    cmd = [
        sys.executable, "-m", "pip", "install", "--dry-run",
        "--no-index", "--find-links", str(WHEELS),
        "--only-binary=:all:",
        "--platform", platform_tag,
        "--python-version", pyver,
        "--implementation", "cp",
        "--abi", cp,
        "--target", str(target_dir),
        "-r", str(REQ),
    ]
    return subprocess.run(cmd, capture_output=True, text=True)


@pytest.mark.parametrize("pyver", TARGET_PYS)
@pytest.mark.parametrize("arch", sorted(WHEEL_PLATFORMS))
def test_offline_resolution_succeeds_per_arch_and_python(arch, pyver, tmp_path):
    probe = subprocess.run(
        [sys.executable, "-m", "pip", "--version"], capture_output=True, text=True)
    m = re.search(r"pip\s+(\d+)\.(\d+)", probe.stdout)
    if not m or (int(m.group(1)), int(m.group(2))) < (22, 2):
        pytest.skip("pip < 22.2 不支持 --dry-run 跨平台解析")

    p = _pip_can_resolve(WHEEL_PLATFORMS[arch], pyver, tmp_path)
    assert p.returncode == 0, (
        f"{arch} + python {pyver} 无法从内置 wheels 离线解析依赖"
        f"（断网机器会装不上）：\n{(p.stdout + p.stderr).strip()[-1500:]}"
    )
    assert "pydantic_core" in p.stdout, f"{arch}/{pyver} 解析结果里没有 pydantic_core"


def test_ensure_proxy_deps_explains_platform_mismatch():
    text = ENSURE_DEPS.read_text(encoding="utf-8")
    assert "explain_wheels_mismatch()" in text, "缺少离线失败取证函数"
    assert re.search(r"内置 wheels 安装失败.*\n\s*explain_wheels_mismatch", text), (
        "离线安装失败时没有调用 explain_wheels_mismatch，现场只剩一句「安装失败」"
    )
    assert "uname -m" in text, "取证信息里应包含当前架构（uname -m）"


def test_ensure_proxy_deps_fails_fast_without_network():
    """断网机器不能在 4 个源 × 2 次 × 30s 的回退链上白等约 8 分钟。"""
    text = ENSURE_DEPS.read_text(encoding="utf-8")
    assert "probe_pip_reachable()" in text, "缺少在线源连通性探测"
    body = text.split("内置 wheels 安装失败", 1)[1]
    assert "probe_pip_reachable" in body.split("for idx in ${candidates}")[0], (
        "回退在线源之前必须先探测网络；否则断网机器空转数分钟后才报错"
    )
    assert re.search(r"当前网络不可用.*\n(?:\s*log_err.*\n)*?\s*exit 1", body), (
        "网络不可达时应直接 exit 1 给出结论"
    )


@pytest.mark.skipif(BASH is None or shutil.which("curl") is None, reason="需要 bash + curl")
def test_probe_pip_reachable_treats_dead_index_as_down():
    """curl 失败时 -w 自己会输出 "000"；若叠加 `|| echo 000` 会得到 "000\\n000"，
    被 `!= "000"` 判为「可达」，断网机器于是继续空转 4 个源的退链（真实踩过的 bug）。"""
    script = f"""
set -euo pipefail
eval "$(sed -n '/^probe_pip_reachable()/,/^}}/p' {shlex.quote(str(ENSURE_DEPS))})"
PIP_INDEX="http://127.0.0.1:9/simple"
if probe_pip_reachable; then echo UP; else echo DOWN; fi
"""
    p = subprocess.run([BASH, "-c", script], capture_output=True, text=True)
    assert p.stdout.strip() == "DOWN", (
        f"探测不可达的 index 却判为可用（断网仍会空转回退链）: "
        f"out={p.stdout!r} err={p.stderr!r}"
    )


def test_diagnose_covers_container_state_and_ports():
    text = INSTALL_COMMON.read_text(encoding="utf-8")
    body = text.split("diagnose_sources_container() {", 1)[1].split("\n}", 1)[0]
    assert "ps -a" in body, "healthz 超时诊断缺 docker ps -a（区分容器没起来 / 进程起不来）"
    assert "ss -lntp" in body, "healthz 超时诊断缺宿主端口监听"
    assert "supervisorctl" in body and "logs --tail" in body


def _health_tries(seconds, override=None):
    env = {k: v for k, v in os.environ.items() if k != "FNMUSIC_HEALTH_TIMEOUT"}
    if override is not None:
        env["FNMUSIC_HEALTH_TIMEOUT"] = override
    script = f'set -euo pipefail\nsource {shlex.quote(str(INSTALL_COMMON))}\nhealth_tries {seconds}\n'
    p = subprocess.run([BASH, "-c", script], capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


@pytest.mark.skipif(BASH is None, reason="需要 bash")
@pytest.mark.parametrize("seconds,expected", [(60, 30), (90, 45), (1, 1)])
def test_health_tries_defaults_unchanged(seconds, expected):
    assert _health_tries(seconds) == str(expected)


@pytest.mark.skipif(BASH is None, reason="需要 bash")
@pytest.mark.parametrize("override,expected", [("300", "150"), ("61", "31")])
def test_health_tries_env_override(override, expected):
    assert _health_tries(60, override) == expected


@pytest.mark.skipif(BASH is None, reason="需要 bash")
@pytest.mark.parametrize("override", ["", "0", "abc", "-5"])
def test_health_tries_ignores_invalid_override(override):
    assert _health_tries(60, override) == "30", f"非法值 {override!r} 应回落到默认窗口"
