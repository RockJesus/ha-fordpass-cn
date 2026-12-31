"""v7.3.1: 林肯应用标识校准 + 按路径分流签名身份（issue #2 二次反馈）。

反馈实证（2026-12-30）：
- 林肯 App 6.8.0 业务请求统一 ``application-id=D14B573E-…``、``clienttype=LW``、
  ``appversion=6.8.0``；数据包旧值（5EE5E683…）与福特值（46409D04…）都会
  让 vehicle-status 返回 401/600；
- ``third-party-token`` 用林肯密钥验算 MATCH、用福特密钥 DIFF；
- 登录/换令牌一族仍只认福特身份。

本组约束：数据包旧值被公共值替换、clienttype/appversion 不低于 6.8.0、
签名身份按路径分流、诊断只报来源不报密钥。
"""
from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "custom_components" / "fordpass_cn"

CANON_APP_ID = "D14B573E-4C11-404B-89AD-DC1EF8C34C28"
STALE_APP_ID = "5EE5E683-1B71-4D6B-BAA8-F344D6672796"
FORD_APP_ID = "46409D04-BD1B-40C6-9D51-13A52666E9F9"
MAIN_SK = "MAINSK01"
MAIN_PK = "MAINPK01"
LINCOLN_SK = "LINCSK01"
LINCOLN_PK = "LINCPK01"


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
    pkg_name = "fpaid"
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
PATH_THIRD_PARTY_TOKEN = const_mod.PATH_THIRD_PARTY_TOKEN
PATH_PASSCODE_LOGIN = const_mod.PATH_PASSCODE_LOGIN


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
        "APPLICATION_ID": FORD_APP_ID,
        "CLIENT_TYPE": "FP",
        "APP_VERSION": "6.16.0",
    })
    assert app_constants.load_from(str(dirpath)) is True


def _load_pack(dirpath: Path, payload: dict) -> None:
    _write(dirpath / app_constants.LINCOLN_CONSTANTS_FILE, payload)
    assert app_constants.load_lincoln_from(str(dirpath)) is True


# ----------------------------------------------------------------------
# 1) 数据包旧应用标识 → 快照改用公共值，福特快照不受影响
# ----------------------------------------------------------------------
def test_stale_application_id_replaced_by_canonical(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_APPLICATION_ID": STALE_APP_ID})
    linc = app_constants.snapshot(BRAND_LINCOLN)
    ford = app_constants.snapshot(BRAND_FORD)
    assert linc["APPLICATION_ID"] == CANON_APP_ID
    assert ford["APPLICATION_ID"] == FORD_APP_ID
    assert app_constants.application_id_source(BRAND_LINCOLN) == "canonical"


# ----------------------------------------------------------------------
# 2) 缺失应用标识 → 同样落公共值；clienttype/appversion 补到 6.8.0
# ----------------------------------------------------------------------
def test_missing_identity_falls_back_to_canonical(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_APP_VERSION": "5.8.0"})
    linc = app_constants.snapshot(BRAND_LINCOLN)
    assert linc["APPLICATION_ID"] == CANON_APP_ID
    assert linc["LINCOLN_CLIENT_TYPE"] == "LW"
    assert linc["LINCOLN_APP_VERSION"] == "6.8.0"


# ----------------------------------------------------------------------
# 3) 附加包给出非旧值应用标识 / 更高版本 → 尊重附加包
# ----------------------------------------------------------------------
def test_pack_value_wins_when_not_stale(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_APPLICATION_ID": "AAAAAAAA-0000-0000-0000-000000000001",
                          "LINCOLN_APP_VERSION": "6.9.1",
                          "LINCOLN_CLIENT_TYPE": "LW"})
    linc = app_constants.snapshot(BRAND_LINCOLN)
    assert linc["APPLICATION_ID"] == "AAAAAAAA-0000-0000-0000-000000000001"
    assert linc["LINCOLN_APP_VERSION"] == "6.9.1"
    assert app_constants.application_id_source(BRAND_LINCOLN) == "lincoln_pack"


# ----------------------------------------------------------------------
# 4) 按路径分流签名身份：登录走福特、third-party-token 与业务走林肯
# ----------------------------------------------------------------------
def _api(brand: str):
    inst = api_mod.FordPassApi.__new__(api_mod.FordPassApi)
    inst._brand = brand
    inst._const = app_constants.snapshot(brand)
    inst._const_ford = app_constants.snapshot(BRAND_FORD)
    return inst


def test_sign_keys_follow_path_family(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_SECRET_KEY": LINCOLN_SK,
                          "LINCOLN_PAYLOAD_KEY": LINCOLN_PK})
    inst = _api(BRAND_LINCOLN)
    # 登录/换令牌 → 福特身份
    assert inst._sign_keys(PATH_PASSCODE_LOGIN) == (MAIN_SK, MAIN_PK)
    # third-party-token → 林肯身份
    assert inst._sign_keys(PATH_THIRD_PARTY_TOKEN) == (LINCOLN_SK, LINCOLN_PK)
    # 业务接口 → 林肯身份
    assert inst._sign_keys("/api/cnxapi-vds/v5/vehicles/list") == (LINCOLN_SK, LINCOLN_PK)
    assert inst._sign_keys("/api/cnxapi-cvinfo/v1/vehicle-status") == (LINCOLN_SK, LINCOLN_PK)


# ----------------------------------------------------------------------
# 5) 福特条目的签名身份完全不变
# ----------------------------------------------------------------------
def test_ford_brand_sign_keys_unchanged(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_SECRET_KEY": LINCOLN_SK,
                          "LINCOLN_PAYLOAD_KEY": LINCOLN_PK})
    inst = _api(BRAND_FORD)
    for path in (PATH_PASSCODE_LOGIN, PATH_THIRD_PARTY_TOKEN,
                 "/api/cnxapi-vds/v5/vehicles/list"):
        assert inst._sign_keys(path) == (MAIN_SK, MAIN_PK)


# ----------------------------------------------------------------------
# 6) 没有林肯密钥时业务接口用内置实测密钥（v7.3.2 起，不再回落福特密钥）
# ----------------------------------------------------------------------
def test_missing_lincoln_key_falls_back(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {})
    inst = _api(BRAND_LINCOLN)
    assert inst._sign_keys("/api/cnxapi-vds/v5/vehicles/list") == (
        app_constants.LINCOLN_SECRET_KEY_BUILTIN, MAIN_PK)
