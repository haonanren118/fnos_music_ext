"""榜单外挂元数据缓存（`chart_meta.json`）回归测试。

2.7.13~2.7.15 期间 `app.py` 在模块级使用 `json.load` / `json.dump`，却漏了顶层
`import json`——只有 `_lenient_json()` 内做了函数级 `import json as _json`，
作用域不外溢，救不了别处。

两处调用又都被 `try/except` 兜着：读失败静默、写失败只 warning，于是三个版本里
测试全绿，日志里躺着 `chart meta cache write failed: name 'json' is not defined`，
而榜单的曲目数/封面每次进页面都要重新向上游拉一遍（首屏慢、封面偶发缺失）。

所以这里除了行为测试，还补一条静态检查：模块级 `json` 必须真的被绑定。
只靠行为测试不够——它的失败形态是「什么都没发生」，很容易被当成正常。
"""
from __future__ import annotations

import json
import symtable
from pathlib import Path

from conftest import lxapp

HERE = Path(__file__).resolve().parent


def _reset(monkeypatch, tmp_path: Path) -> Path:
    """把缓存目录指到临时目录，并清掉进程内已加载状态。"""
    monkeypatch.setitem(lxapp.CONF, "data_dir", str(tmp_path))
    monkeypatch.setattr(lxapp, "_CHART_META_CACHE", {})
    monkeypatch.setattr(lxapp, "_CHART_META_LOADED", False)
    return tmp_path / "chart_meta.json"


def test_save_really_writes_file(monkeypatch, tmp_path):
    """修复前：json 未定义 → NameError 被 except 吞掉 → 文件永远不存在。"""
    path = _reset(monkeypatch, tmp_path)
    lxapp._CHART_META_CACHE["kw:1"] = {
        "total": 42,
        "cover_url": "https://img.test/1.jpg",
        "at": 1700000000.0,
    }

    lxapp._chart_meta_save()

    assert path.exists(), "chart_meta_save 没有落盘（json 未定义时会静默失败）"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["entries"]["kw:1"]["total"] == 42
    assert not path.with_suffix(".json.tmp").exists(), "临时文件应当被 os.replace 掉"


def test_save_then_load_roundtrip(monkeypatch, tmp_path):
    """写盘 → 模拟进程重启清空内存 → 读回，字段类型归一。"""
    _reset(monkeypatch, tmp_path)
    lxapp._CHART_META_CACHE["wy:19723756"] = {
        "total": "100",  # 故意给字符串，load 应归一成 int
        "cover_url": "https://img.test/b.jpg",
        "at": 1700000000,
    }
    lxapp._chart_meta_save()

    monkeypatch.setattr(lxapp, "_CHART_META_CACHE", {})
    monkeypatch.setattr(lxapp, "_CHART_META_LOADED", False)
    lxapp._chart_meta_load()

    record = lxapp._CHART_META_CACHE["wy:19723756"]
    assert record == {
        "total": 100,
        "cover_url": "https://img.test/b.jpg",
        "at": 1700000000.0,
    }


def test_load_tolerates_corrupt_file(monkeypatch, tmp_path):
    """缓存文件损坏不能让服务起不来，也不能污染内存缓存。"""
    path = _reset(monkeypatch, tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ this is not json", encoding="utf-8")

    lxapp._chart_meta_load()  # 不应抛

    assert lxapp._CHART_META_CACHE == {}


def test_json_is_bound_at_module_level():
    """静态检查：模块级用到的 json 必须来自顶层 import。"""
    src = (HERE / "app.py").read_text(encoding="utf-8")
    top = symtable.symtable(src, "app.py", "exec")
    names = {sym.get_name(): sym for sym in top.get_symbols()}

    # 注意 `import json` 在 symtable 里是 DEF_IMPORT 而非 DEF_LOCAL，
    # 所以判据是 is_imported()（或赋值），不能只看 is_assigned()。
    assert "json" in names and (names["json"].is_imported() or names["json"].is_assigned()), (
        "app.py 模块级使用了 json，但顶层没有 `import json`。"
        "`_lenient_json()` 里的 `import json as _json` 是函数局部绑定，救不了模块级。"
    )
