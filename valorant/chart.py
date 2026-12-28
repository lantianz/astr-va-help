import re
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from .cards import FONT
from .career import Profile
from .report import WRAP_TOKEN, display, wrap_line

WIDTH, LEFT, RIGHT = 1080, 56, 1024
INK, MUTED, LINE = "#181D22", "#56636C", "#E4E9EB"
TEAL, CORAL = "#08766C", "#AD443E"
TAG_PADDING = 10


def analysis_lines(paragraph: str, names: list[str], font: ImageFont.FreeTypeFont):
    width = RIGHT - LEFT
    if not names:
        return [[(LEFT, line, False)] for line in wrap_line(paragraph, font, width)]
    pattern = "|".join(re.escape(name) for name in names)
    segments = re.split(r"\x60?(" + pattern + r")\x60?", paragraph.strip())
    lines = []
    line = []
    left = LEFT
    for index, segment in enumerate(segments):
        tagged = index % 2 == 1
        padding = TAG_PADDING * 2 if tagged else 0
        tokens = [segment] if tagged else WRAP_TOKEN.findall(segment)
        for token in tokens:
            pieces = wrap_line(token, font, width - padding) if font.getlength(token) + padding > width else [token]
            for piece in pieces:
                extent = font.getlength(piece) + padding
                reserve = 0
                if tagged and segments[index + 1].startswith(tuple("，。！？；：、）】」》")):
                    reserve = font.getlength(segments[index + 1][0])
                if line and left + extent + reserve > RIGHT:
                    lines.append(line)
                    line = []
                    left = LEFT
                if not line and piece.isspace():
                    continue
                line.append((left, piece, tagged))
                left += extent
    if line:
        lines.append(line)
    return lines


