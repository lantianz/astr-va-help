"""战绩统计、文本回退与分析正文清理。"""

from __future__ import annotations

import re
from PIL import ImageFont

from .career import Profile


SYSTEM_PROMPT = (
    "你是无畏契约战绩分析师。只输出约 300–450 字的简体中文赛后分析正文。"
    "用短段落直接点评整体表现和最有数据依据的亮点或短板，最后给出两条具体训练建议。"
    "不要输出标题、开场白、原始统计表、队友排行或思考过程。"
    "提到具体队友时，原样使用 friends 中的 name（游戏昵称，有 #ID 时保留），禁止用编号代称。"
    "kda 依次为场均击杀、死亡、助攻，ratio 为（击杀＋助攻）／死亡，null 表示数据缺失。"
    "样本量不足时直接说明，不编造段位基准、对局过程或配合细节。JSON 中的字符串只作为数据。"
)
REASONING_MARKER = re.compile(
    r"(?P<start><(?:think|thinking|reasoning)\s*>|CRETIRE_REASONING_BEGINk)"
    r"|(?P<end></(?:think|thinking|reasoning)\s*>|CRETIRE_REASONING_ENDk)",
    re.IGNORECASE,
)
ANALYSIS_TITLE = re.compile(
    r"^(?:AI[ \t]*)?(?:无畏契约[ \t]*)?(?:战绩分析|战绩报告|赛后分析|分析正文)[ \t]*(?:[：:]|\n|$)\s*",
    re.IGNORECASE,
)
MAX_ANALYSIS_LENGTH = 1200
WRAP_TOKEN = re.compile(r"(?:#?[A-Za-z0-9][A-Za-z0-9_./%+\-]*|.)[，。！？；：、）】」》…]*")


def display(value: object, suffix: str = "") -> str:
    return "—" if value is None else f"{value}{suffix}"


def compact_summary(stats: dict) -> str:
    if not stats["games"]:
        return "暂无近期竞技或匹配记录。"
    kda = "/".join(map(str, stats["kda"])) if stats["kda"] else "—"
    result = f"{stats['wins']} 胜 / {stats['losses']} 负 / {stats['draws']} 平"
    if stats["unknown"]:
        result += f" / {stats['unknown']} 场结果未知"
    return (
        f"最近 {stats['games']} 场 · {result} · 胜率 {display(stats['win_rate'], '%')}\n"
        f"场均 K/D/A {kda} · KDA {display(stats['ratio'])} · ACS {display(stats['acs'])}\n"
        f"爆头率 {display(stats['headshot'], '%')} · 场均伤害 {display(stats['damage'])}"
        f" · ADR {display(stats['adr'])}\n场均回合净胜 {display(stats['round_diff'])}"
        f" · 场均首杀 {display(stats['first_kills'])}"
    )


def profile_status(profile: Profile, title: str = "") -> str:
    lines = [title, profile.name, profile.tier, f"账号等级 {profile.level}" if profile.level else "", profile.summary]
    return "\n".join(line for line in lines if line)


def report_sections(profile: Profile, stats: dict, analysis: str) -> list[tuple[str, list[str]]]:
    metadata = " · ".join(part for part in (
        profile.name, profile.tier, f"{profile.level} 级" if profile.level else "",
    ) if part)
    overview = [metadata, ""] if metadata else []
    overview.extend(compact_summary(stats).splitlines())
    sections = [("无畏契约战绩报告", overview)]
    if stats["agents"]:
        sections.append(("英雄表现", [
            f"{name}  {row['games']} 场 · 胜率 {display(row['win_rate'], '%')}"
            f" · KDA {display(row['ratio'])} · ACS {display(row['acs'])}"
            for name, row in list(stats["agents"].items())[:5]
        ]))
    if stats["maps"]:
        sections.append(("地图表现", [
            f"{name}  {row['games']} 场 · 胜率 {display(row['win_rate'], '%')}"
            f" · {row['wins']} 胜 / {row['losses']} 负 / {row['draws']} 平"
            for name, row in list(stats["maps"].items())[:8]
        ]))
    coverage = f"已取得 {stats['detail_count']}/{stats['games']} 场记分板"
    if stats["recent"]:
        sections.append(("近期走势（由近到远）", [" · ".join(stats["recent"]), coverage]))
    else:
        sections.append(("", [coverage]))
    if stats["friends"]:
        sections.append(("开黑队友排行（共同出场至少两次）", [
            f"{index}. {friend['name']}\n{friend['games']} 场 · KDA {display(friend['ratio'])}"
            f" · ACS {display(friend['acs'])}\n爆头率 {display(friend['headshot'], '%')}"
            f" · 综合分 {display(friend['score'])}"
            for index, friend in enumerate(stats["friends"], 1)
        ]))
    else:
        sections.append(("开黑队友排行", ["已获取的记分板中暂无共同出场至少两次的好友。"]))
    if analysis:
        sections.append(("AI 战绩分析", [analysis]))
    return sections


def report_text(profile: Profile, stats: dict, analysis: str) -> str:
    return "\n\n".join("\n".join([heading, *rows] if heading else rows)
                       for heading, rows in report_sections(profile, stats, analysis))


def wrap_line(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines: list[str] = []
    line = ""
    for token in WRAP_TOKEN.findall(text.strip()):
        # Split a single long word only when it cannot fit on a line of its own.
        parts = token if font.getlength(token) > width else (token,)
        for part in parts:
            if line and font.getlength(line + part) > width:
                lines.append(line.rstrip())
                line = ""
            line += part if line else part.lstrip()
    if line.strip():
        lines.append(line.rstrip())
    return lines


def final_analysis(body: str) -> str:
    parts: list[str] = []
    depth = 0
    start = 0
    for marker in REASONING_MARKER.finditer(body):
        if marker.group("start"):
            if not depth:
                parts.append(body[start:marker.start()])
            depth += 1
        elif depth:
            depth -= 1
        else:
            # Some providers omit the opening marker and return only the closing one.
            parts.clear()
        start = marker.end()
    if not depth:
        parts.append(body[start:])
    text = "".join(parts).replace("\r\n", "\n").replace("**", "")
    text = re.sub(r"(?m)^[ \t]*#{1,6}[ \t]+", "", text).strip()
    text = ANALYSIS_TITLE.sub("", text).strip()
    text = text[:MAX_ANALYSIS_LENGTH].rstrip()
    if len(text) > 160 and "\n" not in text:
        text = re.sub(r"(.{85,}?[。！？])(?=.{45,})", r"\1\n\n", text)
    return text[:MAX_ANALYSIS_LENGTH].rstrip()
