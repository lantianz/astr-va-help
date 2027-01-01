from __future__ import annotations

import asyncio
import hashlib
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TypeVar
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from astrbot.api import logger
from astrbot.api.event import MessageChain
from pydantic import BaseModel, Field

from .career import Profile
from .client import (
    LOGIN_EXPIRED_MESSAGE, Credentials, LoginExpired, ShopError, Skin, client, fetch_shop,
    renew_access_token, renew_client_ticket,
)

T = TypeVar("T")

NEED_LOGIN = "请先私聊机器人发送 /瓦 绑定，微信区使用 /瓦 绑定微信。"
MONITOR_HELP = "/瓦 监控 添加或删除 皮肤名\n/瓦 监控 列表、查询、开启或关闭"
DAILY_SHOP_ZONE = ZoneInfo("Asia/Shanghai")
CLOCK_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def identity(*parts: str) -> str:
    return hashlib.sha256(repr(tuple(map(str, parts))).encode()).hexdigest()


class Account(BaseModel):
    credentials: Credentials
    nickname: str
    profile: Profile | None = None
    share_career: bool = False
    share_shop: bool = True
    watchlist: list[str] = Field(default_factory=list)
    notify: str = ""
    daily_shop_origin: str = ""
    binding_id: str = ""

    def same_binding(self, other: Account) -> bool:
        if self.binding_id or other.binding_id:
            return self.binding_id == other.binding_id
        return self.credentials == other.credentials

    def check(self, other: bool, shop: bool = False) -> None:
        if other and not (self.share_shop if shop else self.share_career):
            command = "商店" if shop else "战绩"
            raise ShopError(f"对方尚未共享{command}，可由本人私聊发送 /瓦 共享 {command} 公开。")


