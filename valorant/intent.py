from __future__ import annotations

import json
import re
from time import monotonic

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import At, Image, Plain

from .client import ShopError

HELP = """瓦助手 · 国服无畏契约
/瓦 绑定 [qq|wx]  私聊扫码
/瓦 状态 [@群友]  角色和段位
/瓦 商店 [@群友]  每日皮肤
/瓦 翻牌 [开|关]  商店翻牌，默认开，省略参数查看状态
/瓦 战绩 [1–50] [@群友]  图表战报
/瓦 锐评 [场次] [@群友]  AI 点评
/瓦 PK @群友 或 /瓦 PK 昵称
/瓦 开一局  推演竞技对局
/瓦 昵称 [名字]  查看或修改昵称
/瓦 监控 添加 皮肤名、删除 皮肤名
/瓦 监控 列表、查询、开启、关闭
/瓦 识图 [问题]  附一张或多张截图
私聊管理
/瓦 同步  同步角色及最近 20 场
/瓦 共享 战绩 公开 或 私密
/瓦 共享 商店 公开 或 私密
/瓦 解绑  清除绑定和监控"""
ALIASES = {
    "每日商店": "商店", "商店监控": "监控", "战报": "战绩", "对战": "pk", "清除": "解绑",
    "开局": "开一局", "来一局": "开一局", "help": "帮助", "菜单": "帮助",
}
COMMANDS = {"帮助", "绑定", "绑定微信", "qq", "wx", "微信", "解绑", "状态", "同步", "共享", "商店",
            "翻牌", "战绩", "锐评", "开一局", "pk", "昵称", "监控", "识图", *ALIASES}
TOPIC = re.compile(r"无畏契约|瓦罗兰特|瓦洛兰特|valorant|瓦(?:店|的|里|今天|最近|出|刷|助手)|打瓦|绑定国服|战绩|战报|近.{0,4}[场把局]|"
                   r"商店|刷.{0,3}(?:皮肤|什么|啥)|皮肤|监控|开一局|锐评|段位|胜率|爆头率|掌瓦|[kK][dD][aA]|\bpk\b", re.I)
QUESTION = re.compile(r"(?:这|看|识别|截图|图里|图片|能看清|多少|什么|啥)")
INTENT_PROMPT = """判断用户是否明确请求操作无畏契约国服插件。只输出 JSON 对象，闲聊、其他游戏、无关问题、否定请求或含糊时输出 {}。
格式 {"action":"战绩","arg":"10","target":"self"}。action 仅限 战绩、商店、状态、锐评、开一局、pk、帮助、绑定、同步、监控、昵称、共享、解绑。
战绩或锐评 arg 仅填场数（汉字转数字），未指定填空串。商店含查今天刷了什么。绑定 arg 为 qq 或 wx。监控 arg 为 列表、查询、开启、关闭、添加 皮肤名 或 删除 皮肤名。共享 arg 为 战绩 公开、商店 私密 等。昵称或 pk 的 arg 可填原文昵称。其余填空串。
查询他人时 target=other，否则 self。询问用法输出帮助。要求结合个人数据回答具体问题时输出 {}，由对话工具回答。只解析最后的明确请求。"""


def plain_text(event: AstrMessageEvent) -> str:
    messages = event.get_messages()
    if any(isinstance(part, Plain) for part in messages):
        return " ".join(part.text for part in messages if isinstance(part, Plain)).strip()
    return "" if any(isinstance(part, At) for part in messages) else event.get_message_str().strip()


def bot_identity(event: AstrMessageEvent) -> str:
    if event.get_platform_name() == "qq_official":
        return "qq_official"
    return str(event.get_self_id())


def mentions(event: AstrMessageEvent) -> list[str]:
    excluded = {str(event.get_self_id()), "qq_official", "unknown_selfid", ""}
    tagged = [str(part.qq) for part in event.get_messages() if isinstance(part, At)]
    if event.get_platform_name() == "qq_official":
        raw = getattr(event.message_obj, "raw_message", None)
        for user in getattr(raw, "mentions", None) or []:
            if getattr(user, "is_you", False) or getattr(user, "bot", False):
                continue
            member = getattr(user, "member_openid", None) or getattr(user, "id", None)
            if member:
                tagged.append(str(member))
    return list(dict.fromkeys(user for user in tagged if user not in excluded))


