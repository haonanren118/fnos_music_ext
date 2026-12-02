#!/usr/bin/env python3
"""从 git 历史自动产出热更新包（`fnmusic-ext-<ver>-hotfix.tar.gz` + `.json`）。

**为什么要有这个脚本**：热更新包此前一直是手工脚本的产物（`build_hotfix_27xx.py`），
没人记得发就空。而 WebUI 的「在线更新」下拉框只列**带 hotfix 资产**的版本，
列表一空按钮就被禁用、文案还写「已是最新」——2.7.13 与 2.7.14 都踩了这一下。
现在由发布流水线在打完 fpk 后自动跑本脚本：有可热更的文件就产包上传，
一个都没有就不产（前端会如实显示「该版本未提供热更新包」）。

**取哪些文件**：
    git diff --name-only <基准 tag> HEAD
再逐条过一遍路径白名单（前缀 / 后缀 / 禁名单，直接复用宿主网关的常量，
不复制一份，避免两边各改各的）。白名单之外的改动——镜像脚本、Dockerfile、
packaging/、container/——热更新改不了，脚本只把它们列出来提示，不进包。

**基准 tag 为什么是固定的 HOTFIX_FLOOR，而不是「上一个版本」**：
热更新只是把若干文件覆盖成目标版本的内容，它不重建镜像、也不跑迁移。
只有「从 floor 起的白名单文件与 HEAD 完全一致」，装完才真的等于 HEAD。
所以 floor 同时是包内 `from_min` 的承诺：网关会拒绝 `当前版本 < from_min` 的请求，
把它导向 fpk 安装，而不是装出一个半新半旧的混合体。

  什么时候抬 floor：某次发版改了白名单之外、又必须随之生效的东西
  （例如 `ensure_base_image.sh` 改了镜像替换逻辑、Dockerfile 改了依赖）。
  那些用户只能重装 fpk，于是把 floor 抬到该版本。

用法：
    python tools/build_hotfix.py                 # 产出到 dist/
    python tools/build_hotfix.py --from v2.7.13  # 指定基准 tag
    python tools/build_hotfix.py --dry-run       # 只看会带哪些文件
无文件可热更时退出码仍为 0（流水线据此判断要不要传资产），输出会明说「无文件」。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY = REPO_ROOT / "proxy" / "webui_gateway.py"

# 热更新包对哪些版本有效（写进 MANIFEST 的 from_min，网关会强制校验）。
# 抬到某版本 = 声明「该版本以下必须重装 fpk」。规则见文件头。
HOTFIX_FLOOR = "2.7.13"

# 改动落在哪个服务目录 → 需要重启谁。与网关注册的 HOTFIX_RESTART_TARGETS 同名。
RESTART_BY_PREFIX = (
    ("proxy/", ["host"]),
    ("webui-service/", ["webui"]),
    ("musicdl-service/", ["musicdl"]),
    ("musicbox-service/", ["musicbox"]),
    ("lxmusic-service/", ["lxmusic"]),
)

# 前端静态资源改了，浏览器必须刷新才看到新东西
BROWSER_SUFFIXES = (".js", ".css", ".html")

# 单个文件上限：网关 host-hotfix 请求体上限 8MB，扣掉 base64 膨胀与 JSON 开销
MAX_FILE_BYTES = 4 << 20

# 测试代码不进包：它们不参与运行，放进去只会白占体积，还会因为落在 proxy/ 下
# 把 restart 从 ['lxmusic'] 误扩成 ['host']（多重启一次宿主网关）。
TEST_DIR_PARTS = ("tests", "__tests__")
TEST_FILE_PREFIX = "test_"


def gateway_paths() -> "tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]":
    """复用网关的路径白名单，保证「能打进包」与「网关肯收」是同一套判据。"""
    spec = importlib.util.spec_from_file_location("_gw_for_hotfix", GATEWAY)
    if spec is None or spec.loader is None:      # pragma: no cover - 文件被删才会触发
        raise SystemExit(f"读不到网关模块：{GATEWAY}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.HOTFIX_ALLOW_PREFIXES, mod.HOTFIX_DENY_PARTS, mod.HOTFIX_ALLOW_SUFFIXES


def git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO_ROOT), *args],
        check=True, stdout=subprocess.PIPE, text=True,
    ).stdout


def read_version() -> str:
    return (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()


def resolve_base(explicit: "str | None") -> str:
    """基准 tag：显式指定 > HOTFIX_FLOOR。
    名字既可以是 `v2.7.13` 也可以是 `2.7.13`，统一按 tag 解析。"""
    raw = (explicit or HOTFIX_FLOOR).strip()
    for cand in (raw, f"v{raw.lstrip('vV')}"):
        if git("tag", "-l", cand).strip():
            return cand
    raise SystemExit(f"找不到基准 tag：{raw}（先 git fetch --tags）")


def classify(changed: "list[str]") -> "tuple[list[str], list[str], list[str]]":
    """把改动分成：可热更 / 白名单外（提示） / 命中拒绝项（提示）。

    判据与网关 `_hotfix_path_ok` 一致，只是这里拿容器路径（/repo/...）判断。
    测试文件额外剔掉：不参与运行，还会把 restart 误扩到宿主网关。
    """
    allow, deny, suffix = gateway_paths()
    keep: "list[str]" = []
    outside: "list[str]" = []
    blocked: "list[str]" = []
    for rel in changed:
        cp = "/repo/" + rel
        parts = Path(cp).parts
        if not any(cp.startswith(p) for p in allow):
            outside.append(rel)
            continue
        if Path(rel).name.startswith(TEST_FILE_PREFIX) or any(
                d in parts for d in TEST_DIR_PARTS):
            blocked.append(f"{rel}（测试代码，不进运行时包）")
            continue
        if not cp.endswith(suffix):
            blocked.append(f"{rel}（后缀不在 {', '.join(suffix)}）")
            continue
        hit = [d for d in deny if d in parts]
        if hit:
            blocked.append(f"{rel}（命中禁止项 {', '.join(hit)}）")
            continue
        keep.append(rel)
    return keep, outside, blocked


def restart_targets(files: "list[str]") -> "list[str]":
    out: "list[str]" = []
    for rel in files:
        for prefix, targets in RESTART_BY_PREFIX:
            if rel.startswith(prefix):
                for t in targets:
                    if t not in out:
                        out.append(t)
    return out


def make_package(files: "dict[str, bytes]", version: str, from_min: str,
                 restart: "list[str]") -> "tuple[bytes, dict, dict]":
    """产出 (tar.gz 字节, MANIFEST, 手动安装请求体)。

    tar 里所有条目 mtime 固定，同样的输入永远得到同样的字节 —— 这样可以
    用 sha256 比对「重跑一次是否产出同一份包」，也便于审计。
    """
    need_reload = any(rel.endswith(BROWSER_SUFFIXES) for rel in files)
    manifest = {
        "schema": 1,
        "version": version,
        "from_min": from_min,
        "requires_rebuild": False,
        "restart": restart,
        "need_reload_browser": need_reload,
        "files": [
            {"path": "/repo/" + rel,
             "sha256": hashlib.sha256(raw).hexdigest(),
             "size": len(raw)}
            for rel, raw in sorted(files.items())
        ],
    }

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=9) as tf:
        def add(name: str, data: bytes) -> None:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.mtime = 1735689600      # 固定 2025-01-01，保证可重现
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))

        add("MANIFEST.json",
            (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        for rel, raw in sorted(files.items()):
            add("payload/" + rel, raw)

    request = {
        "version": version,
        "from_min": from_min,
        "files": [
            {"path": "/repo/" + rel,
             "sha256": hashlib.sha256(raw).hexdigest(),
             "content_b64": base64.b64encode(raw).decode("ascii")}
            for rel, raw in sorted(files.items())
        ],
        "restart": restart,
    }
    return buf.getvalue(), manifest, request


def write_outputs(out_dir: Path, version: str, tgz: bytes, request: dict) -> "list[Path]":
    out_dir.mkdir(parents=True, exist_ok=True)
    written: "list[Path]" = []
    tar_path = out_dir / f"fnmusic-ext-{version}-hotfix.tar.gz"
    tar_path.write_bytes(tgz)
    written += [tar_path, _with_sha256(tar_path)]

    json_path = out_dir / f"fnmusic-ext-{version}-hotfix.json"
    json_path.write_text(json.dumps(request, ensure_ascii=False, separators=(",", ":")),
                         encoding="utf-8", newline="\n")
    written += [json_path, _with_sha256(json_path)]
    return written


def _with_sha256(path: Path) -> Path:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    side = path.with_name(path.name + ".sha256")
    side.write_text(f"{digest}  {path.name}\n", encoding="utf-8", newline="\n")
    return side


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description="自动生成热更新包")
    ap.add_argument("--from", dest="base", default=None,
                    help=f"基准 tag（默认 v{HOTFIX_FLOOR}）")
    ap.add_argument("--out", default="dist", help="产物目录（默认 dist/）")
    ap.add_argument("--version", default=None, help="目标版本（默认读 VERSION）")
    ap.add_argument("--dry-run", action="store_true", help="只列出会打进包的文件")
    args = ap.parse_args(argv)

    version = (args.version or read_version()).strip()
    base = resolve_base(args.base)
    from_min = base.lstrip("vV")

    changed = [p for p in git("diff", "--name-only", "--diff-filter=ACMR",
                              f"{base}", "HEAD").splitlines() if p.strip()]
    keep, outside, blocked = classify(changed)

    print(f"基准 {base} → HEAD，改动 {len(changed)} 个文件")
    if outside:
        print("  白名单外（热更新改不了，需重装 fpk）：")
        for rel in outside:
            print(f"    - {rel}")
    if blocked:
        print("  命中网关拒绝项（不进包）：")
        for rel in blocked:
            print(f"    - {rel}")

    if not keep:
        print("没有可热更新的文件：本次不产出热更新包。")
        return 0

    files: "dict[str, bytes]" = {}
    for rel in keep:
        raw = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", f"HEAD:{rel}"],
            check=True, stdout=subprocess.PIPE,
        ).stdout
        if len(raw) > MAX_FILE_BYTES:
            print(f"  跳过 {rel}：{len(raw)} B 超过单文件上限 {MAX_FILE_BYTES} B")
            continue
        files[rel] = raw

    if not files:
        print("可热更文件均超过体积上限：本次不产出热更新包。")
        return 0

    restart = restart_targets(list(files))
    tgz, manifest, request = make_package(files, version, from_min, restart)

    print(f"打进包 {len(files)} 个文件（from_min={from_min}，restart={restart}）：")
    for item in manifest["files"]:
        print(f"    {item['path']:<44} {item['size']:>8} B  {item['sha256'][:16]}")

    if args.dry_run:
        print("--dry-run：不写文件")
        return 0

    for path in write_outputs(Path(args.out), version, tgz, request):
        print(f"{path.stat().st_size:>9} B  {path}")
    print("need_reload_browser =", manifest["need_reload_browser"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
