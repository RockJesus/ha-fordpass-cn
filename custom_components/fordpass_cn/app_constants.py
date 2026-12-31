"""App 固定值运行时加载器（v6.2.1）。

LBS 网关 ID/Key、应用 ID、客户端/OS 标识、签名数据等云端互操作所需的
App 固定值，自 v6.2.1 起不再硬编码在 const.py，改由**运行时数据包**
（data-pack 内的 app_constants.json）提供：

- 数据包就绪（wbsk.set_data_dir 注入数据目录）后调用 :func:`load_from`
  填充本模块的全局字典；
- 读取统一走 :func:`get`（缺失返回 None，调用方按数据包缺失的既有
  降级策略处理——集成照常加载、仅依赖签名的请求不可用）。

无个人信息（VIN/手机号/账号），只含互操作固定值；不依赖 const/api，
避免循环导入。
"""
from __future__ import annotations

import json
import logging
import os

_LOGGER = logging.getLogger(__name__)

# 数据包内承载 App 固定值的文件名
APP_CONSTANTS_FILE = "app_constants.json"

# v7.1.2: 林肯附加包的固定值覆盖文件（可选）。只有配置为林肯品牌的 entry
# 才会取到它；取不到时字典为空，get() 继续返回主包（福特）的值。
LINCOLN_CONSTANTS_FILE = "lincoln_app_constants.json"

# 全局值字典：数据包就绪后填充
_VALUES: dict[str, str] = {}

# 林肯覆盖值（可选附加包提供，优先级高于主包同名键）
_LINCOLN: dict[str, str] = {}

# v7.3.0: 附加包里的品牌密钥别名 → 主包主键名。
# 主包的 SECRET_KEY / PAYLOAD_KEY / APPLICATION_ID 是福特身份的值；林肯品牌
# 的业务接口必须用林肯身份签名（实测：签名身份与加密数据不同品牌时，
# 车辆列表返回 200 但列表为空）。附加包补齐时只写别名键，snapshot 时映射到主键名，
# 请求侧与签名实现都不用改；缺别名键时自动沿用主包默认值（不抛错）。
_LINCOLN_ALIASES: dict[str, str] = {
    "LINCOLN_SECRET_KEY": "SECRET_KEY",
    "LINCOLN_PAYLOAD_KEY": "PAYLOAD_KEY",
    "LINCOLN_APPLICATION_ID": "APPLICATION_ID",
}

# v7.3.1: 林肯之道 App 6.8.0 实测的公共应用标识（issue #2 反馈，2026-12-30）。
# 这三个值属于 App 公共标识（不含账号/车辆/令牌），实抓任一业务请求头即可
# 复现：application-id=D14B573E-…、clienttype=LW、appversion=6.8.0。
# 数据包旧值会让业务接口报 401/600（vehicle-status 实测：同一 token 只换
# application-id 即从 401 变 200），因此缺失或命中旧值时一律改用公共值。
APPLICATION_ID_CANONICAL = "D14B573E-4C11-404B-89AD-DC1EF8C34C28"
CLIENT_TYPE_CANONICAL = "LW"
APP_VERSION_CANONICAL = "6.8.0"
# 已知失效的应用标识：数据包里的林肯旧值 + 福特值（两者对林肯业务接口均 401）
_STALE_APPLICATION_IDS = frozenset({
    "5EE5E683-1B71-4D6B-BAA8-F344D6672796",
    "46409D04-BD1B-40C6-9D51-13A52666E9F9",
})
_APP_VERSION_FLOOR = (6, 8, 0)

# v7.3.2: 林肯签名密钥内置兜底（2026-12-31 在线验签实测确认）。
# 来源：林肯之道 APK 的 Dart 字符串表（lib/arm64-v8a/libapp.so），与福特
# as24#02_ 同属 App 端固定值，不含账号/车辆/令牌；载荷密钥两品牌共用
# （B_sd*ow7 在两个 APK 字符串表里都存在，secretKey2 派生用它）。
# 判定方式：无 auth-token 的登录族端点先验签再解密——用本值与林肯身份
# 签名可通过验签（返回解码失败 100500 而不是签名错误 100400），
# 其余候选（含福特密钥）全部报签名错误。
# 附加包若给出 LINCOLN_SECRET_KEY 仍以附加包为准；缺失时用本值，
# 不再回落福特密钥（回落会让林肯业务接口 401/600、车辆列表空）。
LINCOLN_SECRET_KEY_BUILTIN = "_223#!0Y"

