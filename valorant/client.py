"""Account exchange and shop integration adapted from GuJi08233's AstrBot plugin."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from typing import Any

import aiohttp

MVAL = "https://app.mval.qq.com"
QQ_APP_ID = "102061775"
WX_APP_ID = "wxcbb49f1f39656c2a"
AUTH_ZONE = "?source_game_zone=agame&game_zone=agame"
LOGIN_EXPIRED_MESSAGE = "登录已失效，请私聊机器人重新发送 /瓦 绑定。"
WEBVIEW = (
    "Mozilla/5.0 (Linux; Android 12; 23117RK66C Build/V417IR; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/101.0.4951.61 "
    "Mobile Safari/537.36"
)
APP_AGENT = f"mval/2.4.0.10053 Channel/10068 Manufacturer/Redmi {WEBVIEW}"


class ShopError(Exception):
    """A user-facing failure that contains no upstream response data."""


class LoginExpired(ShopError):
    pass


class ShopResponseError(ShopError):
    def __init__(self, code: str):
        super().__init__("商店接口查询失败，请稍后重试。")
        self.code = code if len(code) <= 12 and code.isascii() and code.isdecimal() else "未知"


@dataclass(frozen=True)
class Credentials:
    user_id: str
    ticket: str
    mode: str
    openid: str = ""
    uin: str = ""
    access_token: str = ""
    client_ticket: str = ""
    temporary_ticket: str = ""
    session_key: str = ""
    refresh_at: int = 0
    refresh_pending: bool = False


@dataclass(frozen=True)
class Skin:
    name: str
    price: str
    image_url: str
    background_url: str = ""
    quality: str = ""
    likes: str = ""


def client(timeout: int = 12) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))


async def read_image(response: aiohttp.ClientResponse, limit: int) -> bytes:
    if response.status != 200:
        return b""
    contents = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        contents.extend(chunk)
        if len(contents) > limit:
            return b""
    return bytes(contents)


async def app_post(
    session: aiohttp.ClientSession, path: str, payload: dict, *, cookie: str = "",
    response_cookies: dict[str, str] | None = None,
) -> dict[str, Any]:
    headers = {"User-Agent": APP_AGENT, "Accept": "application/json", "GH-HEADER": "1-2-105-160-0"}
    if cookie:
        headers["Cookie"] = cookie
    async with session.post(MVAL + path, headers=headers, json=payload, allow_redirects=False) as response:
        if response.status in (401, 403) and cookie and "/go/auth/" not in path:
            raise LoginExpired(LOGIN_EXPIRED_MESSAGE)
        response.raise_for_status()
        result = await response.json(content_type=None)
        if response_cookies is not None:
            response_cookies.update((name, item.value) for name, item in response.cookies.items())
    if not isinstance(result, dict):
        raise ValueError("Expected an object from the game API")
    return result


def login_payload(mode: str, **extra) -> dict:
    device, mcode = {
        "qq": ("23117RK66C", "132f0a77d34402abc8463d60100011d19b0e"),
        "wx": ("22041216C", "69028af6dca2c107f4f58290100011b1a303"),
    }[mode]
    return {
        "clienttype": 9,
        "config_params": {"client_dev_name": device, "lang_type": 0},
        "mappid": 10200,
        "mcode": mcode,
        "source_game_zone": "agame",
        "game_zone": "agame",
        **extra,
    }


def credentials_from(
    result: dict, mode: str, *, openid: str = "", access_token: str = ""
) -> Credentials:
    data = result.get("data") or {}
    info = data.get("login_info") or {}
    if result.get("result", 0) != 0 or info.get("result", 0) != 0:
        raise ShopError("游戏账号授权失败，请确认扫码账号已绑定国服无畏契约。")
    user_id = info.get("user_id")
    ticket = info.get("wt")
    if not user_id or not isinstance(ticket, str) or not ticket:
        raise ShopError("游戏接口未返回有效登录凭证，请重新扫码。")
    client_ticket = info.get("ct")
    client_ticket = client_ticket if isinstance(client_ticket, str) else ""
    return Credentials(
        str(user_id), ticket, mode, openid or str(info.get("openid") or ""),
        str(info.get("uin") or ""), access_token or str(info.get("access_token") or ""),
        client_ticket=client_ticket, refresh_at=renewal_time(info) if client_ticket else 0,
    )


def account_cookie(auth: Credentials, *, include_access_token: bool = False) -> str:
    token = auth.access_token if include_access_token else ""
    values = {"clientType": "9", "openid": auth.openid or "null", "access_token": token or "null",
              "userId": auth.user_id, "accountType": "5", "tid": auth.ticket}
    if auth.mode == "qq":
        values.update({"uin": f"o{auth.uin or '0'}", "appid": QQ_APP_ID, "acctype": "qc"})
    else:
        values.update({"appid": WX_APP_ID, "acctype": "wx"})
    if auth.temporary_ticket:
        values["ctt"] = auth.temporary_ticket
    if auth.session_key:
        values["sk"] = auth.session_key
    if any(any(char in value for char in ";\r\n") for value in values.values()):
        raise ShopError("登录凭证格式异常，请重新扫码。")
    return "; ".join(f"{key}={value}" for key, value in values.items())


def renewal_time(info: dict) -> int:
    try:
        span = int(info.get("refresh_wt_span") or 1800)
    except (TypeError, ValueError, OverflowError):
        span = 1800
    return int(time.time()) + max(300, span * 2 // 3)


async def renewal_post(
    session: aiohttp.ClientSession, path: str, auth: Credentials, payload: dict,
    response_cookies: dict[str, str] | None = None,
) -> dict:
    unavailable = "掌瓦登录续期暂时失败，请稍后重试。"
    try:
        result = await app_post(
            session, f"/go/auth/{path}{AUTH_ZONE}", payload,
            cookie=account_cookie(auth, include_access_token=True), response_cookies=response_cookies,
        )
    except aiohttp.ClientResponseError as error:
        if error.status in (401, 403):
            raise LoginExpired(LOGIN_EXPIRED_MESSAGE) from None
        raise ShopError(unavailable) from None
    except (aiohttp.ClientError, TimeoutError, ValueError):
        raise ShopError(unavailable) from None
    statuses = [str(result[key]) for key in ("result", "ret") if result.get(key) is not None]
    message = str(result.get("errMsg") or result.get("err_msg") or result.get("msg") or "").lower()
    if any(code in {"1001", "1003", "999999"} for code in statuses) or any(
        phrase in message for phrase in ("ticket expire", "auth web ticket fail", "登录失效")
    ):
        raise LoginExpired(LOGIN_EXPIRED_MESSAGE)
    if not statuses or any(code != "0" for code in statuses):
        raise ShopError(unavailable)
    data = result.get("data")
    return data if isinstance(data, dict) else {}


async def renew_client_ticket(session: aiohttp.ClientSession, auth: Credentials) -> Credentials:
    cookies: dict[str, str] = {}
    data = await renewal_post(session, "refresh_client_ticket", auth, {
        "config_params": {"lang_type": 0}, "ct": auth.client_ticket, "user_id": auth.user_id,
        "local_is_new_user": 0, "source_game_zone": "agame", "game_zone": "agame",
    }, cookies)
    info = data.get("ct_info", data)
    if isinstance(info, dict):
        client_ticket = info.get("ct")
        ticket = cookies.get("tid") or info.get("wt")
        if isinstance(client_ticket, str) and client_ticket and isinstance(ticket, str) and ticket:
            return replace(auth, client_ticket=client_ticket, ticket=ticket,
                           refresh_at=renewal_time(info), refresh_pending=True)
    raise ShopError("掌瓦续期未返回有效票据，请稍后重试。")


async def renew_access_token(session: aiohttp.ClientSession, auth: Credentials) -> Credentials:
    cookies: dict[str, str] = {}
    await renewal_post(session, "get_client_tmp_ticket", auth, {
        "config_params": {"lang_type": 0}, "ct": auth.client_ticket,
    }, cookies)
    auth = replace(auth, temporary_ticket=cookies.get("ctt") or auth.temporary_ticket,
                   session_key=cookies.get("sk") or auth.session_key)
    data = await renewal_post(session, "refresh_third_token", auth, {
        "type": "qc" if auth.mode == "qq" else "wx", "uuid": auth.user_id, "openid": auth.openid,
        "source_game_zone": "agame", "game_zone": "agame",
    })
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise ShopError("掌瓦续期未返回有效令牌，请稍后重试。")
    return replace(auth, access_token=token, refresh_pending=False)


def parse_shop(result: dict) -> list[Skin]:
    code = str(result.get("result"))
    message = str(result.get("errMsg") or result.get("msg") or "").lower()
    if code in {"1001", "1003", "999999"} or any(
        fragment in message for fragment in ("ticket expire", "auth web ticket fail")
    ):
        raise LoginExpired(LOGIN_EXPIRED_MESSAGE)
    if code != "0":
        raise ShopResponseError(code)
    data = result["data"]
    if isinstance(data, list):
        data = data[0] if data else None
    if data is None:
        return []
    goods = data.get("list", [])
    if not isinstance(goods, list):
        raise ValueError("Invalid shop list")
    return [
        Skin(
            name=str(item["goods_name"]),
            price=str(item.get("rmb_price") or ""),
            image_url=str(item.get("goods_pic") or ""),
            background_url=str(item.get("bg_image") or ""),
            quality=str(item.get("quality") or "").strip().lower(),
            likes=str(item["like_num"]).strip() if item.get("like_num") is not None else "",
        )
        for item in goods if isinstance(item, dict) and item.get("goods_name")
    ]


async def fetch_shop(
    auth: Credentials, timeout: int = 8, *, retry_count: int = 2, retry_interval: int | None = None,
) -> list[Skin]:
    cookie = account_cookie(auth, include_access_token=bool(auth.temporary_ticket or auth.session_key))
    async with client(timeout=timeout) as session:
        for attempt in range(retry_count + 1):
            try:
                result = await app_post(session, "/go/mlol_store/agame/user_store",
                                        {"_t": int(time.time())}, cookie=cookie)
                return parse_shop(result)
            except ShopResponseError:
                if retry_interval is None or attempt == retry_count:
                    raise
            except (aiohttp.ClientError, TimeoutError):
                if attempt == retry_count:
                    raise ShopError("商店连接失败，请稍后重试。") from None
            await asyncio.sleep(1 if retry_interval is None else retry_interval)
