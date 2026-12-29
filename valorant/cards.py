"""Render the shop and its product thumbnails as an in-memory image."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit

import aiohttp
from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from .client import Skin, client, read_image

ASSETS = Path(__file__).resolve().parent.parent / "assets"
FONT = ASSETS / "NotoSansSC-Regular.ttf"
CARD_BACK = ASSETS / "shop-back.png"
CDN_DOMAINS = {"qq.com", "gtimg.cn", "gtimg.com", "qpic.cn", "idqqimg.com"}
CATALOG_URL = "https://valorant-api.com/v1/weapons/skins?language=zh-CN"
CATALOG_CDN = "media.valorant-api.com"
CARD_SIZE = (1008, 366)
HEADER_HEIGHT, MARGIN, GAP = 128, 36, 24
IMAGE_SIZE = (680, 220)
FOOTER = 278
VP_ICON = f"https://{CATALOG_CDN}/currencies/85ad13f7-3d1b-5128-9eb2-7cd8ee0b5741/displayicon.png"
IMAGE_BYTES = 8_000_000
IMAGE_PIXELS = 12_000_000
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
TIER_URL = "https://valorant-api.com/v1/contenttiers?language=zh-CN"
TIERS = {
    "12683d76-48d7-84a3-4e09-6985794f0445": ("精选", "#5A9FE233"),
    "0cebb8be-46d7-c12a-d306-e9907bfc5a25": ("豪华", "#00958733"),
    "60bca009-4182-7998-dee7-b8a2558dc369": ("卓越", "#D1548D33"),
    "e046854e-406c-37f4-6607-19a9ba8426fc": ("传奇", "#F5955B33"),
    "411e4a55-4e59-7757-41f0-86a53f101bb5": ("终极", "#FAD66333"),
}
QUALITY_TIERS = {
    "blue": "12683d76-48d7-84a3-4e09-6985794f0445",
    "green": "0cebb8be-46d7-c12a-d306-e9907bfc5a25",
    "purple": "60bca009-4182-7998-dee7-b8a2558dc369",
    "orange": "e046854e-406c-37f4-6607-19a9ba8426fc",
    "yellow": "411e4a55-4e59-7757-41f0-86a53f101bb5",
}
REFERENCE_GRADIENTS = {
    QUALITY_TIERS["blue"]: ("#313C49", "#435E71"),
    QUALITY_TIERS["purple"]: ("#423448", "#684B73"),
    QUALITY_TIERS["orange"]: ("#483D34", "#775C3E"),
}


@dataclass(frozen=True)
class CatalogSkin:
    icon: str = ""
    tier: str = ""


_catalog: dict[str, CatalogSkin] = {}
_symbols: dict[str, Image.Image | None] = {}
_catalog_refresh_at = 0.0
_catalog_lock = asyncio.Lock()


def image_url(url: str, *, from_catalog: bool) -> str:
    url = url.strip()
    if url.startswith("//"):
        url = f"https:{url}"
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    allowed = host == CATALOG_CDN if from_catalog else any(
        host == domain or host.endswith("." + domain) for domain in CDN_DOMAINS
    )
    if (parsed.scheme in {"https", "http"} and parsed.username is None
            and parsed.port in {None, 443} and allowed):
        return parsed._replace(scheme="https", fragment="").geturl()
    return ""


async def download_image(session: aiohttp.ClientSession, url: str, *, from_catalog: bool) -> bytes:
    for _ in range(4):
        url = image_url(url, from_catalog=from_catalog)
        if not url:
            return b""
        async with session.get(url, allow_redirects=False) as response:
            if response.status in REDIRECT_STATUSES:
                location = response.headers.get("Location")
                if not location:
                    return b""
                url = urljoin(url, location)
                continue
            response.raise_for_status()
            return await read_image(response, IMAGE_BYTES)
    return b""


def prepare_icon(data: bytes, background: bool = False) -> Image.Image | None:
    if not data:
        return None
    try:
        with Image.open(BytesIO(data)) as source:
            if source.width * source.height > IMAGE_PIXELS:
                return None
            icon = source.convert("RGBA")
        bounds = icon.getbbox()
        if not bounds:
            return None
        if background:
            return icon.resize(CARD_SIZE, Image.Resampling.LANCZOS)
        icon = icon.crop(bounds)
        icon.thumbnail(IMAGE_SIZE, Image.Resampling.LANCZOS)
        return icon
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


async def thumbnail(
    session: aiohttp.ClientSession, url: str, *, from_catalog: bool = False, background: bool = False
) -> Image.Image | None:
    for attempt in range(2):
        try:
            async with asyncio.timeout(6):
                data = await download_image(session, url, from_catalog=from_catalog)
            return await asyncio.to_thread(prepare_icon, data, background)
        except aiohttp.ClientResponseError as error:
            if error.status and error.status not in {408, 429} and error.status < 500:
                return None
        except (aiohttp.ClientError, TimeoutError):
            pass
        except ValueError:
            return None
        if attempt == 0:
            await asyncio.sleep(0.25)
    return None


def catalog_name(name: str) -> str:
    return "".join(name.split()).casefold()


def index_catalog(entries: list[dict]) -> dict[str, CatalogSkin]:
    catalog = {}
    ambiguous = set()
    for entry in entries:
        name = entry.get("displayName")
        if not isinstance(name, str) or not name.strip():
            continue
        key = catalog_name(name)
        url = entry.get("displayIcon")
        tier = entry.get("contentTierUuid")
        skin = CatalogSkin(url if isinstance(url, str) else "", tier if tier in TIERS else "")
        if key in catalog and catalog[key] != skin:
            ambiguous.add(key)
        catalog[key] = skin
    return {name: skin for name, skin in catalog.items() if name not in ambiguous}


async def load_symbol(session: aiohttp.ClientSession, key: str):
    url = VP_ICON if key == "vp" else f"https://{CATALOG_CDN}/contenttiers/{key}/displayicon.png"
    try:
        async with asyncio.timeout(2):
            icon = await thumbnail(session, url, from_catalog=True)
    except TimeoutError:
        icon = None
    _symbols[key] = icon


async def refresh_tiers(session: aiohttp.ClientSession):
    try:
        async with asyncio.timeout(3):
            async with session.get(TIER_URL, allow_redirects=False) as response:
                response.raise_for_status()
                payload = await response.json()
        for row in payload["data"]:
            tier = row["uuid"]
            color = row["highlightColor"]
            if tier in TIERS and re.fullmatch(r"[0-9a-fA-F]{8}", color):
                TIERS[tier] = (TIERS[tier][0], "#" + color.upper())
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError):
        return


async def load_catalog(session: aiohttp.ClientSession) -> dict[str, CatalogSkin]:
    global _catalog, _catalog_refresh_at
    async with _catalog_lock:
        if monotonic() < _catalog_refresh_at:
            return _catalog
        try:
            entries, _ = await asyncio.gather(fetch_skins(session), refresh_tiers(session))
            catalog = index_catalog(entries)
            if not catalog:
                raise ValueError("Empty skin catalog")
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError, KeyError, AttributeError):
            _catalog_refresh_at = monotonic() + 60
        else:
            _catalog = catalog
            _symbols.clear()
            _catalog_refresh_at = monotonic() + 6 * 3600
        return _catalog


async def fetch_skins(session: aiohttp.ClientSession) -> list[dict]:
    async with session.get(CATALOG_URL, allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError("Unexpected skin catalog status")
        payload = await response.json()
        return payload["data"]


def fit_text(draw: ImageDraw.ImageDraw, value: str, font: ImageFont.FreeTypeFont, width: int) -> str:
    label = " ".join(value.split())
    if draw.textlength(label, font=font) <= width:
        return label
    while label and draw.textlength(label + "…", font=font) > width:
        label = label[:-1]
    return label + "…"


def wanted_label(value: str) -> str:
    value = value.removesuffix("人想要").strip()
    if not re.fullmatch(r"[0-9]{1,12}(?:\.\d+)?万?", value):
        return ""
    if not value.endswith("万") and float(value) >= 10000:
        value = f"{float(value) / 10000:.1f}".removesuffix(".0") + "万"
    return f"{value}人想要"


def card_background(tier: str) -> Image.Image:
    width, height = CARD_SIZE
    card = Image.new("RGB", CARD_SIZE, "#272A31")
    badge = _symbols.get(tier)
    if tier in TIERS:
        tier_name, color = TIERS[tier]
        red, green, blue, alpha = ImageColor.getrgb(color)
        if tier in REFERENCE_GRADIENTS:
            start, end = REFERENCE_GRADIENTS[tier]
            card = Image.new("RGB", CARD_SIZE, start)
            tint = Image.new("RGB", CARD_SIZE, end)
        else:
            tint = Image.new("RGB", CARD_SIZE, (red, green, blue))
            card = Image.blend(card, tint, alpha / 255)
            tint = Image.blend(card, tint, alpha / 255)
        gradient = Image.linear_gradient("L").point(lambda value: 255 * (value / 255) ** 3)
        card.paste(tint, mask=gradient.resize(CARD_SIZE))
        if badge is not None:
            watermark = ImageOps.contain(badge, (470, 470), Image.Resampling.LANCZOS)
            mask = watermark.getchannel("A").point(lambda value: value * alpha // 255)
            card.paste(watermark, (-54, 59), mask)
            symbol = ImageOps.contain(badge, (48, 48), Image.Resampling.LANCZOS)
            card.paste(symbol, (width - 120, 20), symbol)
        else:
            font = ImageFont.truetype(str(FONT), 28)
            ImageDraw.Draw(card).text((width - 36, 42), tier_name, font=font, fill="white", anchor="rm")
    draw = ImageDraw.Draw(card, "RGBA")
    for start in range(-height, width + height, 145):
        for offset in (-height, height):
            draw.line((start, 0, start + offset, height), fill=(255, 255, 255, 6), width=2)
    draw.rectangle((0, FOOTER, width, height), fill=(255, 255, 255, 24))
    if tier in TIERS:
        draw.rounded_rectangle((0, 0, width - 1, height - 1), radius=32, outline=color[:7], width=2)
    return card


def encode_shop(canvas: Image.Image, count: int, flip: bool) -> bytes:
    if flip and count:
        try:
            with Image.open(CARD_BACK) as source:
                back = source.convert("RGB").resize(CARD_SIZE, Image.Resampling.LANCZOS)
            cover = Image.new("RGB", canvas.size, "white")
            cover.paste(canvas.crop((0, 0, canvas.width, HEADER_HEIGHT)))
            for index in range(count):
                top = HEADER_HEIGHT + index * (CARD_SIZE[1] + GAP)
                cover.paste(back, (MARGIN, top))
            # 静态缩略图读取首帧，支持 APNG 的查看器播放一次后停在商品页。
            buffer = BytesIO()
            cover.save(
                buffer, format="PNG", save_all=True, append_images=[canvas],
                duration=[120, 30000], loop=1,
            )
            return buffer.getvalue()
        except (OSError, ValueError, TypeError, KeyError) as error:
            logging.getLogger(__name__).warning("翻牌生成失败，改发静态商店图（%s）", type(error).__name__)
    buffer = BytesIO()
    canvas.save(buffer, format="JPEG", quality=94, subsampling=0, optimize=True)
    return buffer.getvalue()


def render(
    skins: list[Skin], thumbnails: list[Image.Image | None], queried_at: datetime,
    owner: str = "", catalog: dict[str, CatalogSkin] | None = None,
    backgrounds: dict[str, Image.Image | None] | None = None, *, flip: bool = True,
) -> bytes:
    width = CARD_SIZE[0] + 2 * MARGIN
    tile_width, tile_height = CARD_SIZE
    height = HEADER_HEIGHT + len(skins) * tile_height + max(0, len(skins) - 1) * GAP + MARGIN
    ink, paper = "#171717", "#FFFFFF"
    canvas = Image.new("RGB", (width, height), paper)
    draw = ImageDraw.Draw(canvas)
    title = ImageFont.truetype(str(FONT), 56)
    name = ImageFont.truetype(str(FONT), 40)
    price = ImageFont.truetype(str(FONT), 44)
    detail = ImageFont.truetype(str(FONT), 28)
    subtitle = ImageFont.truetype(str(FONT), 35)
    center_y = HEADER_HEIGHT // 2
    timestamp = queried_at.strftime("%Y-%m-%d %H:%M")
    draw.text((MARGIN, center_y), "每日商店", font=title, fill="#181D22", anchor="lm", stroke_width=1)
    draw.text((width - MARGIN, center_y), timestamp, font=detail, fill="#56636C", anchor="rm")
    if owner.strip():
        divider = MARGIN + round(draw.textlength("每日商店", font=title)) + 28
        draw.line((divider, center_y - 18, divider, center_y + 18), fill="#CBD2D8", width=2)
        owner_x = divider + 28
        time_x = width - MARGIN - round(draw.textlength(timestamp, font=detail))
        owner_label = fit_text(draw, owner, subtitle, time_x - owner_x - 32)
        draw.text((owner_x, center_y), owner_label, font=subtitle, fill="#364553", anchor="lm")

    corners = Image.new("L", CARD_SIZE)
    ImageDraw.Draw(corners).rounded_rectangle((0, 0, tile_width - 1, tile_height - 1), radius=32, fill=255)
    points = _symbols.get("vp")
    if points is not None:
        points = ImageOps.contain(points, (42, 42), Image.Resampling.LANCZOS)
    for index, (skin, icon) in enumerate(zip(skins, thumbnails, strict=True)):
        top = HEADER_HEIGHT + index * (tile_height + GAP)
        entry = (catalog or {}).get(catalog_name(skin.name), CatalogSkin())
        tier = QUALITY_TIERS.get(skin.quality, entry.tier)
        background = (backgrounds or {}).get(skin.background_url)
        if background is None:
            card = card_background(tier)
        else:
            card = Image.new("RGB", CARD_SIZE, ink)
            card.paste(background, mask=background)
            footer = card.crop((0, FOOTER, tile_width, tile_height)).convert("L")
            if footer.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0)) > 115:
                ImageDraw.Draw(card, "RGBA").rectangle((0, 0, tile_width, tile_height), fill=(0, 0, 0, 145))
        tile = ImageDraw.Draw(card)
        if icon is None:
            tile.text((tile_width // 2, FOOTER // 2), "暂无预览", fill=paper, font=subtitle, anchor="mm")
        else:
            weapon = ImageOps.contain(icon, IMAGE_SIZE, Image.Resampling.LANCZOS)
            card.paste(weapon, ((tile_width - weapon.width) // 2, 158 - weapon.height // 2), weapon)
        middle = (FOOTER + tile_height) // 2
        end = tile_width - 32
        if skin.price:
            amount = fit_text(tile, skin.price, price, 204)
            tile.text((end, middle), amount, font=price, fill=paper, anchor="rm")
            end -= round(tile.textlength(amount, font=price)) + 12
            if points is not None:
                card.paste(points, (end - points.width, middle - points.height // 2), points)
                end -= points.width
            else:
                tile.text((end, middle), "VP", font=detail, fill=paper, anchor="rm")
                end -= 44
        wanted = wanted_label(skin.likes)
        if wanted:
            center = min(604, end - 32 - round(tile.textlength(wanted, font=subtitle) / 2))
            tile.text((center, middle), wanted, font=subtitle, fill=paper, anchor="mm")
            end = center - round(tile.textlength(wanted, font=subtitle) / 2)
        available = end - 76
        name_width = tile.textlength(" ".join(skin.name.split()), font=name)
        label_font = name
        if name_width > available:
            label_font = name.font_variant(size=max(30, int(name.size * available / name_width)))
        label = fit_text(tile, skin.name, label_font, available)
        tile.text((46, middle), label, font=label_font, fill=paper, anchor="lm")
        canvas.paste(card, (MARGIN, top), corners)
    return encode_shop(canvas, len(skins), flip)


async def shop_card(skins: list[Skin], queried_at: datetime, owner: str = "", *, flip: bool = True) -> bytes:
    urls = list(dict.fromkeys(skin.background_url for skin in skins if skin.background_url))
    async with client(timeout=6) as session:
        catalog, images, backgrounds = await asyncio.gather(
            load_catalog(session), asyncio.gather(*(thumbnail(session, skin.image_url) for skin in skins)),
            asyncio.gather(*(thumbnail(session, url, background=True) for url in urls)),
        )
        entries = [catalog.get(catalog_name(skin.name), CatalogSkin()) for skin in skins]
        missing = [index for index, icon in enumerate(images) if icon is None and entries[index].icon]
        symbols = {QUALITY_TIERS.get(skin.quality, entry.tier) for skin, entry in zip(skins, entries, strict=True)}
        symbols.add("vp")
        fallbacks, _ = await asyncio.gather(
            asyncio.gather(*(thumbnail(session, entries[index].icon, from_catalog=True) for index in missing)),
            asyncio.gather(*(load_symbol(session, key) for key in symbols if key and key not in _symbols)),
        )
        for index, icon in zip(missing, fallbacks, strict=True):
            images[index] = icon
    by_url = dict(zip(urls, backgrounds, strict=True))
    return await asyncio.to_thread(render, skins, images, queried_at, owner, catalog, by_url, flip=flip)
