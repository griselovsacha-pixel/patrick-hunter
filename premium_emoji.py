"""Premium (custom) emoji для сообщений бота.

ID не захардкожены: набор загружается из самого Telegram (Telethon или Bot API getStickerSet),
и каждому обычному эмодзи в тексте подставляется его анимированный вариант.
Если эмодзи в наборе нет или набор не загрузился — остаётся обычный символ.

ENV:
  PREMIUM_EMOJI_PACKS  короткие имена наборов через запятую (t.me/addemoji/<имя>), по умолчанию tgiosicons
  PREMIUM_EMOJI_IDS    ручная замена: "⭐=5368...,✅=5427..." (имеет приоритет над наборами)
  PREMIUM_EMOJI        0 — выключить
"""
import json
import logging
import os
import re
import time

logger = logging.getLogger(__name__)

ENABLED = os.getenv("PREMIUM_EMOJI", "1") != "0"
PACKS = [p.strip() for p in os.getenv("PREMIUM_EMOJI_PACKS", "tgiosicons").split(",") if p.strip()]
_FE0F = "\ufe0f"

# Подобрано по каталогу (31.12.2026): символ в тексте бота -> custom_emoji_id (набор tgiosicons и дополнительные).
# Символ в тексте остаётся запасным, если ID недоступен. Свои значения — через PREMIUM_EMOJI_IDS.
CATALOG = {
    "⭐": "6028338546736107668", "🌟": "6028338546736107668", "🎮": "5938413566624272793",
    "✅": "5774022692642492953", "❌": "5774077015388852135", "🛡": "6030445631921721471",
    "💰": "5769126056262898415", "❔": "6030848053177486888", "⏳": "5891211339170326418",
    "🕐": "5983150113483134607", "📅": "5890937706803894250", "📋": "5766994197705921104",
    "📌": "6043896193887506430", "📩": "5776182936638329359", "🔀": "5904650558127478452",
    "🌐": "5776233299424843260", "🎁": "6032644646587338669", "💸": "5904359114531675993",
    "👑": "5805553606635559688", "👤": "6035084557378654059", "👥": "6032609071373226027",
    "🤖": "6030400221232501136", "📊": "5936143551854285132", "🛑": "5891184096192763888",
    "🚨": "5220214598585568818", "🚀": "5217880283860194582", "⚠": "5447644880824181073",
    "🧾": "5444856076954520455", "🧸": "5307849128473051235", "🌱": "5292196476645032073",
    "🧊": "6323529252398434719", "⏭": "5370989365382108248",
    # Wivvi / tgiosicons, fetched 31.12.2026; runtime checks below confirm availability.
    "ℹ": "6028435952299413210", "▶": "5773626993010546707",
    "💬": "6034831751308644168", "🎉": "6041731551845159060",
    "🔔": "6039486778597970865", "🔒": "6037249452824072506",
    "🔄": "5769248574499983619",
}

_ids: dict = {}      # эмодзи без FE0F -> id (строка)
_manual: dict = {k.replace(_FE0F, ''): v for k, v in CATALOG.items()}
_rx = None
_loaded = False
_retry_at = 0.0


def _key(s: str) -> str:
    return (s or "").replace(_FE0F, "")


def _rebuild():
    global _rx
    keys = sorted({**_ids, **_manual}, key=len, reverse=True)
    if not keys:
        _rx = None
        return
    alts = "|".join(_FE0F.join(map(re.escape, k)) + _FE0F + "?" for k in keys)
    # не режем составные эмодзи (ZWJ-последовательности, тоны кожи)
    _rx = re.compile("(?<!\u200d)(?:" + alts + ")(?![\u200d\U0001F3FB-\U0001F3FF])")


def _add(alt: str, eid):
    k = _key(alt)
    if k and not k.isascii():
        _ids.setdefault(k, str(eid))


for _pair in os.getenv("PREMIUM_EMOJI_IDS", "").split(","):
    _e, _, _i = _pair.partition("=")
    if _key(_e.strip()) and _i.strip().isdigit():
        _manual[_key(_e.strip())] = _i.strip()
_rebuild()