def parse_command(text: str) -> tuple[str, str]:
    parts = text.removeprefix("/").removeprefix("瓦").strip().split(maxsplit=1)
    action = parts[0].lower() if parts else "帮助"
    arg = parts[1].strip() if len(parts) > 1 else ""
    if action in {"绑定微信", "微信", "wx", "qq"}:
        return "绑定", "qq" if action == "qq" else "wx"
    if action == "同步" and arg in {"公开", "私密"}:
        return "共享", f"战绩 {arg}"
    return ALIASES.get(action, action), arg


class Conversation(filter.CustomFilter):
    def __init__(self, raise_error=True):
        super().__init__(raise_error)
        self.fragments = {}

    def filter(self, event: AstrMessageEvent, cfg) -> bool:
        text = plain_text(event)
        if event.is_at_or_wake_command and re.match(r"^/?瓦(?:\s|$)", event.get_message_str().strip()):
            return False
        if text.startswith(("/瓦", "瓦")) and parse_command(text)[0] in COMMANDS:
            return event.is_at_or_wake_command or text.startswith("/")
        if text.startswith("/") or len(text) > 400:
            return False
        group = (event.get_platform_id(), bot_identity(event), event.get_group_id(), event.get_sender_id())
        now = monotonic()
        if not event.is_at_or_wake_command:
            if (event.get_group_id() and text and len(text) <= 160 and TOPIC.search(text)
                    and all(isinstance(part, Plain) for part in event.get_messages())):
                lines = self.fragments.pop(group, [])
                if len(self.fragments) >= 256:
                    self.fragments.pop(next(iter(self.fragments)))
                self.fragments[group] = (lines + [(now, text)])[-3:]
            return False
        if event.get_group_id():
            lines = self.fragments.pop(group, [])
            if not text and any(isinstance(part, At) and str(part.qq) == str(event.get_self_id())
                                for part in event.get_messages()):
                text = "\n".join(line for stamp, line in lines if now - stamp <= 90)
                event.set_extra("va_fragment", text)
        images = any(isinstance(part, Image) for part in event.get_messages())
        return bool(TOPIC.search(text) or images and (not text or QUESTION.search(text)))


def semantic_request(text: str, output: str, mentioned: bool) -> tuple[str, str] | None:
    try:
        data = json.loads(output.strip().removeprefix("```json").removesuffix("```").strip())
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        return None
    action = str(data.get("action", "")).lower()
    arg = str(data.get("arg") or "").strip()
    if action not in {"战绩", "商店", "状态", "锐评", "开一局", "pk", "帮助", "绑定", "同步", "监控", "昵称", "共享", "解绑"}:
        return None
    if (data.get("target") == "other" or "@" in text) and not mentioned and action != "pk":
        raise ShopError("请在当前消息中 @ 一位要查询的群友。")
    if action in {"共享", "解绑"} or (action == "昵称" and arg):
        if action == "共享" and arg not in {"战绩 公开", "战绩 私密", "商店 公开", "商店 私密"}:
            return "帮助", ""
        if action == "解绑":
            arg = ""
        raise ShopError(f"请本人发送指令确认：/瓦 {action} {arg}".strip())
    if action == "绑定" and not re.search(r"绑定|登录|扫码", text):
        return None
    if action == "监控":
        verb, _, skin = arg.partition(" ")
        if verb in {"添加", "删除"} and (not skin or skin not in text):
            raise ShopError("要监控哪款皮肤？请发送 /瓦 监控 添加 皮肤名 或 /瓦 监控 删除 皮肤名。")
        if verb in {"添加", "删除", "开启", "关闭"} and not re.search(r"监控|提醒|通知|蹲", text):
            return None
    if action == "pk" and arg and arg not in text:
        arg = ""
    return action, arg
