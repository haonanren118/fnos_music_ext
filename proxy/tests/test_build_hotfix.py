"""热更新包自动生成（tools/build_hotfix.py）的合同。

背景：热更新包一直是手工脚本产物，没人记得发就空 —— 2.7.13 / 2.7.14 连续两版
都没发，WebUI 的「在线更新」因此列表为空、按钮被禁用。改成流水线自动生成后，
这里把关键约定钉住：取哪些文件、白名单与网关同源、测试代码不进包、
包可重现、from_min 如实反映基准 tag。
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve()
_MOD = None


def _load():
    """tools/build_hotfix.py 不是包内模块，按路径加载（与其它用例同风格）。"""
    global _MOD
    if _MOD is None:
        spec = importlib.util.spec_from_file_location(
            "build_hotfix", _HERE.parents[2] / "tools" / "build_hotfix.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _MOD = mod
    return _MOD


def _gateway():
    spec = importlib.util.spec_from_file_location(
        "webui_gateway_for_hotfix", _HERE.parents[1] / "webui_gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- 纯函数部分

def test_whitelist_comes_from_gateway_not_a_copy():
    """打包白名单必须就是网关的白名单：两套各改各的，就会出现「打得进包但网关拒收」。"""
    builder = _load()
    gw = _gateway()
    allow, deny, suffix = builder.gateway_paths()
    assert allow == tuple(gw.HOTFIX_ALLOW_PREFIXES)
    assert deny == tuple(gw.HOTFIX_DENY_PARTS)
    assert suffix == tuple(gw.HOTFIX_ALLOW_SUFFIXES)


def test_classify_keeps_runtime_and_drops_tests_and_scripts():
    builder = _load()
    changed = [
        "lxmusic-service/source_runtime.py",       # 要
        "webui-service/static/app.js",             # 要
        "lxmusic-service/test_source_runtime.py",  # 测试，不参与运行
        "proxy/tests/test_install_edges.py",       # 测试，还会误把 restart 扩到 host
        "ensure_base_image.sh",                    # 白名单外（仓库根脚本）
        "CHANGELOG.md",                            # 白名单外
        "container/Dockerfile",                    # 白名单外
        "webui-service/sources-data/cache.json",   # 命中禁止项
    ]
    keep, outside, blocked = builder.classify(changed)
    assert keep == ["lxmusic-service/source_runtime.py", "webui-service/static/app.js"]
    assert set(outside) == {"ensure_base_image.sh", "CHANGELOG.md", "container/Dockerfile"}
    assert any("test_source_runtime.py" in b for b in blocked)
    assert any("sources-data" in b for b in blocked)


def test_restart_targets_follow_changed_service():
    builder = _load()
    assert builder.restart_targets(["lxmusic-service/source_runtime.py"]) == ["lxmusic"]
    # 顺序按输入（git diff 输出即字母序），这里只关心「谁被牵动」，故比集合
    assert set(builder.restart_targets(
        ["webui-service/static/app.js", "lxmusic-service/app.py"])) == {"lxmusic", "webui"}
    assert builder.restart_targets(["proxy/webui_gateway.py"]) == ["host"]


def test_package_manifest_matches_payload_and_is_reproducible():
    builder = _load()
    files = {
        "lxmusic-service/source_runtime.py": b"print('a')\n",
        "webui-service/static/app.js": b"var a = 1;\n",
    }
    tgz1, manifest, req = builder.make_package(files, "9.9.9", "9.0.0", ["lxmusic", "webui"])
    tgz2, _m2, _r2 = builder.make_package(files, "9.9.9", "9.0.0", ["lxmusic", "webui"])

    assert tgz1 == tgz2, "同样输入必须产出同样字节（固定 mtime）"
    assert manifest["from_min"] == "9.0.0"
    assert manifest["need_reload_browser"] is True      # 含 .js
    assert req["from_min"] == "9.0.0"
    assert [f["path"] for f in manifest["files"]] == [
        "/repo/lxmusic-service/source_runtime.py",
        "/repo/webui-service/static/app.js",
    ]

    import io
    with tarfile.open(fileobj=io.BytesIO(tgz1), mode="r:gz") as tf:
        names = sorted(tf.getnames())
        assert names == [
            "MANIFEST.json",
            "payload/lxmusic-service/source_runtime.py",
            "payload/webui-service/static/app.js",
        ]
        assert json.loads(tf.extractfile("MANIFEST.json").read()) == manifest
        for item in manifest["files"]:
            rel = item["path"][len("/repo/"):]
            assert tf.extractfile("payload/" + rel).read() == files[rel]


# ------------------------------------------------------- 真实仓库上的端到端

GIT = shutil.which("git")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.skipif(GIT is None, reason="需要 git 才能构造基准 tag")
def test_end_to_end_builds_only_runtime_changes(tmp_path, monkeypatch):
    builder = _load()
    repo = tmp_path / "repo"
    (repo / "lxmusic-service").mkdir(parents=True)
    (repo / "webui-service" / "static").mkdir(parents=True)
    (repo / "proxy" / "tests").mkdir(parents=True)
    (repo / "lxmusic-service" / "source_runtime.py").write_text("v1\n", encoding="utf-8")
    (repo / "webui-service" / "static" / "app.js").write_text("v1\n", encoding="utf-8")
    (repo / "proxy" / "tests" / "test_x.py").write_text("v1\n", encoding="utf-8")
    (repo / "README.md").write_text("v1\n", encoding="utf-8")
    (repo / "VERSION").write_text("9.9.10\n", encoding="utf-8")

    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "tag", "v9.9.9")

    # 基准之后：一个运行时改动、一个测试改动、一个白名单外改动
    (repo / "lxmusic-service" / "source_runtime.py").write_text("v2\n", encoding="utf-8")
    (repo / "proxy" / "tests" / "test_x.py").write_text("v2\n", encoding="utf-8")
    (repo / "README.md").write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")

    # 脚本按 REPO_ROOT 定位仓库，这里把它指向临时仓库
    monkeypatch.setattr(builder, "REPO_ROOT", repo)
    out = tmp_path / "dist"
    assert builder.main(["--from", "9.9.9", "--out", str(out)]) == 0

    tgz = out / "fnmusic-ext-9.9.10-hotfix.tar.gz"
    assert tgz.is_file()
    assert (out / "fnmusic-ext-9.9.10-hotfix.tar.gz.sha256").is_file()
    assert (out / "fnmusic-ext-9.9.10-hotfix.json").is_file()
    assert (out / "fnmusic-ext-9.9.10-hotfix.json.sha256").is_file()

    import io
    with tarfile.open(tgz, mode="r:gz") as tf:
        manifest = json.loads(tf.extractfile("MANIFEST.json").read())
        members = [n for n in tf.getnames() if n.startswith("payload/")]
    assert [m["path"] for m in manifest["files"]] == [
        "/repo/lxmusic-service/source_runtime.py"]
    assert members == ["payload/lxmusic-service/source_runtime.py"]
    assert manifest["from_min"] == "9.9.9"      # 与基准 tag 一致
    assert manifest["restart"] == ["lxmusic"]   # 只有 lxmusic 改了，不该牵动宿主
    assert manifest["need_reload_browser"] is False


@pytest.mark.skipif(GIT is None, reason="需要 git 才能构造基准 tag")
def test_end_to_end_produces_nothing_when_only_scripts_changed(tmp_path, monkeypatch, capsys):
    """改动全在白名单外时**不产包**（而不是产一个空包让前端列出个装不了的版本）。"""
    builder = _load()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "VERSION").write_text("9.9.10\n", encoding="utf-8")
    (repo / "install.sh").write_text("echo v1\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "tag", "v9.9.9")
    (repo / "install.sh").write_text("echo v2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change")

    monkeypatch.setattr(builder, "REPO_ROOT", repo)
    out = tmp_path / "dist"
    assert builder.main(["--from", "v9.9.9", "--out", str(out)]) == 0
    assert not out.exists() or not list(out.iterdir())
    assert "没有可热更新的文件" in capsys.readouterr().out
