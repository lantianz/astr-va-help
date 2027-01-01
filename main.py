from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from uuid import uuid4

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star, StarTools

from .valorant.accounts import DAILY_SHOP_ZONE, Account, Accounts, Monitor, identity, skin_list
from .valorant.assistant import Assistant, comparison, simulate
from .valorant.cards import shop_card
from .valorant.career import DEFAULT_MATCHES, MAX_MATCHES, load_career, summarize
from .valorant.chart import render_report
from .valorant.client import LoginExpired, ShopError, ShopResponseError, Skin, client, fetch_shop
from .valorant.intent import COMMANDS, HELP, Conversation, bot_identity, mentions, parse_command, plain_text
from .valorant.login import LOGIN_MODES, QQ_CALLBACK, QR_SECONDS, QQLogin, WeChatLogin
from .valorant.report import compact_summary, profile_status, report_text

READ_ACTIONS = {"状态", "战绩", "锐评", "商店", "pk"}
PRIVATE_ACTIONS = {"绑定", "同步", "解绑", "共享", "商店推送"}


async def send_card(send: Callable[[MessageChain], Awaitable[bool | None]], image: bytes, fallback: str) -> bool:
    if image:
        try:
            if await send(MessageChain([Image.fromBytes(image)])) is not False:
                return True
        except Exception as error:
            logger.warning("瓦助手图片发送失败（%s）", type(error).__name__)
    if await send(MessageChain().message(fallback)) is False:
        logger.warning("瓦助手消息发送失败，未找到对应的消息平台。")
        return False
    return True