def _need_load() -> bool:
    return ENABLED and not _loaded and time.monotonic() >= _retry_at


def _finish(ok: bool):
    global _loaded, _retry_at
    _loaded = ok
    _retry_at = time.monotonic() + 600
    _rebuild()
    if ok:
        logger.info("Premium emoji: загружено %d значков", len(_ids))


async def load_from_client(client):
    """Загрузка наборов через Telethon."""
    if not _need_load():
        return
    from telethon import functions, types
    ok = False
    for pack in PACKS:
        try:
            res = await client(functions.messages.GetStickerSetRequest(
                stickerset=types.InputStickerSetShortName(pack), hash=0))
            for doc in res.documents:
                for a in doc.attributes:
                    if isinstance(a, types.DocumentAttributeCustomEmoji):
                        _add(a.alt, doc.id)
                        ok = True
        except Exception as e:
            logger.warning("Premium emoji: набор %s не загрузился: %s", pack, e)
    _finish(ok or bool(_manual))


async def load_from_bot(session, api_base: str):
    """Загрузка наборов через Bot API. api_base = https://api.telegram.org/bot<token>."""
    if not _need_load():
        return
    ok = False
    for pack in PACKS:
        try:
            async with session.get(f"{api_base}/getStickerSet", params={"name": pack}) as r:
                data = await r.json(content_type=None)
            for s in (data.get("result") or {}).get("stickers", []):
                if s.get("custom_emoji_id"):
                    _add(s.get("emoji", ""), s["custom_emoji_id"])
                    ok = True
            if not data.get("ok"):
                logger.warning("Premium emoji: набор %s: %s", pack, data.get("description"))
        except Exception as e:
            logger.warning("Premium emoji: набор %s не загрузился: %s", pack, type(e).__name__)
    # проверяем ID из каталога по ответу Telegram: чего нет — не используем (останется обычный символ)
    try:
        ids = sorted(set(_manual.values()))
        found = set()
        for i in range(0, len(ids), 200):
            async with session.get(f"{api_base}/getCustomEmojiStickers",
                                   params={"custom_emoji_ids": json.dumps(ids[i:i + 200])}) as r:
                data = await r.json(content_type=None)
            if not data.get("ok"):
                found = None
                break
            found |= {str(x.get("custom_emoji_id")) for x in data["result"]}
        if found is not None:
            bad = [k for k, v in _manual.items() if v not in found]
            for k in bad:
                _manual.pop(k)
            if bad:
                logger.warning("Premium emoji: Telegram не знает ID для %s — оставляю обычные", " ".join(bad))
    except Exception as e:
        logger.debug("Premium emoji: проверка ID не выполнена: %s", type(e).__name__)
    ok = ok or bool(_manual)
    _finish(ok)


def _lookup(s: str) -> str:
    return _manual.get(_key(s)) or _ids[_key(s)]


def html(text: str) -> str:
    """Оборачивает эмодзи в <tg-emoji> (Bot API, parse_mode=HTML). Теги и <code>/<pre> не трогает."""
    if not ENABLED or _rx is None:
        return text
    parts = re.split(r"(<(?:code|pre|tg-emoji)\b[^>]*>.*?</(?:code|pre|tg-emoji)>|<[^>]+>)", text, flags=re.S)
    for i in range(0, len(parts), 2):
        parts[i] = _rx.sub(lambda m: f'<tg-emoji emoji-id="{_lookup(m.group())}">{m.group()}</tg-emoji>', parts[i])
    return "".join(parts)


def entities(plain: str, skip=()) -> list:
    """Сущности для Telethon. Позиции считаются в UTF-16. skip — уже занятые (offset, length) блоков кода."""
    if not ENABLED or _rx is None:
        return []
    from telethon.tl.types import MessageEntityCustomEmoji

    def u16(s):
        return len(s.encode("utf-16-le")) // 2

    out = []
    for m in _rx.finditer(plain):
        off = u16(plain[:m.start()])
        if any(a <= off < a + n for a, n in skip):
            continue
        out.append(MessageEntityCustomEmoji(off, u16(m.group()), int(_lookup(m.group()))))
    return out

