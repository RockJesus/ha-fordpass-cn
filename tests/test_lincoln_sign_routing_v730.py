"""v7.3.0: 品牌签名密钥分流（issue #2「App 里有车、集成报无车」）。

实测矩阵要求业务接口使用**条目品牌**的身份签名：
签名身份与加密数据不同品牌时车辆列表返回 200 但为空；同品牌时列表正常。
本组的约束：

1. 附加包提供 ``LINCOLN_SECRET_KEY / LINCOLN_PAYLOAD_KEY`` 时，林肯快照
   的 ``SECRET_KEY / PAYLOAD_KEY`` 必须换成林肯值，签名随之变化；
2. 附加包没提供这些键时，林肯快照必须**保留主包默认值**（不抛错、不置空）；
3. 福特品牌的快照不受附加包影响（与 v7.1.1 行为一致）；
4. 诊断函数只报来源，不返回任何密钥值。
"""
from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "custom_components" / "fordpass_cn"


def _need(name: str, **attrs: object) -> types.ModuleType:
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        mod.__path__ = []  # type: ignore[attr-defined]
        sys.modules[name] = mod
    for key, val in attrs.items():
        if not hasattr(mod, key):
            setattr(mod, key, val)
    return mod


def _bootstrap() -> None:
    _need("aiohttp", ClientTimeout=type("ClientTimeout", (), {}),
          ClientSession=type("ClientSession", (), {}))
    ha = _need("homeassistant")
    ha.__path__ = []  # type: ignore[attr-defined]
    _need("homeassistant.core", HomeAssistant=object)
    helpers = _need("homeassistant.helpers")
    helpers.__path__ = []  # type: ignore[attr-defined]
    _need("homeassistant.helpers.aiohttp_client",
          async_get_clientsession=lambda *a, **k: None)


def _load(name: str) -> types.ModuleType:
    pkg_name = "fpsr"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(SRC)]  # type: ignore[attr-defined]
        sys.modules[pkg_name] = pkg
    return importlib.import_module(f"{pkg_name}.{name}")


_bootstrap()
api_mod = _load("api")
app_constants = _load("app_constants")
wbsk = _load("wbsk")
const_mod = _load("const")
BRAND_FORD, BRAND_LINCOLN = const_mod.BRAND_FORD, const_mod.BRAND_LINCOLN

MAIN_SK = "MAINSK01"
MAIN_PK = "MAINPK01"
LINCOLN_SK = "LINCSK01"
LINCOLN_PK = "LINCPK01"


@pytest.fixture()
def data_dir(tmp_path):
    old = wbsk.data_dir()
    wbsk.set_data_dir(str(tmp_path))
    try:
        yield tmp_path
    finally:
        wbsk.set_data_dir(old)


def _write(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _load_main(dirpath: Path) -> None:
    _write(dirpath / app_constants.APP_CONSTANTS_FILE, {
        "SECRET_KEY": MAIN_SK,
        "PAYLOAD_KEY": MAIN_PK,
        "APP_VERSION": "6.16.0",
    })
    assert app_constants.load_from(str(dirpath)) is True


def _load_pack(dirpath: Path, payload: dict) -> None:
    _write(dirpath / app_constants.LINCOLN_CONSTANTS_FILE, payload)
    assert app_constants.load_lincoln_from(str(dirpath)) is True


# ----------------------------------------------------------------------
# 1) 附加包提供品牌密钥 → 林肯快照换钥、福特快照不变
# ----------------------------------------------------------------------
def test_lincoln_snapshot_swaps_secret_key(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_SECRET_KEY": LINCOLN_SK,
                          "LINCOLN_PAYLOAD_KEY": LINCOLN_PK})
    ford = app_constants.snapshot(BRAND_FORD)
    linc = app_constants.snapshot(BRAND_LINCOLN)
    assert ford["SECRET_KEY"] == MAIN_SK
    assert ford["PAYLOAD_KEY"] == MAIN_PK
    assert linc["SECRET_KEY"] == LINCOLN_SK
    assert linc["PAYLOAD_KEY"] == LINCOLN_PK
    # 别名键本身不占用主键位置，主键名仍然可读
    assert app_constants.sign_key_source(BRAND_LINCOLN) == "lincoln_pack"
    assert app_constants.payload_key_source(BRAND_LINCOLN) == "lincoln_pack"
    assert app_constants.brand_key_names() == (
        "LINCOLN_PAYLOAD_KEY", "LINCOLN_SECRET_KEY",
    )