# v7.1.8: 覆盖值所属数据目录。多条目并存时两个品牌各自 setup 都会调用
# load_*，此前每次 load_from 成功都清空覆盖值，后 setup 的条目会把先前
# 条目用到的覆盖值清掉（同一 HA 下福特/林肯互相干扰）。改为只在数据目录
# 真的换了才失效，日常刷新不再互相清零。
_LINCOLN_DIR: str | None = None


def load_from(path: str) -> bool:
    """从数据目录读取 app_constants.json 并填充全局字典。

    目录里没有该文件（旧版数据包 / 未获取）返回 False，字典保持空——
    与数据包缺失的既有降级语义一致。文件内容非法同样返回 False 并告警。

    读取成功会一并清空林肯覆盖值：换目录后旧的附加包覆盖必须失效，
    否则会在新目录下静默沿用上一份的值（与 wbsk 换目录清缓存同理）。
    """
    global _VALUES, _LINCOLN
    fp = os.path.join(path, APP_CONSTANTS_FILE)
    if not os.path.isfile(fp):
        return False
    try:
        with open(fp, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as err:
        _LOGGER.warning("FordPass app_constants.json 读取失败：%s", err)
        return False
    if not isinstance(data, dict):
        _LOGGER.warning("FordPass app_constants.json 内容非法（非对象）")
        return False
    _VALUES = {str(k): str(v) for k, v in data.items() if isinstance(v, (str, int))}
    if _LINCOLN_DIR not in (None, path):
        _LINCOLN = {}
        _LOGGER.debug("FordPass 数据目录已变更，附加固定值失效")
    _LOGGER.debug("FordPass App 固定值已加载（%d 项）", len(_VALUES))
    return True


def load_lincoln_from(path: str) -> bool:
    """读取林肯附加包的固定值覆盖（可选）。

    与 ``load_from`` 一样只看单文件；不存在/非法一律返回 False 且不改动
    已有覆盖值以外的内容——附加包缺失属于正常情况（福特用户永远没有它）。
    """
    global _LINCOLN, _LINCOLN_DIR
    fp = os.path.join(path, LINCOLN_CONSTANTS_FILE)
    if not os.path.isfile(fp):
        _LINCOLN = {}
        return False
    try:
        with open(fp, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as err:
        _LOGGER.warning("FordPass lincoln_app_constants.json 读取失败：%s", err)
        _LINCOLN = {}
        return False
    if not isinstance(data, dict):
        _LOGGER.warning("FordPass lincoln_app_constants.json 内容非法（非对象）")
        _LINCOLN = {}
        return False
    _LINCOLN = {str(k): str(v) for k, v in data.items() if isinstance(v, (str, int))}
    _LINCOLN_DIR = path
    _LOGGER.debug("FordPass 林肯固定值覆盖已加载（%d 项）", len(_LINCOLN))
    return True


# 品牌标识（与 const.BRAND_LINCOLN 同值；本模块不 import const 以避免循环）
_LINCOLN_BRAND = "lincoln"


def snapshot(brand: str | None = None) -> dict[str, str]:
    """按品牌返回一份固定的取值快照。

    多条目并存时，各条目（api / config_flow）在构造时各取一份快照，
    之后不再读取模块级可变状态——任一品牌后续 load_* 都不会影响另一
    品牌已生效的请求参数。
    """
    if brand == _LINCOLN_BRAND:
        merged = {**_VALUES, **_LINCOLN}
        # v7.3.0: 品牌密钥别名映射——只有附加包真的提供了该键才覆盖，
        # 空值/缺失一律保留主包默认值（福特用户与"附加包未补齐"同一路径）。
        for alias, main_key in _LINCOLN_ALIASES.items():
            val = merged.get(alias)
            if val:
                merged[main_key] = val
        # v7.3.2: 林肯签名密钥兜底——附加包没给（或给了空值）时用内置实测值，
        # 不能回落福特的 SECRET_KEY（那是"林肯身份缺数据时的旧行为"，会让
        # 车辆列表 200 空、业务接口 401/600）。载荷密钥两品牌共用，无需覆盖。
        if not (merged.get("LINCOLN_SECRET_KEY") or "").strip() and not (
            _LINCOLN.get("SECRET_KEY") or ""
        ).strip():
            merged["LINCOLN_SECRET_KEY"] = LINCOLN_SECRET_KEY_BUILTIN
            merged["SECRET_KEY"] = LINCOLN_SECRET_KEY_BUILTIN
        # v7.3.1: 应用标识校准——数据包旧值/福特值会让林肯业务接口 401，
        # 缺失或命中旧值时改用实测公共值（含 clienttype/appversion）。
        app_id = (merged.get("APPLICATION_ID") or "").strip()
        if not app_id or app_id.upper() in _STALE_APPLICATION_IDS:
            merged["APPLICATION_ID"] = APPLICATION_ID_CANONICAL
        if not merged.get("LINCOLN_CLIENT_TYPE"):
            merged["LINCOLN_CLIENT_TYPE"] = CLIENT_TYPE_CANONICAL
        if _version_tuple(merged.get("LINCOLN_APP_VERSION")) < _APP_VERSION_FLOOR:
            merged["LINCOLN_APP_VERSION"] = APP_VERSION_CANONICAL
        return merged
    return dict(_VALUES)


def _version_tuple(value: str | None) -> tuple[int, ...]:
    """``6.8.0`` → ``(6, 8, 0)``；非法/缺失返回 ``(0,)``（视作低于下限）。"""
    parts: list[int] = []
    for chunk in str(value or "").split("."):
        chunk = chunk.strip()
        if not chunk.isdigit():
            return (0,)
        parts.append(int(chunk))
    return tuple(parts) or (0,)


def application_id_source(brand: str | None = None) -> str:
    """应用标识来源（诊断用）：``lincoln_pack`` / ``canonical`` / ``default``。

    只报来源，不涉及密钥。
    """
    if brand != _LINCOLN_BRAND:
        return "default"
    pack_id = (_LINCOLN.get("LINCOLN_APPLICATION_ID") or "").strip()
    if pack_id and pack_id.upper() not in _STALE_APPLICATION_IDS:
        return "lincoln_pack"
    return "canonical"


def sign_key_source(brand: str | None = None) -> str:
    """签名密钥来源（诊断用）：``lincoln_pack`` / ``builtin`` / ``default``。

    v7.3.0：只报告"附加包是否提供了品牌签名密钥"，**不输出密钥值**。
    v7.3.2：附加包缺失时改报 ``builtin``——此时用的是内置实测密钥，
    不再回落福特密钥。
    """
    if brand != _LINCOLN_BRAND:
        return "default"
    if (_LINCOLN.get("LINCOLN_SECRET_KEY") or "").strip() or (
        _LINCOLN.get("SECRET_KEY") or ""
    ).strip():
        return "lincoln_pack"
    return "builtin"


def payload_key_source(brand: str | None = None) -> str:
    """载荷密钥（secretKey2 日轮换的种子）来源，语义同 :func:`sign_key_source`。"""
    if brand != _LINCOLN_BRAND:
        return "default"
    return "lincoln_pack" if _LINCOLN.get("LINCOLN_PAYLOAD_KEY") else "default"


def brand_key_names() -> tuple[str, ...]:
    """附加包实际提供了哪些品牌密钥别名（只报键名，不报值）。"""
    return tuple(sorted(k for k in _LINCOLN_ALIASES if _LINCOLN.get(k)))


def get(name: str) -> str | None:
    """按名字取 App 固定值；林肯覆盖优先，其次主包，缺失返回 None。"""
    if name in _LINCOLN:
        return _LINCOLN[name]
    return _VALUES.get(name)


def loaded_names() -> tuple[str, ...]:
    """已加载的键集合（诊断用，含林肯覆盖键）。"""
    return tuple(sorted(set(_VALUES) | set(_LINCOLN)))


def lincoln_loaded() -> bool:
    """林肯覆盖是否生效（诊断用）。"""
    return bool(_LINCOLN)
