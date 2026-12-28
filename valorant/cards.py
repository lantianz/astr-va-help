"""Render the shop and its product thumbnails as an in-memory image."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit

import aiohttp
from PIL import Image, ImageDraw, ImageFont

from .client import Skin, client, read_image

FONT = Path(__file__).resolve().parent.parent / "assets" / "NotoSansSC-Regular.ttf"
CDN_DOMAINS = {"qq.com", "gtimg.cn", "gtimg.com", "qpic.cn", "idqqimg.com"}
CATALOG_URL = "https://valorant-api.com/v1/weapons/skins?language=zh-CN"
CATALOG_CDN = "media.valorant-api.com"
IMAGE_SIZE = (444, 151)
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


@dataclass(frozen=True)
class CatalogSkin:
    icon: str = ""
    tier: str = ""


_catalog: dict[str, CatalogSkin] = {}
_tier_icons: dict[str, Image.Image | None] = {}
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


def prepare_icon(data: bytes) -> Image.Image | None:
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
        icon = icon.crop(bounds)
        icon.thumbnail(IMAGE_SIZE, Image.Resampling.LANCZOS)
        return icon
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


async def thumbnail(
    session: aiohttp.ClientSession, url: str, *, from_catalog: bool = False
) -> Image.Image | None:
    for attempt in range(2):
        try:
            async with asyncio.timeout(6):
                data = await download_image(session, url, from_catalog=from_catalog)
            return await asyncio.to_thread(prepare_icon, data)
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


async def load_tier_icon(session: aiohttp.ClientSession, tier: str):
    url = f"https://{CATALOG_CDN}/contenttiers/{tier}/displayicon.png"
    try:
        async with asyncio.timeout(2):
            icon = await thumbnail(session, url, from_catalog=True)
    except TimeoutError:
        icon = None
    if icon is not None:
        icon.thumbnail((34, 34), Image.Resampling.LANCZOS)
    _tier_icons[tier] = icon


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
            _tier_icons.clear()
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


def render(
    skins: list[Skin], thumbnails: list[Image.Image | None], shop_date: date,
    owner: str = "", catalog: dict[str, CatalogSkin] | None = None,
) -> bytes:
    width, margin, gap = 1080, 36, 20
    header_height, tile_height = 188, 296
    tile_width = (width - 2 * margin - gap) // 2
    rows = (len(skins) + 1) // 2
    height = header_height + rows * tile_height + max(0, rows - 1) * gap + margin
    ink, paper, muted, accent = "#171717", "#FFFFFF", "#595959", "#FF4655"
    canvas = Image.new("RGB", (width, height), "#EAEAEA")
    draw = ImageDraw.Draw(canvas, "RGBA")
    title = ImageFont.truetype(str(FONT), 62)
    name = ImageFont.truetype(str(FONT), 34)
    price = ImageFont.truetype(str(FONT), 30)
    detail = ImageFont.truetype(str(FONT), 24)
    draw.rectangle((0, 0, width, 161), fill=ink)
    draw.rectangle((margin, 28, margin + 36, 33), fill=accent)
    draw.text((margin + 52, 30), "无畏契约", font=detail, fill="#CDCDCD", anchor="lm")
    draw.text((margin, 104), "每日商店", font=title, fill=paper, anchor="lm", stroke_width=1)
    draw.text((width - margin, 54), shop_date.isoformat(), font=detail, fill="#CDCDCD", anchor="rm")
    if owner.strip():
        owner_label = fit_text(draw, owner, name, width - 2 * margin - 316)
        draw.text((width - margin, 110), owner_label, font=name, fill=accent, anchor="rm")
    for index, (skin, icon) in enumerate(zip(skins, thumbnails, strict=True)):
        row, column = divmod(index, 2)
        x = margin + column * (tile_width + gap)
        y = header_height + row * (tile_height + gap)
        right = x + tile_width
        draw.rounded_rectangle((x, y, right, y + tile_height), radius=22, fill=paper)
        tier = (catalog or {}).get(catalog_name(skin.name), CatalogSkin()).tier
        background = "#F0F0F0"
        if tier in TIERS:
            tier_name, background = TIERS[tier]
            badge = _tier_icons.get(tier)
            if badge is not None:
                canvas.paste(badge, (right - 110, y + 264 - badge.height // 2), badge)
            else:
                draw.ellipse((right - 97, y + 253, right - 75, y + 275), fill=background[:7])
            draw.text((right - 20, y + 264), tier_name, fill=ink, font=detail, anchor="rm")
        draw.rounded_rectangle((x + 12, y + 12, right - 12, y + 185), radius=13, fill=background)
        if not tier:
            for line_x in range(x + 28, right - 16, 23):
                draw.line((line_x, y + 24, line_x, y + 174), fill="#E5E5E5")
        if icon is None:
            draw.text((x + tile_width // 2, y + 98), "暂无预览", fill=muted, font=detail, anchor="mm")
        else:
            canvas.paste(icon, (x + (tile_width - icon.width) // 2, y + 98 - icon.height // 2), icon)
        label = fit_text(draw, skin.name, name, tile_width - 42)
        draw.text((x + 21, y + 213), label, fill=ink, font=name, anchor="lm")
        if skin.price:
            amount = fit_text(draw, skin.price, price, tile_width - 166 if tier else tile_width - 72)
            pill_width = int(draw.textlength(amount, font=price)) + 30
            draw.rounded_rectangle((x + 21, y + 245, x + 21 + pill_width, y + 283), radius=12, fill=accent)
            draw.text((x + 36, y + 264), amount, fill=ink, font=price, anchor="lm")
    buffer = BytesIO()
    canvas.save(buffer, format="PNG")
    return buffer.getvalue()


async def shop_card(skins: list[Skin], shop_date: date, owner: str = "") -> bytes:
    async with client(timeout=6) as session:
        catalog, images = await asyncio.gather(
            load_catalog(session), asyncio.gather(*(thumbnail(session, skin.image_url) for skin in skins)),
        )
        entries = [catalog.get(catalog_name(skin.name), CatalogSkin()) for skin in skins]
        missing = [index for index, icon in enumerate(images) if icon is None and entries[index].icon]
        tiers = {entry.tier for entry in entries if entry.tier and entry.tier not in _tier_icons}
        fallbacks, _ = await asyncio.gather(
            asyncio.gather(*(thumbnail(session, entries[index].icon, from_catalog=True) for index in missing)),
            asyncio.gather(*(load_tier_icon(session, tier) for tier in tiers)),
        )
        for index, icon in zip(missing, fallbacks, strict=True):
            images[index] = icon
    return await asyncio.to_thread(render, skins, images, shop_date, owner, catalog)
