"""离线安装的 ARM 可行性测试（proxy/wheels 是离线模式唯一的依赖来源）。

背景：离线包安装时 ensure_proxy_deps.sh 先走 `pip install --no-index --find-links
proxy/wheels`。wheels 里若只有 x86_64 的二进制轮子，pip 会跳过不兼容轮子并报
"No matching distribution found for pydantic-core==2.46.5"，整个离线安装失败，
随后回退在线源——断网机器就卡死在这里。网友在 RK3399（aarch64 / Debian 12 /
python 3.11）上遇到的正是这个故障。

守住三件事：
1. 每个二进制依赖都必须同时提供 x86_64 与 aarch64 轮子；
2. 轮子的版本必须与 pydantic 锁定的 pydantic-core 精确版本一致（否则解析不上）；
3. 用 pip 的跨平台解析（--platform/--python-version/--only-binary）真实模拟
   aarch64 与 x86_64 上从这套 wheels 离线解析 requirements.txt 能成功。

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

TARGET_PY = "3.11"  # fnOS / Debian 12 宿主机 python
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


def test_pydantic_core_wheels_match_pydantic_pin():
    pin = _pydantic_core_pin()
    assert pin, "无法从 pydantic 的 METADATA 读出 pydantic-core 精确版本"
    for arch in WHEEL_PLATFORMS:
        got = [f.name for f in WHEELS.glob(f"pydantic_core-{pin}-*.whl") if arch in f.name]
        assert got, f"缺 pydantic_core {pin} 的 {arch} 轮子（pydantic 锁定 {pin}，低/高版本都解析不上）"


def _pip_can_resolve(platform_tag, target_dir):
    """跨平台离线解析：不下载、不安装，只让 pip 从 wheels 解出一份可装清单。"""
    cmd = [
        sys.executable, "-m", "pip", "install", "--dry-run",
        "--no-index", "--find-links", str(WHEELS),
        "--only-binary=:all:",
        "--platform", platform_tag,
        "--python-version", TARGET_PY,
        "--implementation", "cp",
        "--abi", f"cp{TARGET_PY.replace('.', '')}",
        "--target", str(target_dir),
        "-r", str(REQ),
    ]
    return subprocess.run(cmd, capture_output=True, text=True)


@pytest.mark.parametrize("arch", sorted(WHEEL_PLATFORMS))
def test_offline_resolution_succeeds_per_architecture(arch, tmp_path):
    probe = subprocess.run(
        [sys.executable, "-m", "pip", "--version"], capture_output=True, text=True)
    m = re.search(r"pip\s+(\d+)\.(\d+)", probe.stdout)
    if not m or (int(m.group(1)), int(m.group(2))) < (22, 2):
        pytest.skip("pip < 22.2 不支持 --dry-run 跨平台解析")

    p = _pip_can_resolve(WHEEL_PLATFORMS[arch], tmp_path)
    assert p.returncode == 0, (
        f"{arch} 上无法从内置 wheels 离线解析依赖（离线安装会退化为在线 pip）：\n"
        f"{(p.stdout + p.stderr).strip()[-1500:]}"
    )
    assert "pydantic_core" in p.stdout, f"{arch} 解析结果里没有 pydantic_core，检查 wheels 内容"


def test_ensure_proxy_deps_explains_platform_mismatch():
    text = ENSURE_DEPS.read_text(encoding="utf-8")
    assert "explain_wheels_mismatch()" in text, "缺少离线失败取证函数"
    assert re.search(r"内置 wheels 安装失败.*\n\s*explain_wheels_mismatch", text), (
        "离线安装失败时没有调用 explain_wheels_mismatch，现场只剩一句「安装失败」"
    )
    assert "uname -m" in text, "取证信息里应包含当前架构（uname -m）"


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
