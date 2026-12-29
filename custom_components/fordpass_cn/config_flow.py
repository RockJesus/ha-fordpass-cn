"""Config flow for the FordPass China integration.

Two login methods (selectable in step 1, v2.7.4):

  * SMS  — phone number + 6-digit SMS passcode (two steps);
  * B2C  — username (phone) + password via the official Azure AD B2C flow
           (authorize -> SelfAsserted -> confirmed(code) -> token exchange).

v4.4.6: 2026-10-03 起 login.ford.com.cn 前置访问防护拦截纯
HTTP 客户端（567）——requests 四步流不可用。密码登录改为两步：
① 输入用户名/密码（密码按用户要求持久化到 entry.data，仅存本地配置）；
② 用真实浏览器完成 B2C 登录，把地址栏的 authorization code 粘贴进
config flow——集成用 code 直接换 DLT token（api.password_login(code=...)），
从而避开该限制，无需任何绕过手段。code 一次性使用，换取后即失效。
"""
from __future__ import annotations

import logging
from typing import Any

try:
    import probatio as vol
except ImportError:  # HA < 2026.10（data_entry_flow 未迁移到 probatio）
    import voluptuous as vol
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import app_constants, crypto_data
from .api import FordPassApi
from . import brand_probe, FordPassApiError
from .wbsk import CryptoDataMissing
from .const import (
    B2C_AUTHORITY,
    B2C_PATH_AUTHORIZE,
    B2C_REDIRECT_URI,
    BRAND_FORD,
    BRAND_LABELS,
    BRAND_LINCOLN,
    CONF_BRAND,
    CONF_COORDINATE_SYSTEM,
    CONF_LOGIN_MODE,
    CONF_PASSWORD,
    CONF_PHONE,
    CONF_USERNAME,
    COORDINATE_GCJ02,
    COORDINATE_WGS84,
    DEFAULT_BRAND,
    DEFAULT_COORDINATE_SYSTEM,
    DOMAIN,
    LOGIN_MODE_PASSWORD,
    LOGIN_MODE_SMS,
)

_LOGGER = logging.getLogger(__name__)

LOGIN_MODE_LABELS = {
    LOGIN_MODE_SMS: "手机号验证码登录",
    LOGIN_MODE_PASSWORD: "用户名密码登录",
}

COORDINATE_LABELS = {
    COORDINATE_WGS84: "WGS-84（官方地图/OSM 精确）",
    COORDINATE_GCJ02: "GCJ-02（高德/腾讯地图）",
}

# 集成偏好表单（位置跟踪 / 坐标系；v4.9.6 起无刷新间隔）——OptionsFlow 与
# reconfigure 共用，避免两份 schema 漂移。
# v5.8.7: 新增「重置车型能力黑名单」一次性动作项（勾选提交即触发重置，
# 不写入持久 options——见 async_step_init 的 pop 处理）。
def _preference_schema(defaults: dict) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(
                "track_location", default=defaults.get("track_location", True)
            ): bool,
            vol.Optional(
                CONF_COORDINATE_SYSTEM,
                default=defaults.get(
                    CONF_COORDINATE_SYSTEM, DEFAULT_COORDINATE_SYSTEM
                ),
            ): vol.In(COORDINATE_LABELS),
            vol.Optional("reset_cmd_fail", default=False): bool,
        }
    )

STEP_BRAND_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_BRAND, default=BRAND_FORD): vol.In(
            BRAND_LABELS
        ),
    }
)
STEP_LOGIN_MODE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_LOGIN_MODE, default=LOGIN_MODE_SMS): vol.In(
            LOGIN_MODE_LABELS
        ),
    }
)
STEP_PHONE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_PHONE): str,
    }
)
STEP_CODE_SCHEMA = vol.Schema(
    {
        vol.Required("passcode"): str,
    }
)
STEP_PASSWORD_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)
# v4.4.6: B2C 浏览器辅助登录——粘贴 authorization code（真实浏览器登录后
# 从地址栏 redirect_uri?code=xxx 复制）。code 一次性、换 token 后即失效。
STEP_B2C_CODE_SCHEMA = vol.Schema(
    {
        vol.Required("code"): str,
    }
)