class VaHelp(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.timeout = max(1, int(config.get("api_timeout", 12)))
        self.accounts = Accounts(StarTools.get_data_dir("astrbot_plugin_va_help") / "accounts.sqlite3")
        self.monitor = Monitor(self.accounts, context, config, self.timeout)
        self.assistant = Assistant(context, config)
        self.logins = {}
        self.busy = set()

    async def initialize(self):
        await self.accounts.open()
        self.monitor.start(self.push_daily_shops)

    async def terminate(self):
        self.logins.clear()
        if self.monitor.scheduler:
            self.monitor.scheduler.shutdown(wait=False)
        await self.accounts.db.close()

    @filter.llm_tool(name="va_help_my_stats")
    async def my_stats(self, event: AstrMessageEvent) -> str:
        """只在提问者明确要求结合本人无畏契约国服战绩解答具体问题时调用，例如选择英雄、地图短板。只读本人，不查询群友。"""
        if not self.config.get("semantic", True) or not event.get_sender_id() or mentions(event):
            return "请使用 /瓦 战绩 [场次] [@群友] 查询。"
        scope = identity(event.get_platform_id(), bot_identity(event))
        key = identity(scope, event.get_sender_id())
        if key in self.busy:
            return "本人战绩查询中，请稍后再试。"
        self.busy.add(key)
        try:
            account = await self.accounts.require(key)
            profile, matches, details = await self.accounts.request(
                key, account, partial(load_career, count=DEFAULT_MATCHES, details=False, timeout=self.timeout),
                self.timeout,
            )
            await self.accounts.validate(key, account, False)
            return json.dumps({"tier": profile.tier, **summarize(matches, details)}, ensure_ascii=False)
        except ShopError as error:
            return str(error)
        except Exception as error:
            logger.warning("读取本人战绩失败（%s）", type(error).__name__)
            return "无法获取本人战绩，请稍后重试。"
        finally:
            self.busy.discard(key)

    @filter.command("瓦", alias={"/瓦"})
    async def command(self, event: AstrMessageEvent):
        """国服无畏契约助手，发送 /瓦 帮助 查看完整命令。"""
        await self.handle(event, command=True)

    @filter.custom_filter(Conversation)
    async def conversation(self, event: AstrMessageEvent):
        """识别紧凑指令与自然语言请求。"""
        await self.handle(event, command=False)

    async def handle(self, event: AstrMessageEvent, command: bool):
        queried_at = datetime.now(DAILY_SHOP_ZONE)
        sender = str(event.get_sender_id() or "")
        if not sender or sender == str(event.get_self_id()):
            return
        text = event.get_extra("va_fragment") or plain_text(event)
        tagged = mentions(event)
        images = [part for part in event.get_messages() if isinstance(part, Image)]
        try:
            if command or (text.startswith(("/瓦", "瓦")) and parse_command(text)[0] in COMMANDS):
                action, arg = parse_command(text)
            elif images and self.config.get("vision_provider"):
                action, arg = "识图", text
            else:
                intent = await self.assistant.classify(event, text, bool(tagged))
                if not intent:
                    return
                action, arg = intent
            event.stop_event()
            if len(tagged) > 1 or "all" in tagged or tagged and event.is_private_chat():
                raise ShopError("请在群里一次只 @ 一位群友。")
            if tagged and action not in READ_ACTIONS:
                raise ShopError("该操作只适用于本人，请移除群友的 @ 后重试。")
            if action in PRIVATE_ACTIONS and not event.is_private_chat():
                raise ShopError(f"请私聊机器人执行 /瓦 {action}。")
            if not event.is_private_chat() and not event.get_group_id():
                raise ShopError("当前平台未提供群标识，无法完成查询。")
            scope = identity(event.get_platform_id(), bot_identity(event))
            owner = identity(scope, sender)
            room = identity(scope, event.get_group_id())
            if not event.is_private_chat():
                await self.accounts.remember_member(room, owner)
            target = identity(scope, tagged[0]) if tagged else owner
            if action == "pk":
                if not self.config.get("allow_pk", True):
                    raise ShopError("PK 已关闭。")
                if event.is_private_chat() or (not tagged and not arg):
                    raise ShopError("请在群里发送 /瓦 PK @群友 或 /瓦 PK 昵称。")
                if not tagged:
                    target = await self.accounts.by_name(room, arg)
                if target == owner:
                    raise ShopError("请选另一位群友 PK。")
            if action in READ_ACTIONS and "@" in arg and not tagged:
                raise ShopError("未收到群友标识，请使用聊天软件的 @ 功能选择一位成员。")
            result = await self.dispatch(event, action, arg, owner, target, images, queried_at)
        except LoginExpired:
            result = "掌瓦登录已过期，请账号本人私聊机器人重新扫码绑定。"
        except ShopError as error:
            result = str(error)
        except Exception as error:
            logger.warning("瓦助手请求失败（%s）", type(error).__name__)
            result = "暂时无法完成操作，请稍后重试。"
        event.stop_event()
        if result:
            await event.send(MessageChain().message(result))

    async def dispatch(self, event, action, arg, owner, target, images, queried_at):
        if action == "帮助":
            return HELP
        if action == "识图":
            return await self.assistant.inspect(event, images, arg)
        if action == "绑定":
            return await self.bind(event, owner, arg)
        if action == "解绑" and not arg:
            async with self.accounts.lock:
                self.logins.pop(owner, None)
                await self.accounts.delete(owner)
            return "已清除本人绑定、昵称、共享、监控和商店推送设置。"
        if action in {"共享", "昵称"}:
            return await self.settings(owner, action, arg)
        if action == "监控":
            origin = event.unified_msg_origin if event.is_private_chat() else ""
            return await self.monitor.handle(owner, arg, origin)
        if action == "商店推送":
            return await self.shop_push_settings(owner, arg, event.unified_msg_origin)
        if action == "商店" and not arg:
            return await self.shop(event, target, target != owner, queried_at)
        if action in {"战绩", "锐评", "同步", "状态", "pk", "开一局"}:
            if action in {"状态", "同步", "开一局"} and arg:
                return HELP
            count = DEFAULT_MATCHES
            if action in {"战绩", "锐评"} and arg:
                if not re.fullmatch(r"[0-9]{1,2}", arg) or not 1 <= int(arg) <= MAX_MATCHES:
                    return f"用法：/瓦 {action} [1–{MAX_MATCHES}] [@群友]"
                count = int(arg)
            keys = {target, owner} if action == "pk" else {target}
            if self.busy.intersection(keys):
                return "该账号已有战绩查询正在进行，请稍后再试。"
            self.busy.update(keys)
            try:
                if action == "pk":
                    return await self.duel(event, owner, target)
                return await self.career(event, action, target, target != owner, count)
            finally:
                self.busy.difference_update(keys)
        return "没认出这条指令。发送 /瓦 帮助 查看用法。"

    async def bind(self, event, key, arg):
        mode = LOGIN_MODES.get((arg or self.config.get("default_login_mode", "qq")).lower())
        if not mode:
            return "请使用 /瓦 绑定 qq 或 /瓦 绑定 wx。"
        if key in self.logins:
            return "扫码请求正在等待确认，请使用上一张二维码。"
        request = object()
        self.logins[key] = request
        try:
            async with client(self.timeout) as session:
                if mode == "qq":
                    login = QQLogin(session, self.config.get("login_callback_url") or QQ_CALLBACK,
                                    self.config.get("login_u1_url") or QQ_CALLBACK)
                else:
                    login = WeChatLogin(session)
                image = await login.image()
                if self.logins.get(key) is not request:
                    return
                label = "QQ" if mode == "qq" else "微信"
                hint = f"请在 {QR_SECONDS} 秒内用{label}扫码确认。新绑定默认允许群友查看商店，战绩默认私密。"
                await event.send(MessageChain([Image.fromBytes(image)]).message(hint))
                credentials = await login.wait()
            async with self.accounts.lock:
                if self.logins.get(key) is not request:
                    return
                account = await self.accounts.load(key)
                if not account or (account.credentials.user_id, account.credentials.mode) != (credentials.user_id, mode):
                    account = Account(credentials=credentials, nickname=(event.get_sender_name() or "玩家")[:16])
                account.credentials = credentials
                account.binding_id = uuid4().hex
                await self.accounts.save(key, account)
            return "绑定成功。发送 /瓦 商店、/瓦 战绩 或 /瓦 帮助。私聊 /瓦 共享 商店 私密 可关闭商店共享。"
        except (TimeoutError, ShopError) as error:
            if self.logins.get(key) is request:
                return str(error) if isinstance(error, ShopError) else "扫码超时，请重新发送 /瓦 绑定。"
        finally:
            if self.logins.get(key) is request:
                self.logins.pop(key)

    async def settings(self, owner, action, arg):
        async with self.accounts.lock:
            account = await self.accounts.require(owner)
            if action == "昵称":
                if not arg:
                    return f"当前 PK 昵称：{account.nickname}"
                if len(arg) > 16 or len(arg.splitlines()) != 1:
                    return "昵称限 1 至 16 个字符。"
                account.nickname = arg
                result = f"PK 昵称已改为 {arg}。"
            elif not arg:
                return (f"战绩：{'公开' if account.share_career else '私密'}\n"
                        f"商店：{'公开' if account.share_shop else '私密'}")
            else:
                match = re.fullmatch(r"(战绩|商店)\s*(公开|私密)", arg)
                if not match:
                    return "用法：/瓦 共享 战绩或商店 公开或私密"
                if match[1] == "战绩":
                    account.share_career = match[2] == "公开"
                else:
                    account.share_shop = match[2] == "公开"
                result = f"{match[1]}已设为{match[2]}。"
            await self.accounts.save(owner, account)
            return result

    async def shop_push_settings(self, owner: str, action: str, origin: str) -> str:
        if action not in {"", "状态", "开启", "关闭"}:
            return "用法：/瓦 商店推送 开启、关闭或状态"
        async with self.accounts.lock:
            account = await self.accounts.require(owner)
            if action in {"开启", "关闭"}:
                account.daily_shop_origin = origin if action == "开启" else ""
                await self.accounts.save(owner, account)
            if account.daily_shop_origin:
                return f"商店推送已开启，每天北京时间 {self.monitor.push_time} 开始查询并私聊发送今日商店。"
            return "商店推送已关闭。发送 /瓦 商店推送 开启 可订阅。"

    async def push_daily_shops(self):
        queried_at = datetime.now(DAILY_SHOP_ZONE)
        limit = asyncio.Semaphore(4)

        async def push(key: str):
            async with limit:
                await self.push_daily_shop(key, queried_at)

        keys = await self.accounts.daily_shop_subscribers()
        await asyncio.gather(*(push(key) for key in keys))

    async def push_daily_shop(self, key: str, queried_at: datetime):
        account = None
        failure = "今日商店推送失败，请稍后发送 /瓦 商店 手动查询。"
        try:
            account = await self.accounts.load(key)
            if not account or not account.daily_shop_origin:
                return
            skins = await self.accounts.request(
                key, account, partial(fetch_shop, timeout=self.timeout, retry_count=self.monitor.push_retry_count,
                                      retry_interval=self.monitor.push_retry_interval), self.timeout,
            )
            image, text = await self.shop_content(key, account, skins, queried_at)
            origin = await self.current_shop_push_origin(key, account)
            if not origin or await send_card(partial(self.context.send_message, origin), image, text):
                return
        except LoginExpired:
            logger.info("瓦助手跳过每日商店推送，掌瓦登录已过期。")
            failure = "今日商店推送失败，掌瓦登录已过期，请私聊发送 /瓦 绑定 重新扫码。"
        except ShopResponseError as error:
            logger.warning("瓦助手每日商店推送失败，商店接口返回错误（结果码 %s）", error.code)
        except ShopError as error:
            logger.warning("瓦助手每日商店推送失败（%s）", error)
        except Exception as error:
            logger.warning("瓦助手每日商店推送失败（%s）", type(error).__name__)

        if not account or not account.daily_shop_origin:
            return
        try:
            origin = await self.current_shop_push_origin(key, account)
            if origin and not await self.context.send_message(origin, MessageChain().message(failure)):
                logger.warning("瓦助手商店推送失败通知未发出，未找到对应的消息平台。")
        except Exception as error:
            logger.warning("瓦助手商店推送失败通知未发出（%s）", type(error).__name__)

    async def current_shop_push_origin(self, key: str, account: Account) -> str:
        current = await self.accounts.load(key)
        if (current and current.daily_shop_origin == account.daily_shop_origin
                and current.same_binding(account)):
            return current.daily_shop_origin
        return ""

    async def shop(self, event, target, other, queried_at: datetime):
        account = await self.accounts.require(target, other, shop=True)
        skins = await self.accounts.request(
            target, account, partial(fetch_shop, timeout=self.timeout), self.timeout, other=other, shop=True,
        )
        if not skins:
            return "今日商店暂无商品。"
        image, text = await self.shop_content(target, account, skins, queried_at, other=other)
        await self.accounts.validate(target, account, other, shop=True)
        await send_card(event.send, image, text)

    async def shop_content(
        self, key: str, account: Account, skins: list[Skin], queried_at: datetime, *, other: bool = False,
    ) -> tuple[bytes, str]:
        if not skins:
            return b"", "今日商店暂无商品。"
        name = account.profile.name if account.profile else ""
        if not name:
            try:
                async with asyncio.timeout(4):
                    current = await self.accounts.validate(key, account, other, shop=True)
                    profile, _, _ = await load_career(current.credentials, 0, timeout=self.timeout)
                    name = profile.name
            except Exception as error:
                logger.info("商店角色名暂不可用（%s）", type(error).__name__)
        try:
            image = await shop_card(skins, queried_at, name)
        except Exception as error:
            logger.warning("商店图片生成失败（%s）", type(error).__name__)
            image = b""
        return image, f"{queried_at:%Y-%m-%d %H:%M} 每日商店  {name}\n{skin_list(skins)}"

    async def career(self, event, action, target, other, count):
        account = await self.accounts.require(target, other)
        if action == "同步":
            count = 20
        elif action == "状态":
            count = 0
        profile, matches, details = await self.accounts.request(
            target, account, partial(load_career, count=count, details=action in {"战绩", "锐评"},
                                     timeout=self.timeout), self.timeout, other=other,
        )
        stats = summarize(matches, details)
        async with self.accounts.lock:
            current = await self.accounts.validate(target, account, other)
            if count and action != "开一局":
                profile.summary = compact_summary(stats)
            elif current.profile:
                profile.summary = current.profile.summary
            current.profile = profile
            await self.accounts.save(target, current)
        if action in {"状态", "同步"}:
            return profile_status(profile, "已同步" if count else "无畏契约账号 · 登录正常")
        if action == "开一局":
            setup = simulate(stats)
            story = await self.assistant.comment(event, action, setup)
            await self.accounts.validate(target, account, other)
            summary = "  ·  ".join(f"{key} {value}" for key, value in setup.items())
            return f"竞技推演 · 虚构对局\n{summary}\n\n{story}".rstrip()
        if not matches:
            return "暂无近期竞技或匹配记录。"
        analysis = await self.assistant.comment(event, action, {**stats, "tier": profile.tier})
        if action == "锐评":
            await self.accounts.validate(target, account, other)
            return analysis or compact_summary(stats) + "\n锐评暂不可用，请检查会话模型。"
        try:
            image = await asyncio.to_thread(render_report, profile, stats, analysis)
        except Exception as error:
            logger.warning("战报图片生成失败（%s）", type(error).__name__)
            image = b""
        await self.accounts.validate(target, account, other)
        await send_card(event.send, image, report_text(profile, stats, analysis))

    async def duel(self, event, owner, target):
        accounts = [await self.accounts.require(owner), await self.accounts.require(target, True)]
        lookup = partial(load_career, count=DEFAULT_MATCHES, details=False, timeout=self.timeout)
        results = await asyncio.gather(
            self.accounts.request(owner, accounts[0], lookup, self.timeout),
            self.accounts.request(target, accounts[1], lookup, self.timeout, other=True),
        )
        players = []
        for account, (profile, matches, _) in zip(accounts, results, strict=True):
            if not matches:
                return "双方都需要有近期竞技或匹配记录才能 PK。"
            players.append({"name": account.nickname, "tier": profile.tier, **summarize(matches, 0)})
        if players[0]["name"] == players[1]["name"]:
            for player, (profile, _, _) in zip(players, results, strict=True):
                player["name"] = profile.name or player["name"]
        await self.accounts.validate(target, accounts[1], True)
        await self.accounts.validate(owner, accounts[0], False)
        comment = await self.assistant.comment(event, "pk", players)
        await self.accounts.validate(target, accounts[1], True)
        await self.accounts.validate(owner, accounts[0], False)
        return f"{comparison(players)}\n\n{comment}".rstrip()