def render_report(profile: Profile, stats: dict, analysis: str) -> bytes:
    fonts = {size: ImageFont.truetype(str(FONT), size) for size in (25, 28, 30, 32, 36, 44)}
    agents = list(stats["agents"].items())[:5]
    maps = list(stats["maps"].items())[:8]
    friends = stats["friends"]
    names = sorted({friend["name"] for friend in friends if friend["name"]}, key=len, reverse=True)
    paragraphs = [analysis_lines(part, names, fonts[32]) for part in analysis.splitlines() if part.strip()]
    name_lines = wrap_line(profile.name or "无畏契约", fonts[44], 696)
    friend_lines = [wrap_line(friend["name"], fonts[28], 350 - 2 * TAG_PADDING) for friend in friends]
    height = 940 + len(name_lines) * 60 + (len(agents) + len(maps)) * 62
    height += sum(24 + len(lines) * 46 for lines in friend_lines)
    height += sum(20 + len(lines) * 54 for lines in paragraphs) + 640
    height += sum(40 * (len(wrap_line(name, fonts[28], 280)) - 1) for name, _ in agents + maps)
    canvas = Image.new("RGB", (WIDTH, height), "white")
    draw = ImageDraw.Draw(canvas)

    def text(left, top, value, size=30, color=INK, align="l", bold=False):
        draw.text((left, top), str(value), font=fonts[size], fill=color,
                  anchor=align + "m", stroke_width=int(bold))

    def name_tag(left, top, name, size):
        right = left + fonts[size].getlength(name) + 2 * TAG_PADDING
        half = size // 2 + 6
        draw.rounded_rectangle((left, top - half, right, top + half), radius=9, fill="#DDF3EF")
        text(left + TAG_PADDING, top, name, size, "#075F56", bold=True)

    def heading(top, title, note=""):
        draw.line((LEFT, top, RIGHT, top), fill=LINE, width=2)
        text(LEFT, top + 55, title, 36, bold=True)
        text(RIGHT, top + 55, note, 25, MUTED, "r")
        return top + 112

    def columns(top, labels, positions, header=False):
        for value, position in zip(labels, positions, strict=True):
            text(position, top, value, 25 if header else 28, MUTED if header else INK, "r")

    text(LEFT, 60, f"无畏契约   /   近 {stats['games']} 场战报", 28, TEAL, bold=True)
    top = 131
    for line in name_lines:
        text(LEFT, top, line, 44, bold=True)
        top += 60
    tier = "  ·  ".join(item for item in (profile.tier, f"{profile.level} 级" if profile.level else "") if item)
    text(LEFT, top + 2, tier, 28, MUTED)
    result = f"{stats['wins']} 胜    {stats['losses']} 负    {stats['draws']} 平"
    if stats["unknown"]:
        result += f"    {stats['unknown']} 未知"
    text(LEFT, top + 62, result, 32, bold=True)
    ring = (794, 42, 1020, 268)
    draw.ellipse(ring, outline=LINE, width=15)
    rate = stats["win_rate"]
    if rate:
        draw.arc(ring, -90, -90 + rate * 3.6, fill=TEAL, width=15)
    text(907, 135, display(rate, "%"), 36, align="m", bold=True)
    text(907, 186, "胜率", 25, MUTED, "m")
    top += 120
    draw.rounded_rectangle((LEFT, top, RIGHT, top + 244), radius=18, fill="#F4F7F7")
    kda = " / ".join(map(str, stats["kda"])) if stats["kda"] else "—"
    metrics = [
        ("场均击杀 / 死亡 / 助攻", kda), ("KDA", display(stats["ratio"])),
        ("ACS", display(stats["acs"])), ("爆头率", display(stats["headshot"], "%")),
        ("场均回合净胜", display(stats["round_diff"])), ("场均伤害", display(stats["damage"])),
        ("ADR", display(stats["adr"])), ("场均首杀", display(stats["first_kills"])),
    ]
    for index, (label, value) in enumerate(metrics):
        row, column = divmod(index, 4)
        left = (86, 459, 676, 865)[column]
        baseline = top + 38 + row * 115
        text(left, baseline, label, 25, MUTED)
        text(left, baseline + 51, value, 32, bold=True)
    top += 307
    text(LEFT, top, "近期走势", 36, bold=True)
    text(RIGHT, top, f"由近到远    /    记分板 {stats['detail_count']} / {stats['games']} 场", 25, MUTED, "r")
    for index, outcome in enumerate(stats["recent"]):
        left = LEFT + index * 98
        background, color = {"胜": ("#DFF3EE", TEAL), "负": ("#FCE9E7", CORAL)}.get(outcome, (LINE, MUTED))
        draw.rounded_rectangle((left, top + 44, left + 86, top + 110), radius=10, fill=background)
        text(left + 43, top + 76, outcome, 28, color, "m", True)
    top += 150
    for title, rows in (("英雄表现", agents), ("地图表现", maps)):
        if not rows:
            continue
        hero = title == "英雄表现"
        top = heading(top, title, "按出场次数排序")
        positions = (364, 743, 884, RIGHT) if hero else (364, 743, RIGHT)
        labels = ("场次", "胜率", "KDA", "ACS") if hero else ("场次", "胜率", "胜 / 负 / 平")
        columns(top, labels, positions, True)
        text(LEFT, top, title[:2], 25, MUTED)
        top += 58
        for name, row in rows:
            lines = wrap_line(name, fonts[28], 280)
            for index, line in enumerate(lines):
                text(LEFT, top + index * 40, line, 28)
            values = [row["games"], display(row["win_rate"], "%")]
            if hero:
                values.extend([display(row["ratio"]), display(row["acs"])])
            else:
                values.append(f"{row['wins']} / {row['losses']} / {row['draws']}")
            columns(top, values, positions)
            draw.rounded_rectangle((405, top - 7, 615, top + 7), radius=7, fill=LINE)
            if row["win_rate"]:
                end = 405 + round(2.1 * row["win_rate"])
                draw.rounded_rectangle((405, top - 7, end, top + 7), radius=7, fill=TEAL)
            top += 62 + (len(lines) - 1) * 40
        top += 8
    top = heading(top, "开黑队友排行", "同队好友共同出场至少 2 次")
    if friends:
        positions = (503, 632, 746, 889, RIGHT)
        text(LEFT, top, "游戏昵称", 25, MUTED)
        columns(top, ("场次", "KDA", "ACS", "爆头率", "综合分"), positions, True)
        top += 58
        for index, (friend, lines) in enumerate(zip(friends, friend_lines, strict=True), 1):
            text(LEFT, top, index, 25, TEAL, bold=True)
            for offset, line in enumerate(lines):
                name_tag(100, top + offset * 46, line, 28)
            columns(top, (friend["games"], display(friend["ratio"]), display(friend["acs"]),
                          display(friend["headshot"], "%"), display(friend["score"])), positions)
            top += 24 + len(lines) * 46
    else:
        text(LEFT, top, "已获取的记分板中暂无符合条件的好友。", 28, MUTED)
        top += 62
    if paragraphs:
        top = heading(top, "AI 战绩分析")
        for lines in paragraphs:
            for line in lines:
                for left, piece, tagged in line:
                    if tagged:
                        name_tag(left, top, piece, 32)
                    else:
                        text(left, top, piece, 32)
                top += 54
            top += 16
    buffer = BytesIO()
    canvas.crop((0, 0, WIDTH, top + 18)).save(buffer, format="PNG")
    return buffer.getvalue()