class Accounts:
    def __init__(self, path: Path):
        self.path = path
        self.lock = asyncio.Lock()
        self.refresh_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def open(self):
        self.db = await aiosqlite.connect(self.path, isolation_level=None)
        await self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS members (
                room TEXT, account TEXT REFERENCES accounts(id) ON DELETE CASCADE,
                PRIMARY KEY (room, account)
            );
        """)
        self.path.chmod(0o600)

    async def load(self, key: str) -> Account | None:
        rows = await self.db.execute_fetchall("SELECT data FROM accounts WHERE id=?", (key,))
        return Account.model_validate_json(rows[0][0]) if rows else None

    async def require(self, key: str, other: bool = False, shop: bool = False) -> Account:
        account = await self.load(key)
        if not account:
            raise ShopError("对方还没有绑定瓦助手。" if other else NEED_LOGIN)
        account.check(other, shop)
        return account

    async def validate(self, key: str, account: Account, other: bool, shop: bool = False) -> Account:
        current = await self.require(key, other, shop)
        if not current.same_binding(account):
            raise ShopError("账号已经重新绑定，请重新查询。")
        return current

    async def request(
        self, key: str, account: Account, operation: Callable[[Credentials], Awaitable[T]],
        timeout: int, *, other: bool = False, shop: bool = False,
    ) -> T:
        current = await self.validate(key, account, other, shop)
        try:
            return await operation(current.credentials)
        except LoginExpired:
            if not current.credentials.client_ticket:
                raise
        await self.refresh(key, current, timeout, expired=current.credentials)
        current = await self.validate(key, account, other, shop)
        return await operation(current.credentials)

    async def refresh(
        self, key: str, account: Account, timeout: int, *, expired: Credentials | None = None,
    ) -> None:
        lock = self.refresh_locks.setdefault(key, asyncio.Lock())
        async with lock:
            current = await self.validate(key, account, False)
            auth = current.credentials
            if not auth.client_ticket:
                raise LoginExpired(LOGIN_EXPIRED_MESSAGE)
            if not auth.refresh_pending:
                if expired is None and auth.refresh_at > time.time():
                    return
                if expired is not None and auth != expired:
                    return
            async with client(timeout) as session:
                if not auth.refresh_pending:
                    auth = await renew_client_ticket(session, auth)
                    # Retain the rotated ticket if the remaining requests fail.
                    current = await self.save_credentials(key, current, auth)
                renewed = await renew_access_token(session, auth)
                await self.save_credentials(key, current, renewed)

    async def save_credentials(self, key: str, account: Account, auth: Credentials) -> Account:
        async with self.lock:
            current = await self.validate(key, account, False)
            current.credentials = auth
            await self.save(key, current)
            return current

    async def save(self, key: str, account: Account):
        await self.db.execute(
            "INSERT INTO accounts VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (key, account.model_dump_json()),
        )

    async def delete(self, key: str):
        await self.db.execute("DELETE FROM accounts WHERE id=?", (key,))

    async def remember_member(self, room: str, key: str):
        await self.db.execute(
            "INSERT OR IGNORE INTO members SELECT ?, id FROM accounts WHERE id=?", (room, key)
        )

    async def by_name(self, room: str, name: str) -> str:
        rows = await self.db.execute_fetchall(
            "SELECT id FROM accounts JOIN members ON account=id WHERE room=? "
            "AND json_extract(data, '$.nickname')=? COLLATE NOCASE", (room, name),
        )
        if not rows:
            raise ShopError("未在本群找到该昵称。请直接 @ 群友，或让对方先在本群使用一次 /瓦 昵称。")
        if len(rows) > 1:
            raise ShopError("本群有同名玩家，请直接 @ 其中一位。")
        return rows[0][0]

    async def subscribed(self) -> list[str]:
        rows = await self.db.execute_fetchall("SELECT id FROM accounts WHERE json_extract(data, '$.notify') != ''")
        return [row[0] for row in rows]

    async def daily_shop_subscribers(self) -> list[str]:
        rows = await self.db.execute_fetchall(
            "SELECT id FROM accounts WHERE json_extract(data, '$.daily_shop_origin') != ''"
        )
        return [row[0] for row in rows]

    async def due_for_refresh(self) -> list[str]:
        rows = await self.db.execute_fetchall(
            "SELECT id FROM accounts WHERE json_extract(data, '$.credentials.client_ticket') != '' "
            "AND (json_extract(data, '$.credentials.refresh_pending') = 1 "
            "OR json_extract(data, '$.credentials.refresh_at') <= ?)", (int(time.time()),),
        )
        return [row[0] for row in rows]


def skin_list(skins: list[Skin]) -> str:
    return "\n".join(f"• {skin.name}  {skin.price}".rstrip() for skin in skins)


def matches(skins: list[Skin], items: list[str]) -> list[Skin]:
    names = ["".join(item.casefold().split()) for item in items]
    hits = []
    for skin in skins:
        label = "".join(skin.name.casefold().split())
        if label and any(name in label or label in name for name in names):
            hits.append(skin)
    return hits


class Monitor:
    def __init__(self, accounts: Accounts, context, config: dict, timeout: int):
        self.accounts = accounts
        self.context = context
        self.timeout = timeout
        self.time = config.get("monitor_time", "08:01")
        self.zone = config.get("timezone", "Asia/Shanghai")
        push = config.get("daily_shop_push")
        if not isinstance(push, dict):
            push = {}
        self.push_time = push.get("time", "08:01")
        if not isinstance(self.push_time, str) or not CLOCK_TIME.fullmatch(self.push_time):
            logger.warning("瓦助手商店推送时间格式有误，使用默认时间 08:01。")
            self.push_time = "08:01"
        self.push_retry_count = push.get("retry_count", 2)
        if type(self.push_retry_count) is not int or self.push_retry_count < 0:
            logger.warning("瓦助手商店推送重试次数无效，使用默认值 2。")
            self.push_retry_count = 2
        self.push_retry_interval = push.get("retry_interval", 15)
        if type(self.push_retry_interval) is not int or self.push_retry_interval < 0:
            logger.warning("瓦助手商店推送重试间隔无效，使用默认值 15 秒。")
            self.push_retry_interval = 15
        self.scheduler = None

    def start(self, push_daily_shops: Callable[[], Coroutine[None, None, None]]):
        self.scheduler = AsyncIOScheduler(timezone=DAILY_SHOP_ZONE)
        hour, minute = map(int, self.push_time.split(":"))
        self.scheduler.add_job(push_daily_shops, "cron", hour=hour, minute=minute, misfire_grace_time=60)
        self.scheduler.add_job(self.refresh_accounts, "interval", minutes=5)
        try:
            if not CLOCK_TIME.fullmatch(self.time):
                raise ValueError
            timezone = ZoneInfo(self.zone)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            logger.warning("瓦助手监控时间或时区有误，请检查插件配置。")
        else:
            hour, minute = map(int, self.time.split(":"))
            self.scheduler.add_job(
                self.run, "cron", id="skin_monitor", hour=hour, minute=minute,
                timezone=timezone, misfire_grace_time=300,
            )
        self.scheduler.start()

    async def refresh_accounts(self):
        for key in await self.accounts.due_for_refresh():
            try:
                account = await self.accounts.load(key)
                if account and account.credentials.client_ticket:
                    await self.accounts.refresh(key, account, self.timeout)
            except LoginExpired:
                continue
            except Exception as error:
                logger.warning("瓦助手登录续期失败（%s）", type(error).__name__)

    async def run(self):
        for key in await self.accounts.subscribed():
            try:
                account = await self.accounts.load(key)
                if not account or not account.notify or not account.watchlist:
                    continue
                skins = await self.accounts.request(
                    key, account, partial(fetch_shop, timeout=self.timeout), self.timeout,
                )
                current = await self.accounts.validate(key, account, False)
                hits = matches(skins, current.watchlist)
                if hits and current.notify == account.notify:
                    today = datetime.now(ZoneInfo(self.zone)).date()
                    text = f"{today} 商店监控命中\n{skin_list(hits)}\n发送 /瓦 商店 查看全部商品。"
                    await self.context.send_message(current.notify, MessageChain().message(text))
            except LoginExpired:
                continue
            except Exception as error:
                logger.warning("瓦助手监控失败（%s）", type(error).__name__)

    async def handle(self, key: str, argument: str, private_origin: str) -> str:
        parts = argument.split(maxsplit=1)
        action = parts[0] if parts else ""
        item = parts[1].strip(' "“”') if len(parts) > 1 else ""
        if action == "查询" and not item:
            account = await self.accounts.require(key)
            if not account.watchlist:
                return "监控列表为空。发送 /瓦 监控 添加 皮肤名。"
            skins = await self.accounts.request(
                key, account, partial(fetch_shop, timeout=self.timeout), self.timeout,
            )
            current = await self.accounts.validate(key, account, False)
            hits = matches(skins, current.watchlist)
            return f"今日监控命中\n{skin_list(hits)}" if hits else "今日没有监控商品上架。"
        async with self.accounts.lock:
            account = await self.accounts.require(key)
            if action in {"", "状态"}:
                status = "已开启" if account.notify else "已关闭"
                return f"{MONITOR_HELP}\n当前{status}，每天 {self.time}（{self.zone}）检查。"
            if action == "列表":
                return "\n".join(f"• {name}" for name in account.watchlist) or "监控列表为空。"
            if action in {"添加", "删除"}:
                if not 1 <= len(item) <= 80 or len(item.splitlines()) != 1:
                    return "请输入 1 至 80 个字符的皮肤名称。"
                if action == "添加":
                    if item in account.watchlist:
                        return f"已在监控列表中：{item}"
                    if len(account.watchlist) >= 50:
                        return "监控列表最多保存 50 项，请先删除一项。"
                    account.watchlist.append(item)
                else:
                    if item not in account.watchlist:
                        return f"监控列表中没有：{item}"
                    account.watchlist.remove(item)
                result = f"已{action}监控：{item}"
            elif action in {"开启", "关闭"} and not item:
                if action == "开启" and not private_origin:
                    return "请私聊机器人发送 /瓦 监控 开启，通知会发到该私聊。"
                if action == "开启" and (not self.scheduler or not self.scheduler.get_job("skin_monitor")):
                    return "监控时间或时区有误，请联系管理员。"
                account.notify = private_origin if action == "开启" else ""
                result = f"自动监控已{action}。"
            else:
                return MONITOR_HELP
            await self.accounts.save(key, account)
            return result
