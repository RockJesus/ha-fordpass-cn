"""v7.3.2: 林肯签名密钥内置兜底（issue #2「App 里有车、集成报无车」收尾）。

背景：v7.1.2~v7.3.1 只在附加包提供 ``LINCOLN_SECRET_KEY`` 时才换钥，实际
分发的附加包没有该键，于是林肯品牌一直回落福特的 ``SECRET_KEY``——签名身份
与业务品牌不符，``vehicles/list`` 返回 200 空列表（界面报"账号下未发现车辆"），
业务接口 401/600。

v7.3.2 起内置实测密钥 ``LINCOLN_SECRET_KEY_BUILTIN``：

1. 附加包缺失/空值 → 用内置值（不再回落福特密钥）；
2. 附加包给出非空值 → 仍以附加包为准（便于后续轮换，不用改代码）；
3. 福特品牌快照与签名完全不变；
4. 固定签名向量回归——防止日后误改密钥或 secretKey2 派生；
5. 诊断只报来源（``builtin``），不泄露密钥值。
"""
from __future__ import annotations

import importlib
import json
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "custom_components" / "fordpass_cn"

MAIN_SK = "MAINSK01"
MAIN_PK = "MAINPK01"
PACK_SK = "PACKSK01"
PATH_LOGIN = "/api/cnxapi-token-exchange/v1/app/dlt-token-by-phone-passcode-login"
PATH_VEHICLES = "/api/cnxapi-vds/v5/vehicles/list"

# 固定向量：内置密钥 + 主包载荷密钥 + 下列参数 → 固定摘要
FIXED_TS = 1798515581470
FIXED_SIGN = "23f9523f179a69fb99ae13284a2de921eb19cb461e62e990497f3ed322146cdb"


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
    pkg_name = "fpbk"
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
BUILTIN = app_constants.LINCOLN_SECRET_KEY_BUILTIN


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
        "APPLICATION_ID": "46409D04-BD1B-40C6-9D51-13A52666E9F9",
    })
    assert app_constants.load_from(str(dirpath)) is True


def _load_pack(dirpath: Path, payload: dict) -> None:
    _write(dirpath / app_constants.LINCOLN_CONSTANTS_FILE, payload)
    assert app_constants.load_lincoln_from(str(dirpath)) is True


def _api(brand: str):
    inst = api_mod.FordPassApi.__new__(api_mod.FordPassApi)
    inst._brand = brand
    inst._const = app_constants.snapshot(brand)
    inst._const_ford = app_constants.snapshot(BRAND_FORD)
    return inst


# ----------------------------------------------------------------------
# 1) 无附加包密钥 → 林肯快照用内置值，福特快照不变
# ----------------------------------------------------------------------
def test_builtin_key_used_without_pack(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_APP_VERSION": "6.8.0"})
    ford = app_constants.snapshot(BRAND_FORD)
    linc = app_constants.snapshot(BRAND_LINCOLN)
    assert ford["SECRET_KEY"] == MAIN_SK
    assert linc["SECRET_KEY"] == BUILTIN
    assert linc["SECRET_KEY"] != ford["SECRET_KEY"]
    # 载荷密钥两品牌共用，仍取主包值
    assert linc["PAYLOAD_KEY"] == MAIN_PK


# ----------------------------------------------------------------------
# 2) 附加包给了非空值 → 以附加包为准（可轮换，不用改代码）
# ----------------------------------------------------------------------
def test_pack_key_still_wins(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {"LINCOLN_SECRET_KEY": PACK_SK})
    assert app_constants.snapshot(BRAND_LINCOLN)["SECRET_KEY"] == PACK_SK
    assert app_constants.sign_key_source(BRAND_LINCOLN) == "lincoln_pack"


# ----------------------------------------------------------------------
# 3) 按路径分流：业务接口用内置林肯密钥，登录族仍用福特密钥
# ----------------------------------------------------------------------
def test_sign_keys_route_business_to_builtin(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {})
    inst = _api(BRAND_LINCOLN)
    assert inst._sign_keys(PATH_VEHICLES) == (BUILTIN, MAIN_PK)
    assert inst._sign_keys(PATH_LOGIN) == (MAIN_SK, MAIN_PK)
    # 福特条目完全不变
    ford = _api(BRAND_FORD)
    assert ford._sign_keys(PATH_VEHICLES) == (MAIN_SK, MAIN_PK)


# ----------------------------------------------------------------------
# 4) 固定签名向量回归（在线验签已确认该密钥可通过网关校验）
# ----------------------------------------------------------------------
def test_builtin_sign_vector_is_stable():
    params = {"appKey": "lincoln", "appVersion": "6.8.0",
              "clientType": "LW", "timestamp": FIXED_TS}
    sign = api_mod.compute_sign(dict(params), BUILTIN, "B_sd*ow7")
    assert sign == FIXED_SIGN


# ----------------------------------------------------------------------
# 5) 诊断只报来源，不含密钥值
# ----------------------------------------------------------------------
def test_source_reports_builtin_without_value(data_dir):
    _load_main(data_dir)
    _load_pack(data_dir, {})
    src = app_constants.sign_key_source(BRAND_LINCOLN)
    assert src == "builtin"
    assert BUILTIN not in src and MAIN_SK not in src
    assert app_constants.sign_key_source(BRAND_FORD) == "default"