def _build_b2c_login_url(brand: str | None = None) -> str:
    """构造 B2C authorize 登录地址（与 api.password_login 的 code 换取流程配套）。

    v4.4.6: 供用户在真实浏览器打开完成登录；redirect 后地址栏
    redirect_uri?code=xxx 中的 xxx 即 authorization code。

    v7.2.4: 林肯品牌复用同一登录页与授权标识（与福特派共用账号体系），
    brand 参数只决定取哪一份 App 固定值快照。
    """
    from urllib.parse import urlencode

    const = app_constants.snapshot(brand)
    query = {
        "client_id": const.get("B2C_CLIENT_ID"),
        "nonce": "defaultNonce",
        "redirect_uri": B2C_REDIRECT_URI,
        "scope": "openid",
        "response_type": "code",
        "prompt": "login",
        "country_code": "CHN",
        "ford_application_id": const.get("APPLICATION_ID"),
        "language_code": "zh-CN",
        "tnc_accepted": "true",
        "tnc_consent1_accepted": "true",
        "tnc_consent2_accepted": "false",
    }
    return B2C_AUTHORITY + B2C_PATH_AUTHORIZE + "?" + urlencode(query)


def _normalize_phone(raw: str) -> str:
    """Strip whitespace and an optional +86 / 86 country prefix."""
    phone = raw.strip()
    phone = phone.removeprefix("+")
    if phone.startswith("86") and len(phone) == 13:
        phone = phone[2:]
    return phone


def _mask_phone(raw: str | None) -> str:
    """v6.3.7: 日志用手机号掩码（仅留尾号）——此前 reauth 不一致时把新旧
    完整手机号写进 ERROR 日志（PII 泄露，用户会把日志贴进 issue）。"""
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())
    if not digits:
        return "****"
    return f"****{digits[-4:]}" if len(digits) >= 4 else "****"


class FordPassConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    # v4.7.10: HA 2026.x 前端"重新配置"入口需 supports_reconfigure=True
    # 才显示（async_step_reconfigure v3.9.7 已实现但缺此开关）；补上后
    # 集成卡片"重新配置"可用，与 OptionsFlow 并存。
    supports_reconfigure = True

    def __init__(self) -> None:
        self._phone: str | None = None
        self._xjw: str | None = None
        self._username: str | None = None
        # v4.4.6: B2C 密码登录——密码暂存 flow 内存，完成时写入 entry.data
        self._password: str | None = None
        # v3.9.8: reauth（token 过期重新认证）标记——登录流程最终动作
        # 由"创建 entry"改为"更新已有 entry 的 token + abort"。
        self._reauth: bool = False
        self._reconfigure: bool = False  # v5.4.0: reconfigure 标志（重配核心配置，区别于 reauth）
        # v4.7.5: 品牌（福特派/林肯之道）——登录第一步选择，默认福特派；
        # reauth/_finish_login 均读取该值，必须在此初始化
        self._brand: str = DEFAULT_BRAND

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """v4.7.5: 登录第一步——选择品牌（福特派/林肯之道）。"""
        errors: dict[str, str] = {}
        if user_input is not None:
            self._brand = user_input[CONF_BRAND]
            return await self.async_step_login_mode()
        return self.async_show_form(
            step_id="user",
            data_schema=STEP_BRAND_SCHEMA,
            errors=errors,
            description_placeholders={"brands": "、".join(BRAND_LABELS.values())},
        )

    async def async_step_login_mode(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """v4.7.5: 登录方式选择（原 async_step_user 逻辑，品牌选定后进入）。"""
        errors: dict[str, str] = {}
        if user_input is not None:
            mode = user_input[CONF_LOGIN_MODE]
            if mode == LOGIN_MODE_PASSWORD:
                # v7.2.4: 林肯品牌同样开放密码登录。旧版（v5.6.0）判断林肯
                # 没有独立的 B2C 租户而强制转短信验证码；林肯之道 App 本身
                # 支持账号密码登录，且与福特派共用同一账号体系与登录页，
                # 密码链路（浏览器授权拿 code + brand=lincoln 换令牌）通用。
                return self.async_show_form(
                    step_id="password",
                    data_schema=STEP_PASSWORD_SCHEMA,
                    description_placeholders={
                        "login_mode": LOGIN_MODE_LABELS[LOGIN_MODE_PASSWORD],
                        "brand": BRAND_LABELS.get(self._brand, self._brand),
                    },
                )
            return self.async_show_form(
                step_id="phone",
                data_schema=STEP_PHONE_SCHEMA,
                description_placeholders={"login_mode": LOGIN_MODE_LABELS[LOGIN_MODE_SMS]},
            )
        schema = STEP_LOGIN_MODE_SCHEMA
        # v7.2.4: 两种品牌都提供两种登录方式。此前林肯分支只给短信验证码
        # （旧判断：林肯没有独立 B2C 租户），但林肯之道 App 自身支持账号密码
        # 登录、与福特派共用账号体系与登录页，密码链路对两者通用。
        login_modes_text = "、".join(LOGIN_MODE_LABELS.values())
        return self.async_show_form(
            step_id="login_mode",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "login_modes": login_modes_text,
                "brand": BRAND_LABELS.get(self._brand, self._brand),
            },
        )

    async def async_step_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """token 过期后的重新认证（v3.9.8）。

        __init__.py 检测到 401 时触发 SOURCE_REAUTH flow；先显示确认
        对话框（reauth_confirm，v4.4.9 官方规范）→ 复用登录方式选择 →
        手机验证码/密码登录，成功后更新已有 entry 的 token 并 abort
        （不重建 entry，实体保留）。
        """
        # P2-12（v5.6.0）：HA 以 entry.data 调用 async_step_reauth——若把该
        # 参数当 user_input 传入 reauth_confirm 会直接跳过确认对话框进入
        # 登录方式选择（官方 reauth 指南要求先显示确认页）。丢弃参数固定
        # 走确认对话框；提交的空表单（{}）由 reauth_confirm 处理进登录。
        self._reauth = True
        return await self.async_step_reauth_confirm(None)

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """v4.4.9: reauth 确认对话框（官方 reauth 指南要求）。

        v5.4.5: 提交（空表单，user_input={}）后无参进入 login_mode——此前
        传 user_input 给 async_step_login_mode 会因缺 CONF_LOGIN_MODE 键
        KeyError 500（空表单提交 user_input 恒为 {} 而非 None）。
        """
        if user_input is not None:
            return await self.async_step_login_mode()
        # P0-2（v5.6.0）：reauth 复用登录链路但 _brand 默认福特——林肯 entry
        # 重新认证会走福特参数（触达点/品牌/b2c）；进入时从原 entry 恢复。
        entry = self._get_reauth_entry()
        self._brand = entry.data.get(CONF_BRAND, DEFAULT_BRAND)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({}),
        )

    async def _async_prepare_brand_data(self) -> None:
        """v7.3.0: 探测前补齐本品牌的运行时数据。

        此前附加包只在已配置条目的 setup 里下载，添加/重配流程的探测请求
        用的一直是主包默认值（加密数据也回落成福特），日志里只有「固定值已
        加载（13 项）」，看不出林肯数据到底在不在。这里在探测前补一次，
        失败不阻断流程——沿用默认值，与 setup 的降级语义一致。
        """
        if self._brand != BRAND_LINCOLN:
            return
        try:
            ok, note = await crypto_data.async_ensure_crypto_data(self.hass)
            if not ok:
                _LOGGER.debug("FordPass 添加流程：主数据包未就绪，林肯附加包跳过（%s）", note)
                return
            pack_ok, pack_note = await crypto_data.async_ensure_lincoln_pack(self.hass)
            _LOGGER.debug(
                "FordPass 添加流程：林肯附加包 %s（%s）签名密钥=%s 载荷密钥=%s 品牌密钥=%s",
                pack_ok,
                pack_note,
                app_constants.sign_key_source(self._brand),
                app_constants.payload_key_source(self._brand),
                ",".join(app_constants.brand_key_names()) or "无",
            )
        except Exception as err:  # noqa: BLE001 - 数据补齐失败不阻断添加流程
            _LOGGER.warning("FordPass 添加流程：林肯数据补齐失败，沿用默认值：%s", err)

    async def _async_resolve_brand(self, tokens: dict) -> tuple[str | None, bool]:
        """判定账号实际属于哪个品牌（v6.7.0，见 brand_probe）。

        复用刚拿到的令牌构造 api：品牌只影响 appKey/clientType，令牌本身
        来自同一登录网关；若令牌不适用于另一品牌，探测会安静失败并按
        「该品牌无车」处理，不影响配置流程。
        """
        session = async_get_clientsession(self.hass)
        access = tokens.get("access_token")
        refresh = tokens.get("refresh_token")
        # v7.3.0: 先补数据再探测——否则探测用的加密数据/常量可能全是福特默认值。
        await self._async_prepare_brand_data()

        def _factory(brand: str) -> FordPassApi:
            api = FordPassApi(session, _LOGGER, brand=brand)
            api.set_token(access, refresh)
            return api

        return await brand_probe.brand_with_vehicles(_factory, self._brand)

    async def _finish_login(
        self, mode: str, tokens: dict, extra_data: dict[str, Any] | None = None
    ) -> FlowResult:
        """登录成功后的收尾（v3.9.8）：reauth 更新 entry；否则创建 entry。

        v4.0.11: reauth 分支先校验登录账号与原 entry 手机号一致——换账号
        reauth 会把新账号 token 写进旧账号 entry，导致实体绑旧 VIN、token
        属新账号的错配；不一致直接 abort（提示需删除重配）。

        v6.2.2: extra_data 仅用于非敏感附加配置合并（B2C 密码已不再落盘）。
        """
        if self._reconfigure:
            # v5.4.0: reconfigure = 重配核心配置（换手机号/登录方式/账号），
            # 更新 entry.data，**不校验手机号一致**（换账号是合法场景，
            # 区别于 reauth 的"必须同手机号"）；options 偏好原样保留。
            entry = self._reconfigure_entry
            data = {
                **entry.data,
                **(extra_data or {}),
                # P0-2（v5.6.0）：reauth/reconfigure 写回品牌，重载后按正确
                # 品牌重建 api/coordinator。
                CONF_BRAND: self._brand,
                CONF_LOGIN_MODE: mode,
                "access_token": tokens["access_token"],
                "refresh_token": tokens["refresh_token"],
            }
            # P1-9（v5.6.0）：只写当前登录方式对应字段，不把另一方式的
            # 标识字段覆盖为 None。
            if mode == LOGIN_MODE_PASSWORD:
                data[CONF_USERNAME] = self._username
                if self._phone:
                    data[CONF_PHONE] = self._phone
            else:
                data[CONF_PHONE] = self._phone
                if self._username:
                    data[CONF_USERNAME] = self._username
            # P0-1/P2-13（v5.6.0）：由 HA 更新并重载 entry（token 立即生效，
            # 无需手动重载）；标题同步换手机号/品牌。async_update_reload_and_abort
            # 为 HA 2025.1+ API，旧版本回退 update_entry+abort（hacs.json 最低
            # 版本已同步提升到 2025.1.0）。
            reload_abort = getattr(
                self.hass.config_entries, "async_update_reload_and_abort", None
            )
            if reload_abort is not None:
                return reload_abort(
                    entry,
                    title=(
                        f"{self._phone or self._username or DOMAIN}"
                        f"（{BRAND_LABELS.get(self._brand, self._brand)}）"
                    ),
                    data=data,
                    reason="reconfigure_successful",
                )
            self.hass.config_entries.async_update_entry(entry, data=data)
            return self.async_abort(reason="reconfigure_successful")
        if self._reauth:
            entry = self._get_reauth_entry()
            old_phone = entry.data.get(CONF_PHONE)
            if old_phone and self._phone:
                try:
                    same = _normalize_phone(self._phone) == _normalize_phone(old_phone)
                except Exception:  # noqa: BLE001 - 归一化失败则保守比较原文
                    same = self._phone == old_phone
                if not same:
                    _LOGGER.error(
                        "FordPass reauth phone mismatch: %s != %s",
                        _mask_phone(self._phone), _mask_phone(old_phone),
                    )
                    return self.async_abort(reason="reauth_phone_mismatch")
            data = {
                **entry.data,
                **(extra_data or {}),
                CONF_BRAND: self._brand,
                CONF_LOGIN_MODE: mode,
                "access_token": tokens["access_token"],
                "refresh_token": tokens["refresh_token"],
            }
            # P1-9（v5.6.0）：只写当前登录方式字段（同上）。
            if mode == LOGIN_MODE_PASSWORD:
                data[CONF_USERNAME] = self._username
                if self._phone:
                    data[CONF_PHONE] = self._phone
            else:
                data[CONF_PHONE] = self._phone
                if self._username:
                    data[CONF_USERNAME] = self._username
            # P0-1（v5.6.0）：async_update_reload_and_abort——token 更新后
            # 立即重载 entry，新令牌即时生效（旧行为不重载，刷新失败期间
            # 集成持续报 401 直到手动重载）。旧版本回退 update_entry+abort。
            reload_abort = getattr(
                self.hass.config_entries, "async_update_reload_and_abort", None
            )
            if reload_abort is not None:
                return reload_abort(entry, data=data, reason="reauth_successful")
            self.hass.config_entries.async_update_entry(entry, data=data)
            return self.async_abort(reason="reauth_successful")
        # v6.7.0：创建 entry 前先判定车辆归属——品牌选错时登录照样成功，
        # 车辆列表却是空的，用户只能看到「设置失败：账号下未发现车辆」，
        # 不知道该改品牌。这里按「首选品牌 → 另一品牌」实际取一次列表：
        # 另一品牌有车就自动改用它（免去用户重发验证码），两个品牌都没有
        # 才明确中止并提示检查 App 绑定。
        resolved, reachable = await self._async_resolve_brand(tokens)
        if resolved is None and reachable:
            # 两个品牌都成功返回空列表：账号确实没有可用的车
            return self.async_abort(
                reason="no_vehicles",
                description_placeholders={
                    "brand": BRAND_LABELS.get(self._brand, self._brand)
                },
            )
        elif resolved is None:
            # 请求全部失败（网络/超时）——不把临时故障判成「没有车」，
            # 照常创建 entry（沿用用户选的品牌），由 setup 的
            # ConfigEntryNotReady 走重试
            _LOGGER.warning("FordPass 车辆归属判定全部请求失败，按临时故障继续创建")
        elif resolved != self._brand:
            # v7.1.9: 不再静默改用另一品牌。用户明确选了品牌，而该账号只在
            # 另一品牌下有车——静默顶替会绕过"同号同品牌"查重，直接生成一条
            # 与已有条目重复的另一品牌条目（实测：选林肯却建出第二条福特）。
            selected = self._brand
            _LOGGER.warning(
                "FordPass 账号在「%s」品牌下未发现车辆，「%s」品牌下有车；"
                "保持用户所选品牌，不自动切换",
                BRAND_LABELS.get(selected, selected),
                BRAND_LABELS.get(resolved, resolved),
            )
            # v7.2.1: 如实报告"所选品牌下没有车"，不再拿另一品牌条目的
            # 已配置状态来顶替——两件事互不相干，提示也不能互相污染。
            return self.async_abort(
                reason="no_vehicles_in_selected_brand",
                description_placeholders={
                    "selected": BRAND_LABELS.get(selected, selected),
                    "actual": BRAND_LABELS.get(resolved, resolved),
                },
            )

        # v7.1.9: 创建前按最终品牌再查一次重——先前查重发生在品牌解析之前，
        # 品牌若被调整会绕过拦截（本次修复的重复条目成因）。
        dup = self._check_duplicate_entry()
        if dup is not None:
            return dup

        return self.async_create_entry(
            title=f"{self._phone or self._username or DOMAIN}（{BRAND_LABELS.get(self._brand, self._brand)}）",
            data={
                **(extra_data or {}),
                CONF_LOGIN_MODE: mode,
                CONF_BRAND: self._brand,
                CONF_PHONE: self._phone,
                CONF_USERNAME: self._username,
                "access_token": tokens["access_token"],
                "refresh_token": tokens["refresh_token"],
            },
            options={
                "track_location": True,
                CONF_COORDINATE_SYSTEM: DEFAULT_COORDINATE_SYSTEM,
            },
        )

    def _check_duplicate_entry(self) -> FlowResult | None:
        """v5.5.5: 同手机号**同品牌**才视为已配置。

        同一手机号可同时拥有福特派与林肯之道两品牌车辆（两个 config entry
        并存，集成按 entry 各自建 coordinator）。旧逻辑用 unique_id=手机号
        查重，同手机号第二品牌会被 abort "already_configured"。改为手动
        遍历：品牌 + 手机号均相同才拦截；不同品牌放行。
        """
        phone = _normalize_phone(self._phone or "")
        for entry in self._async_current_entries():
            # P1-9（v5.6.0）：密码登录 entry 的 CONF_PHONE 为 None、手机号在
            # CONF_USERNAME——查重取 phone or username，避免同账号重复添加。
            e_phone = entry.data.get(CONF_PHONE) or entry.data.get(CONF_USERNAME)
            if not e_phone:
                continue
            try:
                same_phone = _normalize_phone(e_phone) == phone
            except Exception:  # noqa: BLE001 - 归一化失败保守比较原文
                same_phone = e_phone == phone
            if same_phone and entry.data.get(CONF_BRAND, DEFAULT_BRAND) == self._brand:
                return self.async_abort(reason="already_configured")
        return None

    def _get_reauth_entry(self):
        """v4.0.11: 解析 reauth 对应的原 config entry。

        此前该方法不存在（AttributeError），reauth 走到 _finish_login 必然
        崩溃；entry_id 经 __init__.py async_init(data={"entry_id": ...})
        传入，flow context 或 init_data 兜底读取。
        """
        entry_id = self.context.get("entry_id") or (self.init_data or {}).get("entry_id")
        if not entry_id:
            raise ValueError("reauth: missing entry_id in flow context")
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            raise ValueError(f"reauth: entry {entry_id} not found")
        return entry

    def _get_reconfigure_entry(self):
        """v5.4.0: 解析 reconfigure 对应的原 config entry。

        HA 2026.x 基类已提供同名官方方法，此处显式实现以兼容低版本
        HA（基类无该方法时 AttributeError，用户点"重新配置"直接 500）；
        entry_id 经 flow context 读取（reconfigure 由 HA 核心以
        entry_id 启动），兜底 init_data。
        """
        entry_id = self.context.get("entry_id") or (self.init_data or {}).get("entry_id")
        if not entry_id:
            raise ValueError("reconfigure: missing entry_id in flow context")
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            raise ValueError(f"reconfigure: entry {entry_id} not found")
        return entry

    async def _async_ensure_crypto(self) -> bool:
        """登录前确保运行时数据包可用（v6.3.9）。

        首次安装时还没有 config entry，``__init__.py`` 的 setup 从未跑过，
        也就没人触发数据包获取；而短信验证码链路第一步就要加密手机号
        （``FordPassCrypto.get()``），缺包时抛 ``CryptoDataMissing``，前端
        只能看到「未知错误」。v6.3.9 之前只有密码登录的 b2c 步骤兜了这一次。

        命中本地任一级立刻返回、不发网络请求；只有全部落空才下载一次。
        """
        ok, note = await crypto_data.async_ensure_crypto_data(self.hass)
        if not ok:
            _LOGGER.warning("FordPass 运行时数据包不可用：%s", note)
        return ok

    async def async_step_phone(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._phone = _normalize_phone(user_input[CONF_PHONE])
            if not self._phone.isdigit() or len(self._phone) != 11:
                errors["base"] = "bad_phone"
            elif not await self._async_ensure_crypto():
                errors["base"] = "crypto_data_missing"
            else:
                if not (self._reauth or self._reconfigure):
                    dup = self._check_duplicate_entry()
                    if dup is not None:
                        return dup
                session = async_get_clientsession(self.hass)
                api = FordPassApi(session, _LOGGER, brand=self._brand)
                try:
                    self._xjw = await api.generate_passcode(self._phone)
                except ImportError:
                    errors["base"] = "missing_deps"
                    _LOGGER.exception("dependency import failed")
                except FordPassApiError as err:
                    errors["base"] = "passcode_failed"
                    _LOGGER.warning(
                        "send passcode failed: code=%s msg=%s", err.code, err.message
                    )
                except CryptoDataMissing:
                    # 上面已兜过一次获取，仍缺包说明下载失败——给可执行的提示，
                    # 不要让用户对着「未知错误」猜。
                    errors["base"] = "crypto_data_missing"
                    _LOGGER.warning("FordPass 运行时数据包缺失，验证码无法加密发送")
                except Exception:
                    errors["base"] = "unknown"
                    _LOGGER.exception("unexpected error sending passcode")
                else:
                    return self.async_show_form(
                        step_id="code",
                        data_schema=STEP_CODE_SCHEMA,
                        description_placeholders={"phone": self._phone},
                    )
        return self.async_show_form(
            step_id="phone",
            data_schema=STEP_PHONE_SCHEMA,
            errors=errors,
            description_placeholders={"login_mode": LOGIN_MODE_LABELS[LOGIN_MODE_SMS]},
        )

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if not await self._async_ensure_crypto():
                errors["base"] = "crypto_data_missing"
                return self.async_show_form(
                    step_id="code",
                    data_schema=STEP_CODE_SCHEMA,
                    errors=errors,
                    description_placeholders={"phone": self._phone or ""},
                )
            session = async_get_clientsession(self.hass)
            api = FordPassApi(session, _LOGGER, brand=self._brand)
            try:
                tokens = await api.passcode_login(
                    self._phone or "",
                    user_input["passcode"].strip(),
                    # v5.5.3: 林肯 App 在 login 请求重新生成新 IV（实机样本实证
                    # generate/login 的 xjw 不同仍 200）；福特实测复用同一会话
                    # IV。按品牌区分：林肯不沿用 generate IV，登录自生成。
                    None if self._brand == BRAND_LINCOLN else self._xjw,
                )
            except ImportError:
                errors["base"] = "missing_deps"
                _LOGGER.exception("dependency import failed")
            except FordPassApiError as err:
                errors["base"] = "login_failed"
                _LOGGER.warning(
                    "login failed: code=%s msg=%s", err.code, err.message
                )
            except CryptoDataMissing:
                errors["base"] = "crypto_data_missing"
                _LOGGER.warning("FordPass 运行时数据包缺失，验证码无法加密提交")
            except Exception:
                errors["base"] = "unknown"
                _LOGGER.exception("unexpected error during login")
            else:
                return await self._finish_login(LOGIN_MODE_SMS, tokens)
        return self.async_show_form(
            step_id="code",
            data_schema=STEP_CODE_SCHEMA,
            errors=errors,
            description_placeholders={"phone": self._phone or ""},
        )

    async def async_step_password(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """B2C 密码登录第一步：用户名 + 密码（v4.4.6）。

        访问防护拦截纯 HTTP 客户端后不再直接跑 requests 四步流——
        密码仅暂存于 flow 内存，跳转到第二步粘贴浏览器登录的 code。
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = _normalize_phone(user_input[CONF_USERNAME])
            if not self._username.isdigit() or len(self._username) != 11:
                errors["base"] = "bad_username"
            else:
                if not (self._reauth or self._reconfigure):
                    dup = self._check_duplicate_entry()
                    if dup is not None:
                        return dup
                self._password = user_input[CONF_PASSWORD]
                return await self.async_step_b2c()
        return self.async_show_form(
            step_id="password",
            data_schema=STEP_PASSWORD_SCHEMA,
            errors=errors,
            description_placeholders={"login_mode": LOGIN_MODE_LABELS[LOGIN_MODE_PASSWORD]},
        )

    async def async_step_b2c(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """B2C 密码登录第二步：粘贴浏览器登录得到的 authorization code。

        v4.4.6: 用户在真实浏览器（App 同款 UA 环境）打开下方登录地址完成
        登录，浏览器会 302 跳到 redirect_uri 并带 ?code=xxx —— 把 xxx 粘贴
        到本步。集成用 code 直接换 DLT token（api.password_login(code=...)），
        纯 API 通道避开访问防护对 HTTP 客户端的拦截，无需任何绕过手段。
        code 一次性有效，换取 token 后即失效。
        """
        errors: dict[str, str] = {}
        if user_input is not None:
            code = (user_input.get("code") or "").strip()
            if not code:
                errors["base"] = "bad_code"
            else:
                session = async_get_clientsession(self.hass)
                api = FordPassApi(session, _LOGGER, brand=self._brand)
                try:
                    tokens = await api.password_login(
                        self._username or "", code=code
                    )
                except ImportError:
                    errors["base"] = "missing_deps"
                    _LOGGER.exception("dependency import failed")
                except FordPassApiError as err:
                    errors["base"] = "bad_code"
                    _LOGGER.warning(
                        "b2c code exchange failed: code=%s msg=%s", err.code, err.message
                    )
                except Exception:
                    errors["base"] = "unknown"
                    _LOGGER.exception("unexpected error during b2c code exchange")
                else:
                    # v6.2.2: 不再持久化密码——全仓库无任何代码读取
                    # entry.data["password"]（实际登录链路是用户浏览器地址栏
                    # 粘贴的 authorization code），明文落盘徒增 .storage 泄露面。
                    return await self._finish_login(LOGIN_MODE_PASSWORD, tokens)
        # v6.2.1: B2C 固定值来自运行时数据包——先确保数据包可用再构造 URL
        # v6.3.7: 检查返回值——此前忽略结果，数据包缺失时 client_id 为 None，
        # 表单里给出一条无效登录链接且没有任何提示。
        # v6.3.9: 统一走 _async_ensure_crypto（与短信链路共用同一兜底）
        if not await self._async_ensure_crypto():
            errors.setdefault("base", "crypto_data_missing")
            login_url = ""
        else:
            login_url = _build_b2c_login_url(self._brand)
        return self.async_show_form(
            step_id="b2c",
            data_schema=STEP_B2C_CODE_SCHEMA,
            errors=errors,
            description_placeholders={
                "login_url": login_url,
                "username": self._username or "",
                "brand": BRAND_LABELS.get(self._brand, self._brand),
            },
        )

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        # v5.4.1: OptionsFlow 无参构造（HA 2026.10 基类 __init__ 不接收参数，
        # config_entry 为只读 property，async_step_* 内可用）
        return FordPassOptionsFlow()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """处理 HA 前端"重新配置"入口（v3.9.7 修复，v5.4.0 语义整改）。

        HA 官方语义：reconfigure 重配 entry 的**核心配置**（手机号/登录
        方式/凭据，写入 entry.data），options flow 才负责偏好（扫描间隔等
        entry.options）。此前 reconfigure 复用偏好表单写 entry.options，
        与"集成选项"完全同构——用户无法在此改手机号（换账号只能删了
        重加），语义错位（quality_scale/审核视角不合格）。

        v5.4.0：reconfigure 复用登录链路（品牌→登录方式→验证码/密码→
        _finish_login），登录成功后更新 entry.data（**允许更换手机号**，
        区别于 reauth 的"必须同手机号"）；entry.options 偏好原样保留；
        setup 重载后按新账号车辆重建实体（旧 VIN 实体由 setup 清理）。
        """
        entry = self._get_reconfigure_entry()
        # v4.5.0: entry.unique_id 为 None（历史 entry）时跳过 unique_id
        # 校验——async_set_unique_id(None or "") 会设空字符串，
        # _abort_if_unique_id_mismatch 立即 abort，用户 UI 保存永远失败。
        # 有 unique_id 才按官方规范校验对应原账号。
        if entry.unique_id:
            await self.async_set_unique_id(entry.unique_id)
            self._abort_if_unique_id_mismatch()
        self._reconfigure = True
        self._reconfigure_entry = entry
        # P0-2（v5.6.0）：reconfigure 同样恢复品牌，避免林肯 entry 重配时
        # 按福特品牌走登录链路。
        self._brand = entry.data.get(CONF_BRAND, DEFAULT_BRAND)
        return await self.async_step_login_mode(user_input)


class FordPassOptionsFlow(config_entries.OptionsFlow):
    # v5.4.1: 无参构造（HA 2026.10 OptionsFlow 基类 __init__ 不接收参数，
    # config_entry 为只读 property：hass.config_entries.async_get_known_entry
    # (self._config_entry_id)，__init__ 阶段不可用、async_step_* 内可用）

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            # v5.8.7: 「重置车型能力黑名单」为一次性动作项——勾选提交即触发
            # 重置并立即写盘，不写入持久 options（避免下次打开选项页仍勾选）。
            if user_input.pop("reset_cmd_fail", False):
                payload = getattr(self.config_entry, "runtime_data", None)
                coordinator = (payload or {}).get("coordinator")
                if coordinator is not None and hasattr(coordinator, "async_reset_cmd_fail"):
                    await coordinator.async_reset_cmd_fail()
            return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=_preference_schema(self.config_entry.options),
        )