# ----------------------------------------------------------------------
# 2) 附加包没给品牌密钥 → 保留主包默认值，不抛错
# ----------------------------------------------------------------------
def test_lincoln_snapshot_keeps_default_without_keys(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_APP_VERSION": "5.8.0"})
    linc = app_constants.snapshot(BRAND_LINCOLN)
    # v7.3.2: 附加包没给签名密钥时用内置实测密钥，不再回落福特密钥
    assert linc["SECRET_KEY"] == app_constants.LINCOLN_SECRET_KEY_BUILTIN
    # 载荷密钥两品牌共用，缺失时沿用主包值即可
    assert linc["PAYLOAD_KEY"] == MAIN_PK
    # v7.3.1: 低于 6.8.0 的附加包版本号会被抬到实测公共版本，见 v731 测试组
    assert linc["LINCOLN_APP_VERSION"] == "6.8.0"
    assert app_constants.sign_key_source(BRAND_LINCOLN) == "builtin"
    assert app_constants.payload_key_source(BRAND_LINCOLN) == "default"
    assert app_constants.brand_key_names() == ()


def test_blank_alias_value_ignored(data_dir):
    """空字符串别名视为"没提供"，改用内置密钥（不得置空，也不回落福特值）。"""
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_SECRET_KEY": ""})
    linc = app_constants.snapshot(BRAND_LINCOLN)
    assert linc["SECRET_KEY"] == app_constants.LINCOLN_SECRET_KEY_BUILTIN
    assert app_constants.sign_key_source(BRAND_LINCOLN) == "builtin"


# ----------------------------------------------------------------------
# 3) 快照换钥后签名结果必须变化（证明分流真的作用到 compute_sign）
# ----------------------------------------------------------------------
def test_signature_differs_per_brand(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_SECRET_KEY": LINCOLN_SK,
                          "LINCOLN_PAYLOAD_KEY": LINCOLN_PK})
    params = {"timestamp": 1798515581470, "appKey": "fordpass",
              "clientType": "FP", "appVersion": "6.16.0"}
    ford = app_constants.snapshot(BRAND_FORD)
    linc = app_constants.snapshot(BRAND_LINCOLN)
    sign_ford = api_mod.compute_sign(
        dict(params), ford["SECRET_KEY"], ford["PAYLOAD_KEY"])
    sign_linc = api_mod.compute_sign(
        dict(params), linc["SECRET_KEY"], linc["PAYLOAD_KEY"])
    assert sign_ford != sign_linc
    # 同一份快照重复签名必须稳定（签名是纯函数）
    assert sign_linc == api_mod.compute_sign(
        dict(params), linc["SECRET_KEY"], linc["PAYLOAD_KEY"])


# ----------------------------------------------------------------------
# 4) 诊断只报来源，不泄露密钥值
# ----------------------------------------------------------------------
def test_sources_never_expose_secret_values(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_SECRET_KEY": LINCOLN_SK})
    for brand in (BRAND_FORD, BRAND_LINCOLN):
        src = app_constants.sign_key_source(brand)
        assert src in ("default", "lincoln_pack", "builtin")
        assert LINCOLN_SK not in src and MAIN_SK not in src
    names = app_constants.brand_key_names()
    assert all(n.startswith("LINCOLN_") for n in names)
    assert LINCOLN_SK not in names
