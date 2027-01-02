"""
Центр аккаунтов v4 — подготовка купленных аккаунтов к основной воронке (FastAPI-модуль Patrick Hunter).

Подключение (уже сделано в main.py):
    import accounts_center
    accounts_center.setup(app, check_admin_auth)      # роуты /accounts и /api/accounts/*
    await accounts_center.start()                      # в lifespan: пул БД, таблицы, планировщик
    await accounts_center.funnel_accounts()            # аккаунты, перенесённые в воронку

ENV: DATABASE_URL (уже есть), FERNET_KEY (новый, обязателен), GEMINI_API_KEY (для комментариев),
     TELEGRAM_API_ID / TELEGRAM_API_HASH (берутся из config.py).
pip: telethon asyncpg aiohttp cryptography    (+ opentele — только если нужен импорт tdata)

Таблицы центра имеют префикс center_ — основная таблица accounts проекта НЕ затрагивается.
"""
import asyncio, base64, io, json, logging, math, os, random, re, secrets, shutil, sys, tempfile, time, zipfile
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlparse, unquote
from zoneinfo import ZoneInfo

import aiohttp
import asyncpg
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, Response
from telethon import TelegramClient, functions, types, errors
from telethon.sessions import StringSession

try:
    from cryptography.fernet import Fernet
except Exception:                                   # pragma: no cover
    Fernet = None

logger = logging.getLogger("accounts_center")

API_ID = int(os.getenv("TELEGRAM_API_ID", "31206776"))
API_HASH = os.getenv("TELEGRAM_API_HASH", "7ca69453a014d6a87d67afe4d9df8284")
DSN = (os.getenv("DATABASE_URL") or "").strip()
import gemini_router
import center_notify
import log_layout
import activity
import spamfix
import html as _html
GEMINI_KEY = gemini_router.router.configured()   # есть ли ключи (GEMINI_API_KEY / GEMINI_API_KEYS)
_FKEY = (os.getenv("FERNET_KEY") or "").strip()
fernet = Fernet(_FKEY.encode()) if (Fernet and _FKEY) else None

CLIENT_PROVIDER = None    # fn(row) -> уже подключённый клиент воронки или None (не открываем вторую сессию)
FUNNEL_STATUS = None      # fn() -> {center_id: {...}} состояние аккаунтов в основной воронке (ставит main.py)
FUNNEL_BASE = 100         # номер аккаунта в основном боте = FUNNEL_BASE + id в центре
KYIV = ZoneInfo("Europe/Kyiv")
HERE = Path(__file__).parent
pool: asyncpg.Pool = None
pending: dict = {}
RECENT: list = []
_runner = None
_monitor = None
_check_auth = None
FLOOD_WORDS = ("no limits", "good news", "свободен от", "вільний від", "не обмежен", "на вашем аккаунте нет ограничений", "нет ограничений", "немає обмежень")
LIMIT_WORDS = ("ограничен", "limited", "unfortunately", "к сожалению", "suspicious", "подозрител", "антиспам", "anti-spam", "обмежен",
               "на жаль", "restricted", "спам", "spam")

def spam_state(text):
    """free — ограничений нет; limited — есть; unknown — ответ бота не распознан (тогда прежний статус не трогаем)."""
    t = (text or "").lower()
    if any(k in t for k in FLOOD_WORDS): return "free"
    if any(k in t for k in LIMIT_WORDS): return "limited"
    return "unknown"
DEAD_ERRORS = tuple(getattr(errors, n) for n in (
    "AuthKeyUnregisteredError", "AuthKeyDuplicatedError", "SessionRevokedError", "SessionExpiredError",
    "UserDeactivatedError", "UserDeactivatedBanError") if hasattr(errors, n))
DEVICES = [("Samsung Galaxy S23", "SDK 34", "10.14.5"), ("Xiaomi 13", "SDK 33", "10.14.4"),
           ("Google Pixel 7", "SDK 34", "10.14.5"), ("Samsung Galaxy A54", "SDK 34", "10.14.3")]

DEFAULT_PLAN = {
    "days": 7,
    "zones": {"morning": [7, 10], "day": [14, 17], "evening": [21, 23]},          # киевское время
    "day_plan": {   # zones — сколько сессий в этот день; posts — [мин, макс]; max_react — потолок реакций
        "1": {"zones": 2, "posts": [2, 3], "react": False, "comment": False, "max_react": 0},
        "2": {"zones": 2, "posts": [2, 4], "react": True, "comment": True, "max_react": 2},
        "default": {"zones": 3, "posts": [2, 7], "react": True, "comment": True, "max_react": 4}},
    "channels_per_session": [1, 3],
    "react_ratio": 0.55,          # 2 поста→1, 4→2, 7→4
    "skip_chance": 0.1,           # с 3 дня иногда пропускаем одну из трёх сессий (люди не идеальны)
    "profile_days": {"name": 4, "username": 4, "avatar": 4, "bio": 4},
    "profile_zones": {"name": "morning", "username": "morning", "avatar": "evening", "bio": "evening"},
    "profile_gap_min": 25,        # минимум минут между любыми двумя действиями одного аккаунта
    "funnel_days": 3,
    "funnel_activity": {          # фоновая «человеческая» активность аккаунтов, уже работающих в воронке
        "enabled": True,
        "start_after_days": 1,    # начинать через столько дней после переноса в воронку
        "off_day_chance": 0.2,    # шанс полностью «выходного» дня
        "sessions": [1, 2],       # сессий в обычный день
        "posts": [2, 5],          # постов за сессию
        "max_react": 2,
        "react_ratio": 0.4,
        "comment_chance": 0.35},  # шанс, что в этот день будет комментарий (не при спамблоке)
    "channel_pool": [],
    "reactions": ["👍", "👍", "👍", "❤", "❤", "🔥", "😁"],
}
DEFAULT_GEMINI = {"enabled": True, "model": "", "temperature": 0.9,
    "prompt": ("Ты обычный читатель телеграм-канала и пишешь короткий комментарий под постом. "
               "ЯЗЫК: пиши строго на том же языке, что и пост (украинский пост - по-украински, русский - по-русски, английский - по-английски), не смешивай языки. "
               "Длина 3-12 слов, живо, как реальный человек в чате: с маленькой буквы, без хэштегов, ссылок, упоминаний, без префиксов вроде «комментарий:», эмодзи почти никогда. "
               "Реагируй на суть поста: короткое впечатление, уместный вопрос или лёгкая реплика; не пересказывай пост и не хвали шаблонно. "
               "ПОЛИТИКА И ВОЙНА: не высказывай политических оценок, не критикуй и не оскорбляй людей, партии, власть и силовые структуры, не пиши циничных или язвительных реплик про чиновников, не спорь. "
               "Если пост про политику, войну, мобилизацию, выборы, коррупцию, религию или конфликты - верни ровно SKIP. "
               "Если пост - реклама, розыгрыш, подборка ссылок, сказать нечего или не уверен - верни ровно SKIP. "
               "Верни только текст комментария.")}

notifier = center_notify.Notifier()
DEFAULT_NOTIFY = {"enabled": True, "task_results": True, "plan": True, "comments": True, "monitor": True,
                  "monitor_interval_min": 10, "heartbeat_min": 0, "digest": True, "digest_hour": 23, "spam_check_days": 3}
_ncache = {"t": 0.0, "v": None}
MON: dict = {}                 # id -> состояние монитора (в памяти)
_ALOCKS: dict = {}             # id -> asyncio.Lock: одно подключение к аккаунту за раз (монитор / задачи / ручные действия)
_last = {"digest": "", "heartbeat": 0.0, "cycle": 0.0, "cycle_info": ""}
STATUS_RU = {"new": "новый", "warming": "прогрев", "ready": "прогрет", "working": "в воронке", "banned": "бан", "dead": "сессия мертва"}
LV = {"ok": "✅", "info": "ℹ️", "warn": "⚠️", "crit": "🚨", "plan": "📅", "comment": "💬", "done": "🎉", "start": "▶️", "stop": "🛑"}

TABLES = ("center_accounts", "center_logs", "center_tasks", "center_settings")
DDL = """
create table if not exists center_settings(key text primary key, value jsonb not null default '{}'::jsonb);
create table if not exists center_accounts(
  id serial primary key, label text, phone text, tg_id bigint unique, username text, first_name text, last_name text,
  session_enc text not null,
  status text not null default 'new',            -- new | warming | ready | working | banned | dead
  lang text default 'ru', country text, proxy text, proxy_on boolean default false,
  proxy_status text default 'unknown', proxy_ms int, has_2fa boolean,
  spam_status text default 'unknown', spam_text text, spam_checked_at timestamptz,
  avatar text, registered_at date, notes text,
  farm_enabled boolean default false, warmup_enabled boolean default false, warmup_started_at timestamptz,
  channels jsonb default '[]'::jsonb, profile_plan jsonb default '{}'::jsonb, wstate jsonb default '{}'::jsonb,
  api_id int, api_hash text, device jsonb default '{}'::jsonb,
  funnel_warmup_until timestamptz, moved_at timestamptz,
  last_error text, last_seen_ok timestamptz, created_at timestamptz default now());
create table if not exists center_logs(
  id bigserial primary key, account_id int references center_accounts(id) on delete cascade,
  ts timestamptz default now(), kind text, text text);
create index if not exists center_logs_acc_ts on center_logs(account_id, ts desc);
create table if not exists center_tasks(
  id bigserial primary key, account_id int references center_accounts(id) on delete cascade,
  run_at timestamptz not null, kind text not null, payload jsonb default '{}'::jsonb,
  status text default 'pending', result text, done_at timestamptz);
create index if not exists center_tasks_due on center_tasks(status, run_at);
create index if not exists center_tasks_acc on center_tasks(account_id, run_at desc);
alter table center_accounts enable row level security;
alter table center_logs enable row level security;
alter table center_tasks enable row level security;
alter table center_settings enable row level security;
alter table center_accounts add column if not exists ai_plan jsonb default '{}'::jsonb;
alter table center_accounts add column if not exists appeal jsonb default '{}'::jsonb;
alter table center_accounts add column if not exists source text default 'center';          -- center | env (аккаунт из переменной TELEGRAM_SESSION_N)
alter table center_accounts add column if not exists bot_number int;                         -- номер в боте (для env-аккаунтов — N из переменной)
alter table center_accounts add column if not exists added_manual date;                      -- дата добавления в воронку, заданная вручную
alter table center_accounts add column if not exists worked_days_before int default 0;       -- сколько дней проработал до запуска в этой системе
"""
# Колонки БЕЗ тяжёлого: avatar (base64-картинка) и profile_plan (в нём тоже аватарка). Фоновые циклы читают только их —
# раньше каждые 30–60 с делался select * и с ними уходили мегабайты исходящего трафика Supabase.
LITE = ("id, label, phone, tg_id, username, first_name, last_name, session_enc, status, lang, country, proxy, proxy_on, "
        "proxy_status, proxy_ms, has_2fa, spam_status, spam_text, spam_checked_at, registered_at, notes, farm_enabled, "
        "warmup_enabled, warmup_started_at, channels, wstate, api_id, api_hash, device, funnel_warmup_until, moved_at, "
        "last_error, last_seen_ok, created_at, ai_plan, appeal, source, bot_number, added_manual, worked_days_before")
LITE_PLAN = LITE + ", profile_plan"      # для планировщика прогрева (нужно знать, какие поля профиля заданы)

COUNTRY = {"1": "US/CA", "7": "RU/KZ", "380": "UA", "886": "TW", "86": "CN", "44": "GB", "91": "IN",
           "62": "ID", "55": "BR", "90": "TR", "84": "VN", "49": "DE", "33": "FR", "48": "PL", "375": "BY"}


# ───────────── уведомления ─────────────
def esc(x): return _html.escape(str(x if x is not None else ""), quote=False)

def alock(aid):
    return _ALOCKS.setdefault(aid, asyncio.Lock())

async def notify_cfg():
    now = time.monotonic()
    if _ncache["v"] is None or now - _ncache["t"] > 20:
        try: v = await pool.fetchval("select value from center_settings where key='notify'") or {}
        except Exception: v = {}
        _ncache.update(t=now, v={**DEFAULT_NOTIFY, **v})
    return _ncache["v"]

def bot_no(a):
    """Номер аккаунта в боте: для аккаунтов из переменных TELEGRAM_SESSION_N — N, для перенесённых из центра — 100 + id."""
    try:
        if a["bot_number"]: return int(a["bot_number"])
    except (KeyError, TypeError): pass
    return FUNNEL_BASE + a["id"]

def acc_card(a):
    """Подпись события; полные реквизиты остаются в админке аккаунта."""
    return log_layout.account_footer(dict(a), STATUS_RU.get(a['status'], a['status']),
        number=bot_no(a) if a['status'] == 'working' else None,
        day=day_index(a) if a['status'] == 'warming' else None)

async def event(aid, text, level="info", key=None, ttl=0, card=True, cfgkey=None, silent=False):
    """Событие: лог сервера + (если включено) сообщение в Telegram. text — HTML (динамику оборачивать в esc())."""
    try:
        cfg = await notify_cfg()
        if not cfg["enabled"] or (cfgkey and not cfg.get(cfgkey, True)):
            logger.info("[event/off] #%s %s", aid, text.replace("\n", " | ")[:200]); return
        a = await pool.fetchrow("select * from center_accounts where id=$1", aid) if aid else None
        title = (a['label'] or a['first_name'] or ('#' + str(a['id']))) if a else 'Центр аккаунтов'
        msg = log_layout.event_card(title, text, LV.get(level, 'ℹ️'),
                                    acc_card(a) if (card and a) else '')
        notifier.send(msg, key=(f"{aid}:{key}" if key else None), ttl=ttl, silent=silent or level in ("info", "ok", "plan"))
    except Exception as e:
        logger.warning("event: %r", e)

def say(text, level="info", key=None, ttl=0):
    """Системное событие без привязки к аккаунту (синхронно, без БД)."""
    notifier.send(log_layout.event_card('Центр аккаунтов', text, LV.get(level, 'ℹ️')),
                  key=key, ttl=ttl, silent=level in ("info", "ok"))


# ───────────── утилиты ─────────────
def deep(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = deep(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out

def _clamp(v, lo, hi, default):
    try: return max(lo, min(hi, type(default)(v)))
    except (TypeError, ValueError): return default

def sanitize_plan(p):
    """Защита от кривых значений из формы: сломанный план остановил бы планировщик."""
    d = DEFAULT_PLAN
    p["days"] = _clamp(p.get("days"), 1, 30, d["days"])
    for z, (a, b) in list(p["zones"].items()):
        a, b = _clamp(a, 0, 23, 7), _clamp(b, 1, 24, 10)
        p["zones"][z] = [a, b] if b > a else [a, min(24, a + 1)]
    for k, v in p["day_plan"].items():
        lo, hi = _clamp(v["posts"][0], 1, 30, 2), _clamp(v["posts"][1], 1, 30, 7)
        v["posts"] = [min(lo, hi), max(lo, hi)]
        v["zones"] = _clamp(v.get("zones"), 1, 3, 3); v["max_react"] = _clamp(v.get("max_react"), 0, 10, 0)
        v["react"], v["comment"] = bool(v.get("react")), bool(v.get("comment"))
    c0, c1 = _clamp(p["channels_per_session"][0], 1, 5, 1), _clamp(p["channels_per_session"][1], 1, 5, 3)
    p["channels_per_session"] = [min(c0, c1), max(c0, c1)]
    p["react_ratio"] = _clamp(p.get("react_ratio"), 0.0, 1.0, 0.55)
    p["skip_chance"] = _clamp(p.get("skip_chance"), 0.0, 0.5, 0.1)
    p["profile_gap_min"] = _clamp(p.get("profile_gap_min"), 5, 240, 25)
    p["funnel_days"] = _clamp(p.get("funnel_days"), 0, 30, 3)
    for f in d["profile_days"]:
        p["profile_days"][f] = _clamp(p["profile_days"].get(f), 1, 30, 4)
        if p["profile_zones"].get(f) not in p["zones"]: p["profile_zones"][f] = d["profile_zones"][f]
    fa, fd = p["funnel_activity"], d["funnel_activity"]
    fa["enabled"] = bool(fa.get("enabled"))
    fa["start_after_days"] = _clamp(fa.get("start_after_days"), 0, 30, fd["start_after_days"])
    fa["off_day_chance"] = _clamp(fa.get("off_day_chance"), 0.0, 0.9, fd["off_day_chance"])
    s0, s1 = _clamp(fa["sessions"][0], 1, 3, 1), _clamp(fa["sessions"][1], 1, 3, 2); fa["sessions"] = [min(s0, s1), max(s0, s1)]
    q0, q1 = _clamp(fa["posts"][0], 1, 15, 2), _clamp(fa["posts"][1], 1, 15, 5); fa["posts"] = [min(q0, q1), max(q0, q1)]
    fa["max_react"] = _clamp(fa.get("max_react"), 0, 6, fd["max_react"])
    fa["react_ratio"] = _clamp(fa.get("react_ratio"), 0.0, 1.0, fd["react_ratio"])
    fa["comment_chance"] = _clamp(fa.get("comment_chance"), 0.0, 1.0, fd["comment_chance"])
    p["reactions"] = [str(x).strip() for x in p.get("reactions") or [] if str(x).strip()] or d["reactions"]
    p["channel_pool"] = norm_channels(p.get("channel_pool"), 60)
    return p

async def plan_cfg(): return deep(DEFAULT_PLAN, await pool.fetchval("select value from center_settings where key='plan'"))
async def gem_cfg(): return {**DEFAULT_GEMINI, **(await pool.fetchval("select value from center_settings where key='gemini'") or {})}

on_funnel_change = None          # main.py подставляет сюда «толчок»: подхватить изменения воронки сразу, а не через минуту

def _kick_funnel():
    try:
        if on_funnel_change: on_funnel_change()
    except Exception as e: logger.debug("kick funnel: %r", e)

def plan_for(acc, plan):
    """Общий план + индивидуальная настройка аккаунта (её ставит ИИ-ассистент, колонка ai_plan)."""
    try: ov = acc["ai_plan"]
    except (KeyError, TypeError): ov = None
    if not ov: return plan
    try:
        import copy as _copy
        return sanitize_plan(_copy.deepcopy(deep(plan, ov)))
    except Exception as e:
        logger.warning("plan_for #%s: %r", acc["id"], e); return plan

def guess_country(phone):
    for n in (3, 2, 1):
        if phone and phone[:n] in COUNTRY: return COUNTRY[phone[:n]]

def parse_proxy(s):
    if not s: return None
    u = urlparse(s if "://" in s else "socks5://" + s)
    return (u.scheme.replace("socks5h", "socks5"), u.hostname, u.port, True,
            unquote(u.username) if u.username else None, unquote(u.password) if u.password else None)

def norm_proxy(raw):
    """Понимает socks5://user:pass@host:port, host:port, а также формат провайдеров host:port:user:pass (Webshare и др.)."""
    raw = (raw or "").strip()
    if not raw: return None
    if "://" not in raw and "@" not in raw:
        parts = raw.split(":")
        if len(parts) == 4 and parts[1].isdigit(): raw = f"socks5://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
        elif len(parts) == 4 and parts[3].isdigit(): raw = f"socks5://{parts[0]}:{parts[1]}@{parts[2]}:{parts[3]}"   # user:pass:host:port
        elif len(parts) == 2: raw = "socks5://" + raw
    try:
        u = urlparse(raw if "://" in raw else "socks5://" + raw)
        if not u.hostname or not u.port or u.scheme not in ("socks5", "socks5h", "socks4", "http", "https"): raise ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="неверный прокси. Формат: socks5://логин:пароль@хост:порт или хост:порт:логин:пароль")
    return raw

def make_client(sess, proxy, lang, api_id=None, api_hash=None, device=None):
    lang = lang or "ru"; kw = {}
    if device: kw = {k: device[k] for k in ("device_model", "system_version", "app_version") if device.get(k)}
    return TelegramClient(StringSession(sess), api_id or API_ID, api_hash or API_HASH, proxy=parse_proxy(proxy),
                          lang_code=lang, system_lang_code=lang, connection_retries=2, request_retries=2, **kw)

def client_of(acc, sess):
    return make_client(sess, acc["proxy"] if acc["proxy_on"] else None, acc["lang"], acc["api_id"], acc["api_hash"], acc["device"])

def dec(acc): return fernet.decrypt(acc["session_enc"].encode()).decode()

def parse_date(v):
    """'' / None -> None; 'YYYY-MM-DD' (или ISO с временем) -> date; иначе 400 с понятным текстом."""
    v = (str(v) if v is not None else "").strip()
    if not v: return None
    try: return datetime.strptime(v[:10], "%Y-%m-%d").date()
    except ValueError: raise HTTPException(status_code=400, detail="неверная дата, нужен формат ГГГГ-ММ-ДД")

def kyiv_now(): return datetime.now(KYIV)

def day_index(acc):
    if not acc["warmup_started_at"]: return None
    return (kyiv_now().date() - acc["warmup_started_at"].astimezone(KYIV).date()).days + 1

def pub(r):
    d = dict(r)
    for k in ("session_enc", "api_hash", "device"): d.pop(k, None)
    d["day"] = day_index(r)
    d["number"] = bot_no(r)
    d["plan_days"] = ((r["ai_plan"] if "ai_plan" in r.keys() else None) or {}).get("days")   # индивидуальная длительность (ИИ-настройка)
    ws = r["wstate"] or {}
    d["wstate"] = {k: ws[k] for k in ("wait_until", "profile_done", "comment_date", "fa_off", "fails") if k in ws}   # без списков прочитанных постов
    return d

def norm_channels(lst, limit=12):
    out = []
    for x in lst or []:
        x = str(x).strip().replace("https://t.me/", "").replace("http://t.me/", "").replace("t.me/", "").lstrip("@").split("/")[0].split("?")[0]
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", x) and "@" + x not in out: out.append("@" + x)
    return out[:limit]

async def log(aid, kind, text):
    try: await pool.execute("insert into center_logs(account_id,kind,text) values($1,$2,$3)", aid, kind, str(text)[:500])
    except Exception as e: logger.warning("log: %r", e)

async def get_acc(aid):
    r = await pool.fetchrow("select * from center_accounts where id=$1", aid)
    if not r: raise HTTPException(status_code=404, detail="нет такого аккаунта")
    return r

@asynccontextmanager
async def session_of(acc):
    shared = CLIENT_PROVIDER(acc) if CLIENT_PROVIDER else None
    if shared is not None and shared.is_connected():
        yield shared; return
    if acc["status"] == "working":
        raise RuntimeError("аккаунт работает в воронке и ещё не поднят там — подожди минуту (две сессии одновременно запрещены)")
    async with alock(acc["id"]):
        c = client_of(acc, dec(acc)); await c.connect()
        try:
            if not await c.is_user_authorized(): raise RuntimeError("сессия мертва")
            yield c
        finally:
            await c.disconnect()

async def funnel_accounts():
    """Для основного бота: аккаунты, перенесённые в воронку (сессия уже расшифрована). Аккаунты из переменных (source=env) сюда не входят — они уже запущены ботом."""
    if pool is None or fernet is None: return []
    rows = await pool.fetch(f"select {LITE} from center_accounts where status='working' and farm_enabled and coalesce(source,'center')<>'env' order by id")
    out = []
    for r in rows:
        try: sess = dec(r)
        except Exception as e:
            logger.error("center #%s: не расшифровать сессию (%r) — проверь FERNET_KEY", r["id"], e); continue
        out.append({**pub(r), "session": sess, "api_id": r["api_id"] or API_ID, "api_hash": r["api_hash"] or API_HASH,
                    "proxy": r["proxy"] if r["proxy_on"] else None, "device": r["device"] or {},
                    "number": FUNNEL_BASE + r["id"]})
    return out


async def funnel_meta():
    """Даты для админки: когда аккаунт перенесён в воронку и до какого числа в боте идёт его обычный прогрев.
    Ключ — НОМЕР АККАУНТА В БОТЕ (для аккаунтов из переменных — N, для перенесённых из центра — 100 + id)."""
    if pool is None: return {}
    rows = await pool.fetch("""select id, bot_number, source, moved_at, funnel_warmup_until, registered_at, created_at, added_manual, worked_days_before
        from center_accounts where status='working' and farm_enabled""")
    return {bot_no(r): {"center_id": r["id"], "source": r["source"] or "center", "moved_at": r["moved_at"], "funnel_warmup_until": r["funnel_warmup_until"],
                        "registered_at": r["registered_at"], "created_at": r["created_at"], "added_manual": r["added_manual"],
                        "worked_days_before": r["worked_days_before"] or 0} for r in rows}


async def funnel_activity_info():
    """Фоновая активность центра у аккаунтов в воронке (чтение/реакции/комментарии) — для карточек админки. Ключ — id в центре."""
    if pool is None: return {}
    rows = await pool.fetch(f"select {LITE} from center_accounts where status='working' and farm_enabled")
    if not rows: return {}
    ids = [r["id"] for r in rows]; plan = await plan_cfg(); now = kyiv_now()
    d0 = now.replace(hour=0, minute=0, second=0, microsecond=0); d1 = d0 + timedelta(days=1)
    today = {r["account_id"]: r for r in await pool.fetch("""select account_id,
        count(*) filter (where status='done') as done, count(*) filter (where status='pending') as pending
        from center_tasks where account_id = any($1) and kind='session' and run_at >= $2 and run_at < $3 group by account_id""", ids, d0, d1)}
    nxt = {r["account_id"]: r["n"] for r in await pool.fetch("""select account_id, min(run_at) as n from center_tasks
        where account_id = any($1) and kind='session' and status='pending' and run_at > now() group by account_id""", ids)}
    com = {r["account_id"]: r["n"] for r in await pool.fetch("select account_id, count(*) as n from center_logs where kind='comment' and account_id = any($1) group by account_id", ids)}
    last = {r["account_id"]: r for r in await pool.fetch("select distinct on (account_id) account_id, ts, text from center_logs where kind='comment' and account_id = any($1) order by account_id, ts desc", ids)}
    acts = {r["account_id"]: r for r in await pool.fetch("""select account_id,
        count(*) filter (where kind='read' and ts >= $2) as reads_today, count(*) filter (where kind='react' and ts >= $2) as reacts_today,
        count(*) filter (where kind='comment' and ts >= $2) as comments_today, max(ts) as last_ts
        from center_activity where account_id = any($1) group by account_id""", ids, d0)}
    out = {}
    for r in rows:
        fa = plan_for(r, plan)["funnel_activity"]; ws = r["wstate"] or {}; t = today.get(r["id"]); ac_ = acts.get(r["id"])
        wait = 0
        if r["moved_at"] and (r["source"] or "center") != "env": wait = max(0, fa["start_after_days"] - (now.date() - r["moved_at"].astimezone(KYIV).date()).days)
        out[bot_no(r)] = {"center_id": r["id"], "enabled": bool(fa["enabled"]), "paused": bool(ws.get("fa_off")), "starts_in_days": wait, "channels": len(r["channels"] or []),
                        "today_done": int(t["done"]) if t else 0, "today_pending": int(t["pending"]) if t else 0,
                        "next_run": nxt[r["id"]].isoformat() if nxt.get(r["id"]) else None, "comments_total": int(com.get(r["id"], 0)),
                        "last_comment_at": last[r["id"]]["ts"].isoformat() if last.get(r["id"]) else None,
                        "last_comment": (last[r["id"]]["text"] or "")[:140] if last.get(r["id"]) else None,
                        "reads_today": int(ac_["reads_today"]) if ac_ else 0, "reacts_today": int(ac_["reacts_today"]) if ac_ else 0,
                        "comments_today": int(ac_["comments_today"]) if ac_ else 0, "last_activity_at": ac_["last_ts"].isoformat() if ac_ and ac_["last_ts"] else None,
                        "spam_status": r["spam_status"], "appeal_state": (r["appeal"] or {}).get("state"), "source": r["source"] or "center"}
    return out


# ───────────── данные аккаунта ─────────────
async def check_spam(c):
    async with c.conversation("SpamBot", timeout=30) as conv:
        await conv.send_message("/start"); r = await conv.get_response()
    return spam_state(r.raw_text), r.raw_text[:400]

async def store_spam(aid, st, txt):
    """Записать результат проверки. Нераспознанный ответ бота не затирает известный статус (раньше он превращался в «спамблок»)."""
    await pool.execute("""update center_accounts set spam_status=case when $2='unknown' then spam_status else $2 end,
        spam_text=$3, spam_checked_at=now() where id=$1""", aid, st, txt)

async def ensure_spam(c, acc):
    last = acc["spam_checked_at"]
    if acc["spam_status"] in ("free", "limited") and last and datetime.now(timezone.utc) - last < timedelta(hours=12):
        return acc["spam_status"]
    st, txt = await check_spam(c)
    await store_spam(acc["id"], st, txt)
    return st if st != "unknown" else acc["spam_status"]

async def collect_info(aid, c, spam=False):
    me = await c.get_me(); av = None
    try:
        b = await c.download_profile_photo("me", file=bytes, download_big=False)
        if b: av = "data:image/jpeg;base64," + base64.b64encode(b).decode()
    except Exception: pass
    pw = await c(functions.account.GetPasswordRequest())
    q = dict(tg_id=me.id, username=me.username, first_name=me.first_name, last_name=me.last_name,
             phone=me.phone, avatar=av, has_2fa=bool(pw.has_password))
    if spam:
        st, txt = await check_spam(c)
        q.update(spam_text=txt, spam_checked_at=datetime.now(timezone.utc))
        if st != "unknown": q["spam_status"] = st
    sets = ",".join(f"{k}=${i+2}" for i, k in enumerate(q))
    await pool.execute(f"update center_accounts set {sets}, last_seen_ok=now(), last_error=null where id=$1", aid, *q.values())

async def refresh(aid, spam=True):
    acc = await get_acc(aid); t0 = time.time()
    try:
        async with session_of(acc) as c:
            ms = int((time.time() - t0) * 1000); await collect_info(aid, c, spam)
        await pool.execute("update center_accounts set proxy_status=$2, proxy_ms=$3 where id=$1", aid,
                           "ok" if acc["proxy_on"] and acc["proxy"] else "off", ms)
        await log(aid, "info", "данные обновлены")
    except Exception as e:
        dead = isinstance(e, DEAD_ERRORS) or "мертва" in str(e)
        await pool.execute("""update center_accounts set last_error=$2, status=case when $3 then 'dead' else status end,
            proxy_status=case when proxy_on and not $3 then 'dead' else proxy_status end where id=$1""", aid, repr(e)[:300], dead)
        await log(aid, "error", f"обновление: {e!r}")
        if dead: await event(aid, f"<b>СЕССИЯ МЕРТВА</b>\n{esc(repr(e)[:200])}", "crit", key="dead", ttl=3600)
        else: await event(aid, f"Не удалось подключиться:\n{esc(repr(e)[:200])}", "warn", key="conn", ttl=900)
        raise

async def save_new(c, proxy, lang, label=None, extra=None):
    extra = extra or {}
    me = await c.get_me()
    sess = fernet.encrypt(StringSession.save(c.session).encode()).decode()
    ir = getattr(c, "_init_request", None)
    dev = {"device_model": ir.device_model, "system_version": ir.system_version, "app_version": ir.app_version} if ir else {}
    aid = await pool.fetchval("""
        insert into center_accounts(label,phone,tg_id,session_enc,lang,country,proxy,proxy_on,api_id,api_hash,device,registered_at,notes)
        values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
        on conflict (tg_id) do update set session_enc=excluded.session_enc, last_error=null,
            registered_at=coalesce(excluded.registered_at, center_accounts.registered_at),
            notes=coalesce(excluded.notes, center_accounts.notes),
            status=case when center_accounts.status in ('dead','banned') then 'new' else center_accounts.status end
        returning id""", (label or "").strip() or me.first_name or str(me.id), me.phone, me.id, sess, lang or "ru",
        guess_country(me.phone or ""), proxy or None, bool(proxy), c.api_id, c.api_hash, dev,
        parse_date(extra.get("registered_at")), (extra.get("notes") or "").strip() or None)
    try: await collect_info(aid, c, spam=True)                    # при добавлении: сразу проверяем спамблок
    except Exception as e:
        logger.warning("save_new: спамблок не проверен: %r", e); await collect_info(aid, c)
    await log(aid, "info", "аккаунт добавлен"); await c.disconnect()
    await event(aid, "Аккаунт <b>добавлен</b> в центр.", "ok")
    return aid


async def adopt_bot_account(bot_acc):
    """Аккаунт, запущенный ботом из переменной TELEGRAM_SESSION_N (или созданный раньше воронки), заводится в центре как
    «в воронке, source=env». Благодаря этому у него появляются ВСЕ функции центра: журнал активности (чтение, реакции, комментарии),
    проверка и снятие спамблока (ИИ-автопилот), ИИ-настройка. Свою сессию центр не открывает — берёт клиента бота.
    Вызывается из main.run_account после успешного старта. Повторный вызов (рестарт) безопасен."""
    if not ready() or bot_acc is None or getattr(bot_acc, "me", None) is None or getattr(bot_acc, "center_id", None): return None
    me = bot_acc.me; c = bot_acc.client
    try:
        sess = fernet.encrypt(StringSession.save(c.session).encode()).decode()
        ir = getattr(c, "_init_request", None)
        dev = {"device_model": ir.device_model, "system_version": ir.system_version, "app_version": ir.app_version} if ir else {}
        lang = (getattr(ir, "lang_code", None) or "ru") if ir else "ru"
        row = await pool.fetchrow("""
            insert into center_accounts(label,phone,tg_id,username,first_name,last_name,session_enc,lang,country,api_id,api_hash,device,
                                        status,farm_enabled,warmup_enabled,source,bot_number)
            values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,'working',true,false,'env',$13)
            on conflict (tg_id) do update set session_enc=excluded.session_enc, source='env', bot_number=excluded.bot_number,
                username=excluded.username, first_name=excluded.first_name, last_name=excluded.last_name,
                phone=coalesce(excluded.phone, center_accounts.phone), warmup_enabled=false, last_error=null,
                status=case when center_accounts.source='env' then center_accounts.status else 'working' end,
                farm_enabled=case when center_accounts.source='env' then center_accounts.farm_enabled else true end
            returning id, (xmax = 0) as inserted""",
            bot_acc.label, getattr(me, "phone", None), me.id, getattr(me, "username", None), getattr(me, "first_name", None), getattr(me, "last_name", None),
            sess, lang, guess_country(getattr(me, "phone", None) or ""), c.api_id, c.api_hash, dev, bot_acc.number)
    except Exception as e:
        logger.warning("adopt #%s: %r", getattr(bot_acc, "label", "?"), e); return None
    cid = row["id"]; bot_acc.center_id = cid; bot_acc.env_owned = True
    if row["inserted"]:
        await log(cid, "info", f"аккаунт из переменной сессии подключён к центру (бот «{bot_acc.label}»)")
        await activity.rec(pool, cid, "session", text=f"Аккаунт «{bot_acc.label}» подключён к центру: доступны активность, спамблок и ИИ")
        await event(cid, f"Аккаунт <b>«{esc(bot_acc.label)}»</b> (из переменной сессии) подключён к центру: журнал активности, проверка и снятие спамблока (ИИ) теперь работают и для него.", "ok")
    async def _fill():                                           # данные профиля — позже и мягко, чтобы не нагружать запуск
        await asyncio.sleep(random.uniform(40, 120))
        try: await collect_info(cid, c)
        except Exception as e: logger.debug("adopt fill #%s: %r", cid, e)
    asyncio.create_task(_fill())
    _kick_funnel()
    return cid

# ───────────── Gemini ─────────────
def clean_comment(t):
    t = re.sub(r"^(коммент\w*|комент\w*|відгук|ответ|відповідь|comment|reply)\s*[:\-–—]\s*", "", t.strip(), flags=re.I)
    t = re.sub(r"https?://\S+|t\.me/\S+|@\w+|#\w+", "", t)
    t = re.sub(r"[*_`>~]+", "", t); t = re.sub(r"\s+", " ", t).strip().strip("\"'«»“”").strip()
    if len(t) > 140:
        m = re.match(r"(.{8,140}?[.!?…])(\s|$)", t)
        t = m.group(1) if m else t[:140].rsplit(" ", 1)[0]
    if t.endswith(".") and random.random() < 0.7: t = t[:-1]
    return t

def post_lang(text):
    """uk / ru / en — по буквам; нужен, чтобы комментарий был на языке поста."""
    if re.search(r"[іїєґІЇЄҐ]", text): return "uk"
    if re.search(r"[ыэъёЫЭЪЁ]", text): return "ru"
    if re.search(r"[а-яА-Я]", text): return "ru"
    return "en" if re.search(r"[A-Za-z]", text) else None

LANG_NAME = {"uk": "українською", "ru": "по-русски", "en": "in English"}

RU_ONLY = {"что", "это", "как", "они", "его", "она", "уже", "тоже", "только", "если", "будет", "будут", "есть", "нет", "вот",
           "очень", "просто", "зачем", "почему", "когда", "эти", "лить", "воду", "быть", "можно", "надо", "тебя", "меня", "нас", "вас",
           "всё", "все", "ещё", "или", "чтобы", "потому", "кто", "где", "тут", "здесь", "сейчас", "опять", "снова", "хотя", "даже"}
UK_ONLY = {"що", "це", "вони", "його", "вона", "вже", "теж", "тільки", "якщо", "буде", "будуть", "є", "ні", "дуже", "просто", "навіщо",
           "чому", "коли", "ці", "лити", "воду", "бути", "можна", "треба", "тебе", "мене", "нас", "вас", "все", "ще", "або", "щоб",
           "тому", "хто", "де", "тут", "зараз", "знову", "хоча", "навіть", "мені", "тобі", "дякую", "привіт"}

def lang_ok(lang, comment):
    words = set(re.findall(r"[а-яіїєґё']+", comment.lower()))
    if lang == "uk": return not re.search(r"[ыэъёЫЭЪЁ]", comment) and not (words & (RU_ONLY - UK_ONLY))
    if lang == "ru": return not re.search(r"[іїєґІЇЄҐ]", comment) and not (words & (UK_ONLY - RU_ONLY))
    if lang == "en": return not re.search(r"[а-яА-ЯіїєґІЇЄҐ]", comment)
    return True

async def gemini_comment(post_text, g):
    """Комментарий через GeminiRouter (gemini_router.py): ранжирование моделей по скорости, хеджинг, ротация ключей.
    Язык ответа жёстко совпадает с языком поста (одна повторная попытка, иначе SKIP)."""
    lang = post_lang(post_text)
    hint = f"\nЯЗЫК ПОСТА: {LANG_NAME[lang]}. Комментарий ТОЛЬКО на этом же языке, без смешения языков." if lang else ""
    avoid = ("\nНе повторяй эти комментарии:\n- " + "\n- ".join(RECENT[-8:])) if RECENT else ""
    for attempt in range(2):
        raw, model = await gemini_router.router.generate(
            g["prompt"], f"{avoid}{hint}\n\nПОСТ:\n{post_text[:1800]}",
            temperature=float(g["temperature"]), max_tokens=1024, prefer=(g.get("model") or "").strip() or None)
        if not raw or raw.upper().startswith("SKIP"): return "SKIP"
        t = clean_comment(raw)
        if len(t) < 3 or t in RECENT: return "SKIP"
        if lang_ok(lang, t): break
        hint += f"\nПОПЕРЕДНЯ СПРОБА БУЛА НЕ ТІЄЮ МОВОЮ. Напиши ще раз {LANG_NAME.get(lang, '')}."
    else:
        return "SKIP"
    RECENT.append(t); del RECENT[:-20]
    return t


# ───────────── планировщик ─────────────
def zone_bounds(plan, z, d):
    h0, h1 = plan["zones"][z]
    end = datetime(d.year, d.month, d.day, tzinfo=KYIV) + timedelta(hours=h1)
    return (datetime(d.year, d.month, d.day, tzinfo=KYIV) + timedelta(hours=h0), end)

def pick_time(a, b, taken, gap_min, prev_clock=None):
    b = b - timedelta(minutes=10)
    if b <= a: return None
    for _ in range(40):
        t = a + timedelta(seconds=random.uniform(0, (b - a).total_seconds()))
        if any(abs((t - x).total_seconds()) < gap_min * 60 for x in taken): continue
        if prev_clock is not None and abs(t.hour * 60 + t.minute - prev_clock) < 25: continue   # не в то же время, что вчера
        return t
    return None

def has_profile_data(pp, f):
    return bool({"name": pp.get("first_name"), "username": pp.get("username"), "avatar": pp.get("avatar"), "bio": pp.get("bio")}[f])

async def plan_day(acc, plan):
    ws = dict(acc["wstate"] or {}); now = kyiv_now(); today = now.date()
    if ws.get("plan_date") == str(today): return
    d = day_index(acc)
    if d > plan["days"]:
        await pool.execute("update center_accounts set status='ready', warmup_enabled=false where id=$1", acc["id"])
        await pool.execute("delete from center_tasks where account_id=$1 and status='pending'", acc["id"])
        await log(acc["id"], "info", f"прогрев {plan['days']} дн. завершён → «готов», можно переносить в воронку")
        await event(acc["id"], f"Прогрев <b>{plan['days']} дн. завершён</b>. Аккаунт готов — можно переносить в основную воронку.", "done"); return
    dc = plan["day_plan"].get(str(d)) or plan["day_plan"]["default"]
    earliest = now + timedelta(minutes=3)
    if not ws.get("planned_once"):                       # свежую сессию не дёргаем сразу после входа
        earliest = now + timedelta(minutes=random.randint(12, 35)); ws["planned_once"] = True
    ahead = [z for z in plan["zones"] if zone_bounds(plan, z, today)[1] - earliest > timedelta(minutes=25)]
    clocks, taken, tasks = dict(ws.get("clock") or {}), [], []
    if ahead:
        chosen = random.sample(ahead, min(dc["zones"], len(ahead)))
        if d >= 3 and len(chosen) >= 3 and random.random() < plan["skip_chance"]: chosen.remove(random.choice(chosen))
        cz = random.choice(chosen) if dc["comment"] else None
        for z in chosen:
            a, b = zone_bounds(plan, z, today)
            t = pick_time(max(a, earliest), b, taken, plan["profile_gap_min"], clocks.get(z))
            if t: taken.append(t); clocks[z] = t.hour * 60 + t.minute; tasks.append((t, "session", {"zone": z, "comment": z == cz}))
    pp, done = acc["profile_plan"] or {}, set(ws.get("profile_done") or [])
    for f in ("name", "username", "avatar", "bio"):
        if f in done or d < plan["profile_days"][f] or not has_profile_data(pp, f): continue
        z = plan["profile_zones"][f]
        if z not in ahead: continue
        a, b = zone_bounds(plan, z, today)
        t = pick_time(max(a, earliest), b, taken, plan["profile_gap_min"])
        if t: taken.append(t); tasks.append((t, "p_" + f, {"zone": z}))
    for t, kind, payload in tasks:
        await pool.execute("insert into center_tasks(account_id,run_at,kind,payload) values($1,$2,$3,$4)", acc["id"], t, kind, payload)
    ws.update(plan_date=str(today), clock=clocks)
    await pool.execute("update center_accounts set wstate=$2 where id=$1", acc["id"], ws)
    _pl = ", ".join(f"{k} {t.strftime('%H:%M')}" for t, k, _ in sorted(tasks, key=lambda x: x[0])) or "задач на сегодня нет"
    await log(acc["id"], "plan", f"день {d}: " + _pl)
    await event(acc["id"], f"План на день {d}: {esc(_pl)}", "plan", cfgkey="plan", card=False)


async def plan_funnel_day(acc, plan):
    """Фоновая активность аккаунта, который уже работает в боте: 0–2 лёгкие сессии в день в обычных зонах,
    иногда выходной, комментарий не каждый день. Идёт через клиент бота (вторая сессия не открывается)."""
    fa = plan["funnel_activity"]; ws = dict(acc["wstate"] or {}); now = kyiv_now(); today = now.date()
    if not fa["enabled"] or ws.get("fa_off") or ws.get("fa_plan_date") == str(today): return
    if acc["moved_at"] and (acc["source"] or "center") != "env" and (today - acc["moved_at"].astimezone(KYIV).date()).days < fa["start_after_days"]: return
    if not CLIENT_PROVIDER or CLIENT_PROVIDER(acc) is None: return          # в боте ещё не поднят
    if not acc["channels"]:
        await auto_channels(acc["id"], quiet=True); acc = await get_acc(acc["id"])
        if not acc["channels"]:
            ws["fa_plan_date"] = str(today); await pool.execute("update center_accounts set wstate=$2 where id=$1", acc["id"], ws)
            await log(acc["id"], "warn", "фоновая активность не запущена: у аккаунта нет каналов, а в общем пуле меньше 5 (Настройки плана → пул каналов)")
            await activity.rec(pool, acc["id"], "error", text="Фоновая активность не запущена: нет каналов (добавьте каналы аккаунту или не менее 5 в общий пул)", ok=False)
            return
    ws["fa_plan_date"] = str(today); clocks = dict(ws.get("fa_clock") or {}); tasks = []
    if random.random() >= fa["off_day_chance"]:
        earliest = now + timedelta(minutes=random.randint(5, 25))
        ahead = [z for z in plan["zones"] if zone_bounds(plan, z, today)[1] - earliest > timedelta(minutes=25)]
        chosen = random.sample(ahead, min(random.randint(*fa["sessions"]), len(ahead)))
        cz = random.choice(chosen) if chosen and random.random() < fa["comment_chance"] else None
        taken = []
        for z in chosen:
            a, b = zone_bounds(plan, z, today)
            t = pick_time(max(a, earliest), b, taken, plan["profile_gap_min"], clocks.get(z))
            if t: taken.append(t); clocks[z] = t.hour * 60 + t.minute; tasks.append((t, z, z == cz))
    ws["fa_clock"] = clocks
    for t, z, c in tasks:
        await pool.execute("insert into center_tasks(account_id,run_at,kind,payload) values($1,$2,'session',$3)",
                           acc["id"], t, {"zone": z, "comment": c, "funnel": True})
    await pool.execute("update center_accounts set wstate=$2 where id=$1", acc["id"], ws)
    _pl = ", ".join(f"{t.strftime('%H:%M')}" for t, _, _ in sorted(tasks)) or "сегодня выходной"
    await log(acc["id"], "plan", "воронка, активность: " + _pl)
    await event(acc["id"], f"Воронка, фоновая активность на сегодня: {esc(_pl)}", "plan", cfgkey="plan", card=False)


# ───────────── выполнение ─────────────
async def do_session(c, acc, ws, plan, p):
    d = day_index(acc); dc = p.get("dc") or plan["day_plan"].get(str(d)) or plan["day_plan"]["default"]
    chans = acc["channels"] or []
    if not chans: raise RuntimeError("не заданы каналы для чтения")
    lo, hi = plan["channels_per_session"]
    total = random.randint(*dc["posts"]); k = max(1, min(random.randint(lo, hi), len(chans), total))
    picked = random.sample(chans, k); counts = [1] * k
    for _ in range(total - k): counts[random.randrange(k)] += 1
    n_react = 0 if not dc["react"] else max(1, min(round(total * plan["react_ratio"]), dc["max_react"] or 99))
    read_log, seen = [], ws.setdefault("read", {})
    for ch, cnt in zip(picked, counts):
        try: ent = await c.get_entity(ch)
        except errors.FloodWaitError: raise
        except Exception as e:
            await log(acc["id"], "error", f"{ch}: {e!r}")
            await activity.rec(pool, acc["id"], "error", channel=ch, text=f"канал недоступен: {type(e).__name__}", ok=False); continue
        if ch not in ws.setdefault("joined", []):            # вступаем лениво, по одному каналу за раз
            try:
                await c(functions.channels.JoinChannelRequest(ent))
                await activity.rec(pool, acc["id"], "join", channel=ch, text=getattr(ent, "title", None))
            except errors.FloodWaitError: raise
            except Exception as e: await activity.rec(pool, acc["id"], "error", channel=ch, text=f"не удалось вступить: {type(e).__name__}", ok=False)
            ws["joined"].append(ch); await asyncio.sleep(random.uniform(3, 9))
        old = set(seen.get(ch, []))
        cand = [m for m in await c.get_messages(ent, limit=40) if not m.action and m.id not in old]
        take = random.sample(cand, min(cnt, len(cand))); read_ids = []
        for m in sorted(take, key=lambda m: -m.id):
            await c(functions.messages.GetMessagesViewsRequest(peer=ent, id=[m.id], increment=True))
            read_ids.append(m.id); read_log.append((ent, ch, m))
            await activity.rec(pool, acc["id"], "read", channel=ch, post_id=m.id, post_text=m.raw_text or "(пост без текста: медиа)",
                               meta={"views": getattr(m, "views", None), "post_date": m.date.isoformat() if m.date else None, "funnel": bool(p.get("funnel"))})
            await asyncio.sleep(random.uniform(2, 6) + min(len(m.raw_text or ""), 700) / random.uniform(60, 110))
        if read_ids:
            await c.send_read_acknowledge(ent, max_id=max(read_ids))
            seen[ch] = (list(old) + read_ids)[-300:]
    if not read_log:
        await activity.rec(pool, acc["id"], "session", text="Сессия: новых постов в каналах нет", ok=True)
        return "нет новых постов"
    reacted = []
    if n_react:
        pool_ = read_log[:]; random.shuffle(pool_)
        for ent, ch, m in pool_:
            if len(reacted) >= n_react: break
            emo = random.choice(plan["reactions"])
            try:
                await c(functions.messages.SendReactionRequest(peer=ent, msg_id=m.id, reaction=[types.ReactionEmoji(emoticon=emo)]))
                reacted.append((ent, ch, m)); await asyncio.sleep(random.uniform(3, 10))
                await activity.rec(pool, acc["id"], "react", channel=ch, post_id=m.id, post_text=m.raw_text or "(пост без текста: медиа)", emoji=emo)
            except errors.FloodWaitError: raise
            except Exception as e:
                await activity.rec(pool, acc["id"], "error", channel=ch, post_id=m.id, emoji=emo, text=f"реакция не поставлена: {type(e).__name__}", ok=False); continue
    today = str(kyiv_now().date()); note = ""
    want = dc["comment"] and ws.get("comment_date") != today and (p.get("comment") or ws.get("comment_retry") == today)
    if want and reacted:
        note = await try_comment(c, acc, ws, reacted, today)
    elif want:
        ws["comment_retry"] = today
    return f"каналов {len(picked)}, постов {len(read_log)}, реакций {len(reacted)}" + (f", {note}" if note else "")

async def try_comment(c, acc, ws, reacted, today):
    if await ensure_spam(c, acc) == "limited":
        ws["comment_retry"] = None
        await activity.rec(pool, acc["id"], "session", text="Комментарий пропущен: на аккаунте спамблок", ok=False)
        return "комментарий пропущен: спамблок"
    g = await gem_cfg()
    if not (g["enabled"] and GEMINI_KEY):
        await activity.rec(pool, acc["id"], "session", text="Комментарий пропущен: Gemini выключен или нет ключа", ok=False)
        return "комментарий пропущен: Gemini выключен"
    hist = ws.setdefault("commented", {}); cutoff = str(kyiv_now().date() - timedelta(days=3))
    for k in [k for k, v in hist.items() if v < cutoff]: hist.pop(k)
    # свежие посты, каналы без недавних комментариев — вперёд
    order = sorted(reacted, key=lambda x: (x[1] in hist, random.random()))
    now_utc = datetime.now(timezone.utc)
    for ent, ch, m in order:
        if not (getattr(m.replies, "comments", False) and (m.raw_text or "").strip()): continue
        if m.date and now_utc - m.date > timedelta(hours=72): continue       # под старыми постами не пишем
        try:
            text = await gemini_comment(m.raw_text, g)
            if text == "SKIP":
                await activity.rec(pool, acc["id"], "session", channel=ch, post_id=m.id, post_text=m.raw_text, text="ИИ не стал комментировать этот пост (реклама, политика или нечего сказать)")
                continue
            try:
                r = await c(functions.messages.GetDiscussionMessageRequest(peer=ent, msg_id=m.id))
                disc = next((x for x in r.chats if getattr(x, "megagroup", False)), None)
                if disc and disc.id not in ws.setdefault("joined_disc", []):
                    try:
                        await c(functions.channels.JoinChannelRequest(disc))
                        await activity.rec(pool, acc["id"], "join", channel=ch, text="чат обсуждений канала")
                    except errors.FloodWaitError: raise
                    except Exception: pass
                    ws["joined_disc"].append(disc.id); await asyncio.sleep(random.uniform(4, 10))
            except errors.FloodWaitError: raise
            except Exception: pass
            await asyncio.sleep(random.uniform(15, 60))                      # «читаем» пост и ветку
            async with c.action(ent, "typing"): await asyncio.sleep(min(9, 1.5 + len(text) * random.uniform(0.08, 0.16)))
            sent = await c.send_message(ent, text, comment_to=m.id)
            ws["comment_date"] = today; ws["comment_retry"] = None; hist[ch] = today
            await log(acc["id"], "comment", f"{ch}: {text}")
            await activity.rec(pool, acc["id"], "comment", channel=ch, post_id=m.id, post_text=m.raw_text, text=text,
                               comment_id=getattr(sent, "id", None))
            await event(acc["id"], f"Оставлен комментарий в {esc(ch)}:\n«{esc(text)}»", "comment", cfgkey="comments", card=False)
            return "комментарий оставлен"
        except errors.FloodWaitError: raise
        except Exception as e:
            await log(acc["id"], "error", f"комментарий {ch}: {e!r}")
            if "Gemini" in str(e): await event(acc["id"], f"Gemini не отвечает, комментарии не пишутся:\n{esc(e)}", "warn", key="gemini", ttl=1800, card=False)
    ws["comment_retry"] = today
    return "комментарий: не нашлось подходящего поста, попробую в следующей сессии"

async def do_profile(c, acc, ws, kind):
    f, pp = kind[2:], acc["profile_plan"] or {}
    if f == "name":
        await c(functions.account.UpdateProfileRequest(first_name=pp["first_name"], last_name=pp.get("last_name") or ""))
    elif f == "username":
        try: await c(functions.account.UpdateUsernameRequest(pp["username"].lstrip("@")))
        except errors.UsernameOccupiedError: raise RuntimeError(f"юзернейм @{pp['username']} занят — задай другой")
    elif f == "bio":
        await c(functions.account.UpdateProfileRequest(about=pp["bio"][:70]))
    elif f == "avatar":
        raw = base64.b64decode(pp["avatar"].split(",", 1)[1])
        up = await c.upload_file(io.BytesIO(raw), file_name="photo.jpg")
        await c(functions.photos.UploadProfilePhotoRequest(file=up))
    ws.setdefault("profile_done", []).append(f)
    await collect_info(acc["id"], c)
    await activity.rec(pool, acc["id"], "profile", text=f"Профиль: {({'name': 'имя', 'username': 'юзернейм', 'avatar': 'аватарка', 'bio': 'описание'}).get(f, f)} установлено")
    return f"профиль: {f} установлен"

TK_RU = {"session": "сессия", "p_name": "профиль: имя", "p_username": "профиль: юзернейм", "p_avatar": "профиль: аватарка", "p_bio": "профиль: описание"}
ZN_RU = {"morning": "утро", "day": "день", "evening": "вечер"}

async def run_task(t, plan):
    acc = await get_acc(t["account_id"]); ws = dict(acc["wstate"] or {}); status, res = "done", "ok"
    plan = plan_for(acc, plan)
    pl = dict(t["payload"] or {}); funnel = bool(pl.get("funnel"))
    if funnel:                                          # лёгкая фоновая сессия для аккаунта в воронке
        fa = plan["funnel_activity"]
        pl["dc"] = {"zones": 1, "posts": fa["posts"], "react": fa["max_react"] > 0, "comment": True, "max_react": fa["max_react"]}
        plan = {**plan, "react_ratio": fa["react_ratio"], "channels_per_session": [1, 2]}
    await pool.execute("update center_tasks set status='running' where id=$1", t["id"])
    pause = False; dead = False; flood_sec = 0
    try:
        if (ws.get("wait_until") or 0) > time.time(): status, res = "missed", "пропущено: flood-wait"
        else:
            async def job():
                async with session_of(acc) as c:
                    return await (do_session(c, acc, ws, plan, pl) if t["kind"] == "session" else do_profile(c, acc, ws, t["kind"]))
            res = await asyncio.wait_for(job(), 900)
            ws["fails"] = 0
            await pool.execute("update center_accounts set last_seen_ok=now(), last_error=null where id=$1", acc["id"])
    except errors.FloodWaitError as e:
        ws["wait_until"] = time.time() + e.seconds + 60; status, res = "failed", f"FloodWait {e.seconds}с"
        flood_sec = e.seconds
    except Exception as e:
        status, res = "failed", (repr(e) if str(e) == "" else f"{type(e).__name__}: {e}")[:300]
        dead = (isinstance(e, DEAD_ERRORS) or "мертва" in str(e)) and not funnel   # судьбу аккаунта в воронке решает сам бот
        if funnel and "ещё не поднят" in str(e): status, res = "missed", "аккаунт ещё не запущен в боте"
        elif t["kind"] == "session" and not dead:
            ws["fails"] = ws.get("fails", 0) + 1
            pause = ws["fails"] >= 3                                  # 3 сбоя подряд — не долбим аккаунт дальше
        if not funnel:
            await pool.execute("update center_accounts set last_error=$2, status=case when $3 then 'dead' else status end where id=$1", acc["id"], res, dead)
    if pause and funnel: ws["fa_off"] = True
    await pool.execute("update center_accounts set wstate=$2 where id=$1", acc["id"], ws)
    await pool.execute("update center_tasks set status=$2, result=$3, done_at=now() where id=$1", t["id"], status, res)
    await log(acc["id"], "task" if status == "done" else "error", f"{t['kind']}: {res}")
    if t["kind"] == "session":
        await activity.rec(pool, acc["id"], "session", ok=(status == "done"), text=("Сессия завершена: " if status == "done" else "Сессия не удалась: ") + res,
                           meta={"funnel": funnel, "zone": pl.get("zone"), "status": status})
    # --- уведомления ---
    tag = f"{TK_RU.get(t['kind'], t['kind'])}" + (f" ({ZN_RU.get(pl.get('zone'), pl.get('zone'))})" if pl.get("zone") else "") + (" · воронка" if funnel else "")
    if status == "done": await event(acc["id"], f"<b>{esc(tag)}</b>\n{esc(res)}", "ok", cfgkey="task_results", card=False)
    elif status == "missed": await event(acc["id"], f"<b>{esc(tag)}</b> пропущена\n{esc(res)}", "info", cfgkey="task_results", card=False)
    elif dead: await event(acc["id"], f"<b>СЕССИЯ МЕРТВА</b> при задаче «{esc(tag)}»\n{esc(res)}", "crit", key="dead", ttl=3600)
    elif flood_sec >= 3600: await event(acc["id"], f"<b>FloodWait {flood_sec // 60} мин</b> при «{esc(tag)}»", "warn", key="flood", ttl=3600)
    else: await event(acc["id"], f"<b>Ошибка: {esc(tag)}</b>\n{esc(res)}", "warn", key="taskfail", ttl=600)
    if pause and funnel:
        await pool.execute("delete from center_tasks where account_id=$1 and status='pending'", acc["id"])
        await log(acc["id"], "error", "фоновая активность в воронке отключена для этого аккаунта: 3 неудачные сессии подряд (на бота это не влияет)")
        await event(acc["id"], "Фоновая активность в воронке <b>отключена</b>: 3 неудачные сессии подряд (на работу бота не влияет).", "warn")
    elif pause:
        await pool.execute("update center_accounts set warmup_enabled=false where id=$1", acc["id"])
        await pool.execute("delete from center_tasks where account_id=$1 and status='pending'", acc["id"])
        await log(acc["id"], "error", "прогрев поставлен на паузу: 3 неудачные сессии подряд. Проверь прокси/аккаунт и запусти снова")
        await event(acc["id"], "Прогрев поставлен <b>на паузу</b>: 3 неудачные сессии подряд. Проверь прокси и аккаунт, затем нажми «Запустить».", "crit")

RUNNER_POLL_SEC = int(os.environ.get("CENTER_POLL_SEC", "60"))

async def runner_loop():
    await asyncio.sleep(15); last_clean = 0
    while True:
        try:
            today = str(kyiv_now().date())
            # Тянем строки только тех, кому сегодня ещё нужен план (раньше — все аккаунты целиком каждые 30 с)
            warm = await pool.fetch(f"""select {LITE_PLAN} from center_accounts where status='warming' and warmup_enabled
                and warmup_started_at is not null and coalesce(wstate->>'plan_date','') <> $1""", today)
            fun = await pool.fetch(f"""select {LITE} from center_accounts where status='working' and farm_enabled
                and coalesce(wstate->>'fa_plan_date','') <> $1 and coalesce(wstate->>'fa_off','') <> 'true'""", today)
            if warm or fun:
                plan = await plan_cfg()
                for acc in warm:
                    try: await plan_day(acc, plan_for(acc, plan))
                    except Exception as e: logger.warning("plan_day %s: %r", acc["id"], e)
                for acc in fun:
                    try: await plan_funnel_day(acc, plan_for(acc, plan))
                    except Exception as e: logger.warning("plan_funnel_day %s: %r", acc["id"], e)
            await pool.execute("update center_tasks set status='missed', result='пропущено: время вышло (сервер спал?)' where status='pending' and run_at < now()-interval '45 minutes'")
            await pool.execute("update center_tasks set status='failed', result='завис' where status='running' and run_at < now()-interval '30 minutes'")
            t = await pool.fetchrow("""select t.* from center_tasks t join center_accounts a on a.id=t.account_id
                where t.status='pending' and t.run_at<=now() and ((a.status='warming' and a.warmup_enabled) or (a.status='working' and a.farm_enabled and (t.payload->>'funnel')='true')) order by t.run_at limit 1""")
            if t:
                plan = await plan_cfg()
                await run_task(t, plan); await asyncio.sleep(random.uniform(20, 90)); continue   # аккаунты строго по очереди
            if time.time() - last_clean > 120:
                last_clean = time.time()
                for k in [k for k, v in pending.items() if time.time() - v["t"] > 600]:
                    try: await pending.pop(k)["c"].disconnect()
                    except Exception: pass
                await pool.execute("delete from center_logs where ts < now() - interval '30 days'")
                await pool.execute("delete from center_tasks where run_at < now() - interval '14 days'")
        except asyncio.CancelledError: raise
        except Exception as e:
            logger.error("runner_loop: %r", e)
        await asyncio.sleep(RUNNER_POLL_SEC)


# ───────────── снятие спамблока: мастер апелляции в @SpamBot ─────────────
# Принцип: бот ведёт переписку с @SpamBot шаг за шагом (кнопка «это ошибка» → текст жалобы), на проверке «я не робот»
# ОСТАНАВЛИВАЕТСЯ и отдаёт ссылку/сообщение человеку. Проверку не обходит. Любое неизвестное состояние — стоп с показом
# сообщения и кнопок бота, дальше решает человек. Текст жалобы отправляется не чаще раза в 72 часа.
APPEAL_CASES = {
    "generic": "Общий случай (подходит чаще всего)",
    "new_account": "Новый аккаунт / номер из «строгого» региона (например +86)",
    "joined_channels": "Ограничение после вступления в каналы",
    "no_contacts": "Не могу писать тем, кого нет в контактах",
    "temporary": "Временное ограничение (указана дата окончания)",
    "short": "Короткий нейтральный",
    "followup": "Повторное обращение (через несколько дней)",
}
# Тексты намеренно утверждают только то, что обычно правда для прогреваемого аккаунта (нет рассылок),
# и не выдумывают подробностей. Проверьте, что они соответствуют реальности вашего аккаунта, и правьте в окне мастера.
APPEAL_TEXTS = {
    "generic": {
        "en": "Hello! My account has been limited by the anti-spam system, and I believe this is a mistake. I have not sent bulk, repeated or unsolicited messages. Please review the restriction and lift it. Thank you for your time!",
        "ru": "Здравствуйте! Мой аккаунт ограничен антиспам-системой, но я считаю, что это ошибка. Я не отправлял(а) массовых, повторяющихся или нежелательных сообщений. Пожалуйста, проверьте ограничение и снимите его. Спасибо за внимание!",
        "uk": "Вітаю! Мій акаунт обмежено антиспам-системою, але я вважаю, що це помилка. Я не надсилав(ла) масових, повторюваних чи небажаних повідомлень. Будь ласка, перевірте обмеження та зніміть його. Дякую за увагу!"},
    "new_account": {
        "en": "Hello! I started using this account only recently, and the restriction appeared almost immediately, before I had written to any people I do not know. I believe my phone number or the new login was flagged automatically by mistake. I have not sent bulk or unsolicited messages. I would be grateful if you could review the account and remove the limit. Thank you!",
        "ru": "Здравствуйте! Я начал(а) пользоваться этим аккаунтом совсем недавно, и ограничение появилось почти сразу, ещё до того, как я писал(а) незнакомым людям. Думаю, мой номер телефона или новый вход были отмечены автоматически по ошибке. Я не отправлял(а) массовых или нежелательных сообщений. Буду благодарен(на), если вы проверите аккаунт и снимете ограничение. Спасибо!",
        "uk": "Вітаю! Я почав(ла) користуватися цим акаунтом зовсім нещодавно, і обмеження з'явилося майже одразу, ще до того, як я писав(ла) незнайомим людям. Вважаю, що мій номер телефону або новий вхід було позначено автоматично помилково. Я не надсилав(ла) масових чи небажаних повідомлень. Буду вдячний(на), якщо ви перевірите акаунт і зніміть обмеження. Дякую!"},
    "joined_channels": {
        "en": "Hello! Shortly after I joined several public channels to follow topics I am interested in, my account was limited. I believe joining channels triggered the anti-spam filter automatically. I have not sent bulk or unsolicited messages. Please review the restriction and remove it. Thank you!",
        "ru": "Здравствуйте! Вскоре после того, как я подписался(лась) на несколько публичных каналов по интересующим меня темам, мой аккаунт был ограничен. Думаю, фильтр сработал автоматически из-за вступлений в каналы. Я не отправлял(а) массовых или нежелательных сообщений. Пожалуйста, проверьте ограничение и снимите его. Спасибо!",
        "uk": "Вітаю! Невдовзі після того, як я підписався(лась) на кілька публічних каналів за цікавими мені темами, мій акаунт було обмежено. Вважаю, що фільтр спрацював автоматично через вступ до каналів. Я не надсилав(ла) масових чи небажаних повідомлень. Будь ласка, перевірте обмеження та зніміть його. Дякую!"},
    "no_contacts": {
        "en": "Hello! My account cannot write to people who are not in my contacts. I have not sent bulk, repeated or unsolicited messages to strangers, so I believe the limit was applied by mistake. Please review it and lift the restriction. Thank you!",
        "ru": "Здравствуйте! Мой аккаунт не может писать людям, которых нет в моих контактах. Я не отправлял(а) незнакомым людям массовых, повторяющихся или нежелательных сообщений, поэтому считаю, что ограничение выдано по ошибке. Пожалуйста, проверьте его и снимите. Спасибо!",
        "uk": "Вітаю! Мій акаунт не може писати людям, яких немає в моїх контактах. Я не надсилав(ла) незнайомим людям масових, повторюваних чи небажаних повідомлень, тому вважаю, що обмеження видано помилково. Будь ласка, перевірте його та зніміть. Дякую!"},
    "temporary": {
        "en": "Hello! My account shows a temporary limit. I understand the anti-spam rules and have not sent bulk or unsolicited messages. I would appreciate it if you could review my case and, if possible, lift the limit earlier. Thank you for your help!",
        "ru": "Здравствуйте! На моём аккаунте указано временное ограничение. Я знаю правила антиспама и не отправлял(а) массовых или нежелательных сообщений. Буду признателен(на), если вы рассмотрите мой случай и, по возможности, снимете ограничение раньше срока. Спасибо за помощь!",
        "uk": "Вітаю! На моєму акаунті вказано тимчасове обмеження. Я знаю правила антиспаму і не надсилав(ла) масових чи небажаних повідомлень. Буду вдячний(на), якщо ви розглянете мій випадок і, за можливості, знімете обмеження раніше строку. Дякую за допомогу!"},
    "short": {
        "en": "Hello! I believe the limit on my account was applied by mistake: I have not sent spam or bulk/unsolicited messages. Please review it. Thank you!",
        "ru": "Здравствуйте! Считаю, что ограничение на моём аккаунте выдано по ошибке: я не отправлял(а) спам и массовые/нежелательные сообщения. Пожалуйста, проверьте. Спасибо!",
        "uk": "Вітаю! Вважаю, що обмеження на моєму акаунті видано помилково: я не надсилав(ла) спам і масові/небажані повідомлення. Будь ласка, перевірте. Дякую!"},
    "followup": {
        "en": "Hello! I am following up on my earlier request about the restriction on my account. Since then I have not sent bulk or unsolicited messages and have kept to the rules. I would be grateful for a review. Thank you!",
        "ru": "Здравствуйте! Возвращаюсь к своему обращению об ограничении аккаунта. С тех пор я не отправлял(а) массовых или нежелательных сообщений и соблюдал(а) правила. Буду благодарен(на) за проверку. Спасибо!",
        "uk": "Вітаю! Повертаюся до свого звернення щодо обмеження акаунта. Відтоді я не надсилав(ла) масових чи небажаних повідомлень і дотримувався(лась) правил. Буду вдячний(на) за перевірку. Дякую!"},
}
K_PREMIUM = ("premium", "премиум", "преміум")
K_MISTAKE = ("ошибк", "mistake", "помилк", "release me", "освобод", "звільн", "complaint", "жалоб", "скарг", "appeal", "апел")
K_CAPTCHA = ("робот", "robot", "captcha", "капч", "not a bot", "я не бот", "я не бот", "are you human", "вы человек", "ти людина")
K_DONE = ("has been submitted", "was submitted", "has been sent", "жалоба отправлена", "жалоба передана", "передана модератор", "отправлена на рассмотрение",
          "надіслан", "передано модератор", "will review", "рассмотрят", "розглянуть", "thank you for", "спасибо за", "дякуємо")
K_ASK = ("describe", "опишите", "опиши", "опишіть", "explain", "tell us", "расскажите", "розкажіть", "write ", "напишите", "напишіть",
         "free form", "свободной форме", "вільній формі", "one message", "одним сообщением", "в одном сообщении")
AP_RU = {"free": "спамблок снят", "captcha": "нужна проверка на робота", "mistake": "найдена кнопка «это ошибка»", "ask_text": "бот просит текст жалобы",
         "submitted": "жалоба отправлена, ждём решения", "unknown": "нужно ваше решение", "limited": "спамблок активен"}

def _btn_kind(b):
    n = type(b.button).__name__
    if n in ("KeyboardButtonCallback", "KeyboardButton"): return "click"
    if "WebView" in n: return "webview"
    if "Url" in n: return "url"
    return n

def _snap(m):
    btns, links = [], []
    flat = [b for row in (m.buttons or []) for b in row]
    for i, b in enumerate(flat):
        url = getattr(b.button, "url", None)
        btns.append({"i": i, "text": b.text, "kind": _btn_kind(b), "url": url})
        if url: links.append(url)
    txt = m.raw_text or ""
    links += [u for u in re.findall(r"https?://[^\s)>\]]+", txt) if u not in links]
    return {"id": m.id, "text": txt, "buttons": btns, "links": links, "_flat": flat}

def _pub_snap(sn): return {k: v for k, v in sn.items() if k != "_flat"}

def _mistake_idx(sn):
    for b in sn["buttons"]:
        t = (b["text"] or "").lower()
        if b["kind"] == "click" and any(k in t for k in K_MISTAKE) and not any(k in t for k in K_PREMIUM): return b["i"]
    return None

def _classify(sn):
    t = sn["text"].lower()
    if any(k in t for k in FLOOD_WORDS): return "free"
    if any(k in t for k in K_CAPTCHA) or any(b["kind"] == "webview" for b in sn["buttons"]): return "captcha"
    if _mistake_idx(sn) is not None: return "mistake"
    if any(k in t for k in K_DONE): return "submitted"
    if any(k in t for k in K_ASK) or (t.rstrip().endswith("?") and not sn["buttons"]): return "ask_text"
    return "unknown"

async def _latest_bot(c, ent, min_id=0):
    for x in await c.get_messages(ent, limit=6):
        if not x.out and x.id > min_id: return x
    return None

def _sig(m): return (m.id, m.raw_text or "", tuple(b.text for row in (m.buttons or []) for b in row))

async def _wait_change(c, ent, prev_sig, timeout=25):
    """Ждёт новое или отредактированное сообщение бота (инлайн-кнопки обычно правят то же сообщение)."""
    end = time.time() + timeout
    while time.time() < end:
        await asyncio.sleep(2)
        m = await _latest_bot(c, ent)
        if m is not None and _sig(m) != prev_sig:
            await asyncio.sleep(2)
            return await _latest_bot(c, ent) or m
    return None

def _auto_case(acc, bot_text):
    t = (bot_text or "").lower()
    if re.search(r"until|temporar|временн|тимчасов|до \d{1,2}[./ ]", t): return "temporary"
    if "contact" in t or "контакт" in t: return "no_contacts"
    return "generic"          # «новый аккаунт» / «после вступления в каналы» автоматически не выбираем: это истории, которые могут не совпасть с реальностью

def _auto_lang(acc): return "en"        # модераторы читают английский надёжнее; в окне мастера язык можно сменить

async def _save_appeal(aid, **kw):
    kw["updated_at"] = time.time()
    await pool.execute("update center_accounts set appeal = coalesce(appeal,'{}'::jsonb) || $2::jsonb where id=$1", aid, kw)

async def spam_changed(acc, st, txt):
    """Итог проверки @SpamBot: статус изменился → лог, журнал активности, уведомление."""
    old, aid = acc["spam_status"], acc["id"]
    if st == "unknown" or old == st: return
    await log(aid, "info", f"спамблок {old} → {st}")
    await activity.rec(pool, aid, "spam", text="Проверка @SpamBot: " + ("СПАМБЛОК есть" if st == "limited" else "спамблока нет"), ok=(st == "free"), meta={"bot": (txt or "")[:300]})
    if st == "limited":
        await event(aid, f"<b>Получен СПАМБЛОК</b>\n{esc((txt or '')[:300])}\nКомментарии для аккаунта отключены; ИИ-автопилот попробует снять его сам.", "warn")
    elif old == "limited":
        await event(aid, "<b>Спамблок снят</b> — аккаунт снова чист.", "done"); await _save_appeal(aid, state="free")

async def spamfix_auto(c, aid):
    try: await spamfix.maybe_auto(c, await get_acc(aid))
    except asyncio.CancelledError: raise
    except Exception as e:
        logger.warning("[spamfix] #%s: %r", aid, e); await log(aid, "error", f"ИИ-автопилот: {e!r}")

async def funnel_spam_check(acc, c):
    """Аккаунты в боте тоже проверяем на спамблок (раньше монитор их пропускал) — через уже открытую сессию бота."""
    aid = acc["id"]
    if (acc["wstate"] or {}).get("wait_until", 0) > time.time(): return          # FloodWait — не трогаем
    ap = acc["appeal"] or {}
    waiting = bool(ap.get("submitted_at")) and time.time() - ap["submitted_at"] < 5 * 86400 and acc["spam_status"] == "limited"
    every = timedelta(hours=12) if waiting else timedelta(days=(await notify_cfg())["spam_check_days"])
    last = acc["spam_checked_at"]
    try:
        if not last or datetime.now(timezone.utc) - last > every:
            st, txt = await asyncio.wait_for(check_spam(c), 60)
            await store_spam(aid, st, txt); await spam_changed(acc, st, txt)
            logger.info("[monitor] #%s (воронка) спамблок: %s", aid, st)
        if (await pool.fetchval("select spam_status from center_accounts where id=$1", aid)) == "limited":
            await spamfix_auto(c, aid)
    except asyncio.CancelledError: raise
    except errors.FloodWaitError as e: logger.warning("[monitor] #%s FloodWait %ss при проверке спамблока", aid, e.seconds)
    except Exception as e: logger.warning("[monitor] #%s (воронка) проверка спамблока: %r", aid, e)

async def appeal_run(c, acc, body):
    aid, cmd, actions = acc["id"], (body.get("cmd") or "auto"), []
    ent = await c.get_entity("SpamBot")
    cur = await _latest_bot(c, ent)
    ap = acc["appeal"] or {}
    if cmd == "start" or cur is None:
        prev = _sig(cur) if cur else (0, "", ())
        await c.send_message(ent, "/start"); actions.append("отправлено /start")
        cur = await _wait_change(c, ent, prev) or cur
        if cur is None: raise RuntimeError("@SpamBot не ответил, попробуйте позже")
    sent_text = None; clicked = set()

    async def do_click(sn, i):
        b = sn["_flat"][i]
        if sn["buttons"][i]["kind"] != "click": raise HTTPException(400, "эта кнопка — ссылка или веб-форма: откройте её вручную по ссылке из окна")
        prev = _sig(cur_msg[0]); await b.click(); actions.append(f"нажата кнопка «{sn['buttons'][i]['text']}»")
        cur_msg[0] = await _wait_change(c, ent, prev) or cur_msg[0]

    async def do_text(text, case, lang):
        nonlocal sent_text
        if ap.get("text_sent_at") and time.time() - ap["text_sent_at"] < 72 * 3600 and not body.get("force"):
            raise HTTPException(400, f"жалоба уже отправлялась {int((time.time() - ap['text_sent_at']) // 3600)} ч назад. Повтор раньше 72 ч может продлить ограничение; если уверены — отправьте с галочкой «всё равно»")
        prev = _sig(cur_msg[0]); await c.send_message(ent, text); sent_text = text
        actions.append(f"отправлен текст жалобы ({case}/{lang}, {len(text)} симв.)")
        await _save_appeal(aid, text_sent_at=time.time(), case=case)
        cur_msg[0] = await _wait_change(c, ent, prev) or cur_msg[0]

    cur_msg = [cur]
    if cmd.startswith("click:"):
        await do_click(_snap(cur_msg[0]), int(cmd.split(":")[1]))
    elif cmd == "text":
        t = (body.get("text") or "").strip()
        if len(t) < 20: raise HTTPException(400, "текст жалобы слишком короткий")
        await do_text(t, body.get("case") or "custom", body.get("lang") or "-")
    elif cmd in ("start", "auto"):
        for _ in range(6):                                   # не больше 6 действий за запуск
            sn = _snap(cur_msg[0]); st = _classify(sn)
            if st == "mistake":
                i = _mistake_idx(sn)
                if sn["buttons"][i]["text"] in clicked: break
                clicked.add(sn["buttons"][i]["text"]); await do_click(sn, i); continue
            if st == "ask_text" and sent_text is None:
                case = body.get("case") or _auto_case(acc, sn["text"]); lang = body.get("lang") or _auto_lang(acc)
                await do_text((body.get("text") or "").strip() or APPEAL_TEXTS[case][lang], case, lang); continue
            break
    sn = _snap(cur_msg[0]); st = _classify(sn)
    spam = acc["spam_status"]
    if st == "free" and spam != "free":
        await pool.execute("update center_accounts set spam_status='free', spam_text=$2, spam_checked_at=now() where id=$1", aid, sn["text"][:400]); spam = "free"
        await log(aid, "info", "спамблок снят (ответ @SpamBot)"); await event(aid, "<b>Спамблок снят</b> — @SpamBot подтвердил, что ограничений нет.", "done")
    await _save_appeal(aid, state=st, bot_text=sn["text"][:500], **({"submitted_at": time.time()} if st == "submitted" else {}))
    if actions: await log(aid, "info", "апелляция: " + "; ".join(actions) + f" → {AP_RU.get(st, st)}")
    if cmd != "status":
        links = "\n".join(esc(u) for u in sn["links"][:3])
        if st == "captcha": await event(aid, "<b>Нужна проверка на робота</b> в @SpamBot — пройдите её сами" + (f":\n{links}" if links else " (откройте этот аккаунт в Telegram → @SpamBot).") + "\nПотом в центре нажмите «Я прошёл проверку — продолжить».", "crit", key="appeal-captcha", ttl=900)
        elif st == "submitted": await event(aid, "Жалоба на спамблок <b>отправлена</b>. Результат придёт после перепроверки (монитор проверит через 12 ч).", "ok")
        elif st == "unknown": await event(aid, f"Мастер остановился: нужно ваше решение.\n«{esc(sn['text'][:300])}»", "warn", key="appeal-unknown", ttl=900)
    return {"state": st, "state_ru": AP_RU.get(st, st), "bot": _pub_snap(sn), "actions": actions, "spam_status": spam, "sent_text": sent_text}

async def h_appeal(aid: int, req: Request):
    try: body = await req.json()
    except Exception: body = {}
    acc = await get_acc(aid)
    if acc["status"] in ("dead", "banned"): raise HTTPException(400, "аккаунт мёртв — снимать спамблок бессмысленно")
    async with session_of(acc) as c:
        if (body.get("cmd") or "") in ("ai", "ai_resume"):
            return J(await spamfix.run(c, acc, body, trigger="manual"))       # ИИ сам выбирает кнопки и пишет текст
        return J(await appeal_run(c, acc, body))

async def h_appeal_texts():
    return J({"cases": APPEAL_CASES, "texts": APPEAL_TEXTS})


# ───────────── монитор: проверка живости каждые N минут ─────────────
def mon_state(aid):
    return MON.setdefault(aid, {"fails": 0, "dead_n": 0, "miss": 0, "bot_dead": False, "flood_alert": 0.0})

async def mark_dead(acc, why):
    await pool.execute("update center_accounts set status='dead', warmup_enabled=false, last_error=$2 where id=$1", acc["id"], why[:300])
    await pool.execute("delete from center_tasks where account_id=$1 and status='pending'", acc["id"])
    await log(acc["id"], "error", f"монитор: сессия мертва — {why}")
    await event(acc["id"], f"<b>СЕССИЯ МЕРТВА</b>\n{esc(why)}\nАккаунт помечен «сессия мертва», прогрев остановлен.", "crit", key="dead", ttl=3600)

async def _recovered(acc, m, what):
    if m["fails"] >= 2:
        await log(acc["id"], "info", f"монитор: {what} снова работает")
        await event(acc["id"], f"{what} <b>снова работает</b>.", "ok", key="recovered", ttl=300)
    m["fails"] = 0

async def monitor_funnel(acc, m):
    """Аккаунт уже в боте: берём клиента бота, свой вход не делаем. Лишь один лёгкий запрос."""
    aid = acc["id"]
    fs = (FUNNEL_STATUS() or {}).get(aid) if FUNNEL_STATUS else None
    c = CLIENT_PROVIDER(acc) if CLIENT_PROVIDER else None
    if fs is None:
        m["miss"] += 1
        logger.info("[monitor] #%s в воронке, но в боте не запущен (проверка %d)", aid, m["miss"])
        if m["miss"] == 3:
            await event(acc["id"], "В воронке, но <b>не запущен в боте</b> уже ~30 минут. Проверь логи сервера (лимит FUNNEL_MAX_ACCOUNTS, ошибка сессии, прокси).", "warn", key="notstarted", ttl=3600)
        return
    m["miss"] = 0
    if fs.get("dead"):
        if not m["bot_dead"]:
            m["bot_dead"] = True
            await pool.execute("update center_accounts set last_error=$2 where id=$1", aid, f"бот: {fs['dead']}"[:300])
            await log(aid, "error", f"монитор: бот пометил аккаунт мёртвым — {fs['dead']}")
            await event(aid, f"<b>Бот остановил аккаунт</b>: {esc(fs['dead'])}", "crit", key="botdead", ttl=3600)
        return
    m["bot_dead"] = False
    if c is None or not c.is_connected():
        m["fails"] += 1
        logger.warning("[monitor] #%s клиент бота не подключён (%d)", aid, m["fails"])
        if m["fails"] == 2: await event(aid, "Клиент аккаунта в боте <b>потерял соединение</b> (2 проверки подряд).", "warn", key="botconn", ttl=1800)
        return
    try:
        t0 = time.time()
        await asyncio.wait_for(c(functions.users.GetUsersRequest(id=[types.InputUserSelf()])), 25)
        ms = int((time.time() - t0) * 1000)
        await pool.execute("update center_accounts set last_seen_ok=now(), proxy_ms=$2, last_error=null where id=$1", aid, ms)
        logger.info("[monitor] #%s (воронка) жив, %d мс", aid, ms)
        await _recovered(acc, m, "Соединение аккаунта в боте")
        await funnel_spam_check(acc, c)
    except asyncio.CancelledError: raise
    except DEAD_ERRORS as e:
        await log(aid, "error", f"монитор (воронка): {e!r}")
        await event(aid, f"<b>СЕССИЯ МЕРТВА в боте</b>\n{esc(repr(e)[:200])}", "crit", key="dead", ttl=3600)
    except Exception as e:
        m["fails"] += 1
        logger.warning("[monitor] #%s (воронка) ошибка %r (%d)", aid, e, m["fails"])
        if m["fails"] == 2: await event(aid, f"Аккаунт в боте не отвечает:\n{esc(repr(e)[:200])}", "warn", key="botconn", ttl=1800)

async def monitor_one(acc):
    aid = acc["id"]; m = mon_state(aid)
    ws = acc["wstate"] or {}
    w = ws.get("wait_until") or 0
    if w - time.time() > 3600 and time.time() - m["flood_alert"] > 6 * 3600:
        m["flood_alert"] = time.time()
        await event(aid, f"<b>FloodWait ещё ~{int((w - time.time()) // 60)} мин</b> — аккаунт ограничен Telegram, задачи пропускаются.", "warn")
    if acc["status"] == "working": return await monitor_funnel(acc, m)
    lock = alock(aid)
    if lock.locked():
        logger.info("[monitor] #%s занят (задача/ручное действие), пропуск", aid); return
    async with lock:
        c = client_of(acc, dec(acc)); t0 = time.time()
        try:
            await asyncio.wait_for(c.connect(), 40)
            if not await asyncio.wait_for(c.is_user_authorized(), 25):
                m["dead_n"] += 1
                logger.warning("[monitor] #%s не авторизован (%d)", aid, m["dead_n"])
                if m["dead_n"] >= 2: await mark_dead(acc, "сессия не авторизована: отозвана, аккаунт удалён или заблокирован")
                return
            m["dead_n"] = 0; ms = int((time.time() - t0) * 1000)
            px = "ok" if (acc["proxy_on"] and acc["proxy"]) else "off"
            await pool.execute("update center_accounts set last_seen_ok=now(), proxy_ms=$2, proxy_status=$3 where id=$1", aid, ms, px)
            logger.info("[monitor] #%s жив, %d мс, прокси %s", aid, ms, px)
            await _recovered(acc, m, "Подключение (прокси)" if acc["proxy_on"] else "Подключение")
            last = acc["spam_checked_at"]
            ap = (acc["appeal"] if "appeal" in acc.keys() else None) or {}
            waiting = bool(ap.get("submitted_at")) and time.time() - ap["submitted_at"] < 5 * 86400 and acc["spam_status"] == "limited"
            every = timedelta(hours=12) if waiting else timedelta(days=(await notify_cfg())["spam_check_days"])   # раз в 3 дня; после жалобы — каждые 12 ч
            if not last or datetime.now(timezone.utc) - last > every:                         # «не проверяли» = при старте / после запуска прогрева
                st, txt = await asyncio.wait_for(check_spam(c), 60)
                await store_spam(aid, st, txt)
                logger.info("[monitor] #%s спамблок: %s", aid, st)
                await spam_changed(acc, st, txt)
            if (await pool.fetchval("select spam_status from center_accounts where id=$1", aid)) == "limited":
                await spamfix_auto(c, aid)
        except asyncio.CancelledError: raise
        except DEAD_ERRORS as e: await mark_dead(acc, repr(e))
        except errors.FloodWaitError as e:
            logger.warning("[monitor] #%s FloodWait %ss", aid, e.seconds)
        except Exception as e:
            m["fails"] += 1
            where = "прокси" if acc["proxy_on"] else "сеть/IP сервера"
            logger.warning("[monitor] #%s не подключился (%s): %r (%d)", aid, where, e, m["fails"])
            if m["fails"] == 2:           # одна неудача — возможный сбой сети, две подряд — тревога
                await pool.execute("update center_accounts set last_error=$2, proxy_status=case when proxy_on then 'dead' else proxy_status end where id=$1", aid, f"монитор: {e!r}"[:300])
                await log(aid, "error", f"монитор: нет подключения ({where}): {e!r}")
                await event(aid, f"<b>Нет подключения</b> ({where}) — 2 проверки подряд:\n{esc(repr(e)[:200])}", "crit", key="conn", ttl=1800)
        finally:
            try: await c.disconnect()
            except Exception: pass

async def monitor_cycle(force=False):
    cfg = await notify_cfg()
    if not cfg["monitor"] and not force: return 0
    rows = await pool.fetch(f"select {LITE} from center_accounts where status in ('new','warming','ready','working') order by id")
    for acc in rows:
        try: await monitor_one(acc)
        except asyncio.CancelledError: raise
        except Exception as e: logger.warning("[monitor] #%s: %r", acc["id"], e)
        await asyncio.sleep(1 if force else random.uniform(2, 6))
    _last["cycle"] = time.time(); _last["cycle_info"] = f"{len(rows)} акк."
    logger.info("[monitor] цикл завершён: проверено %d", len(rows))
    return len(rows)

async def summary_text(compact=False):
    rows = await pool.fetch(f"select {LITE} from center_accounts where status<>'banned' order by id")
    tasks = await pool.fetch("""select account_id, kind, status from center_tasks
        where (run_at at time zone 'Europe/Kyiv')::date=(now() at time zone 'Europe/Kyiv')::date""")
    com = {r["account_id"]: r["n"] for r in await pool.fetch("""select account_id, count(*) n from center_logs where kind='comment'
        and (ts at time zone 'Europe/Kyiv')::date=(now() at time zone 'Europe/Kyiv')::date group by 1""")}
    by = {}
    for t in tasks: by.setdefault(t["account_id"], []).append(t)
    entries = []
    for a in rows:
        ts = by.get(a["id"], []); ses = [t for t in ts if t["kind"] == "session"]
        done = sum(1 for t in ses if t["status"] == "done"); fail = sum(1 for t in ts if t["status"] == "failed")
        issues = []
        if a["status"] == "dead": issues.append("сессия недействительна")
        if a["proxy_on"] and a["proxy_status"] == "dead": issues.append("прокси не работает")
        if a["spam_status"] == "limited": issues.append("спамблок")
        if (a["wstate"] or {}).get("wait_until", 0) > time.time(): issues.append("ожидание FloodWait")
        name = a["label"] or a["first_name"] or f"#{a['id']}"
        state = STATUS_RU.get(a['status'], a['status'])
        if a['status'] == 'warming': state += f" · день {day_index(a)}"
        entries.append(dict(name=name, state=state, issues=issues, done=done, total=len(ses),
                            comments=com.get(a['id'], 0), failed=fail))
    return log_layout.digest(entries, compact=compact)

async def periodic_reports(cfg):
    now = kyiv_now()
    if cfg["digest"] and now.hour == cfg["digest_hour"] and _last["digest"] != str(now.date()):
        _last["digest"] = str(now.date())
        notifier.send("📊 <b>Итоги дня</b>\n\n" + await summary_text(), key="digest", ttl=3600, silent=True)
    hb = cfg["heartbeat_min"]
    if hb and time.time() - _last["heartbeat"] > hb * 60:
        _last["heartbeat"] = time.time()
        notifier.send("🤖 <b>Центр работает</b>\n\n" + await summary_text(compact=True), silent=True)

async def monitor_loop():
    await asyncio.sleep(45)
    while True:
        t0 = time.time(); cfg = await notify_cfg()
        try:
            await monitor_cycle()
            await periodic_reports(cfg)
        except asyncio.CancelledError: raise
        except Exception as e: logger.error("monitor_loop: %r", e)
        await asyncio.sleep(max(30, max(5, cfg["monitor_interval_min"]) * 60 - (time.time() - t0)))


# ───────────── жизненный цикл ─────────────
def ready() -> bool: return pool is not None and fernet is not None

async def start():
    global pool, _runner, _monitor
    if not DSN: logger.warning("Центр аккаунтов отключён: нет DATABASE_URL"); return False
    if fernet is None: logger.warning("Центр аккаунтов отключён: нет FERNET_KEY (или не установлен cryptography)"); return False
    spamfix.bind(sys.modules[__name__])
    async def init(conn): await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3, statement_cache_size=0, init=init, command_timeout=60)
    async with pool.acquire() as conn:
        for stmt in [s.strip() for s in (DDL + activity.DDL).split(";") if s.strip()]:
            try: await conn.execute(stmt)
            except Exception as e: logger.error("center DDL: %s | %s", str(e)[:150], " ".join(stmt.split())[:90])
    _runner = asyncio.create_task(runner_loop())
    notifier.start(); _monitor = asyncio.create_task(monitor_loop())
    n = await pool.fetchval("select count(*) from center_accounts")
    if not notifier.configured(): logger.warning("Уведомления в Telegram выключены: нет CENTER_NOTIFY_BOT_TOKEN (события только в логах)")
    say(f"<b>Запущен</b>\nАккаунтов: {n}\nПроверка состояния: каждые {(await notify_cfg())['monitor_interval_min']} мин.", "ok", key="start", ttl=120)
    logger.info("Центр аккаунтов запущен")
    return True

async def stop():
    global pool, _runner, _monitor
    say("<b>Остановлен</b>\nПерезапуск или обновление сервиса.", "stop")
    if _runner: _runner.cancel()
    if _monitor: _monitor.cancel()
    try: await notifier.stop()
    except Exception: pass
    for v in list(pending.values()):
        try: await v["c"].disconnect()
        except Exception: pass
    pending.clear()
    try: await gemini_router.router.aclose()
    except Exception: pass
    if pool: await pool.close(); pool = None


# ───────────── HTTP ─────────────
async def _auth(authorization: str | None = Header(default=None)):
    if _check_auth: _check_auth(authorization)
    if not ready():
        raise HTTPException(status_code=503, detail="Центр аккаунтов выключен: задай FERNET_KEY и DATABASE_URL в Render и перезапусти сервис")

router = APIRouter(prefix="/api/accounts", dependencies=[Depends(_auth)])

def J(o, status=200):
    return Response(json.dumps(o, default=str, ensure_ascii=False), status_code=status, media_type="application/json")

def bad(e, status=400):
    msg = e.detail if isinstance(e, HTTPException) else (str(e) or repr(e))
    return J({"error": msg}, status)

def handler(fn):
    import functools
    @functools.wraps(fn)
    async def w(*a, **kw):
        try: return await fn(*a, **kw)
        except HTTPException as e: return bad(e, e.status_code)
        except errors.PhoneCodeInvalidError: return bad("неверный код")
        except errors.PhoneCodeExpiredError: return bad("код устарел — запроси новый")
        except errors.PasswordHashInvalidError: return bad("неверный пароль 2FA")
        except errors.FloodWaitError as e: return bad(f"Telegram просит подождать {e.seconds} с")
        except Exception as e: logger.warning("%s: %r", fn.__name__, e); return bad(e)
    return w

async def h_list():
    rows = await pool.fetch("""select a.*,
        (select min(run_at) from center_tasks t where t.account_id=a.id and t.status='pending' and t.run_at>now()) as next_at,
        (select count(*) from center_tasks t where t.account_id=a.id and t.kind='session' and t.status='done'
            and (t.run_at at time zone 'Europe/Kyiv')::date=(now() at time zone 'Europe/Kyiv')::date) as today_done,
        (select count(*) from center_tasks t where t.account_id=a.id and t.kind='session'
            and (t.run_at at time zone 'Europe/Kyiv')::date=(now() at time zone 'Europe/Kyiv')::date) as today_total,
        (select count(*) from center_logs l where l.account_id=a.id and l.kind='comment') as comments_total,
        (select count(*) from center_activity x where x.account_id=a.id and x.kind='read' and x.ts >= date_trunc('day', now() at time zone 'Europe/Kyiv') at time zone 'Europe/Kyiv') as reads_today,
        (select count(*) from center_activity x where x.account_id=a.id and x.kind='react' and x.ts >= date_trunc('day', now() at time zone 'Europe/Kyiv') at time zone 'Europe/Kyiv') as reacts_today,
        (select count(*) from center_activity x where x.account_id=a.id and x.kind='comment' and x.ts >= date_trunc('day', now() at time zone 'Europe/Kyiv') at time zone 'Europe/Kyiv') as comments_today
        from center_accounts a order by a.id""")
    farm = {}
    try: farm = FUNNEL_STATUS() if FUNNEL_STATUS else {}
    except Exception: pass
    return J([{**pub(r), "farm": farm.get(r["id"])} for r in rows])

async def activity_for(aid, kind="all", limit=100, days=14, before=0):
    acc = await get_acc(aid)
    items = [] if kind == "none" else await activity.feed(pool, aid, limit=limit, kind=kind, days=days, before_id=before or None)
    nxt = await pool.fetchval("select min(run_at) from center_tasks where account_id=$1 and kind='session' and status='pending' and run_at>now()", aid)
    ap = acc["appeal"] or {}
    return {"account": {"id": aid, "number": bot_no(acc), "label": acc["label"], "source": acc["source"] or "center", "status": acc["status"]},
            "summary": await activity.summary(pool, aid), "items": items, "next_session": nxt, "next_before": items[-1]["id"] if len(items) >= limit else None,
            "spam": {"status": acc["spam_status"], "checked_at": acc["spam_checked_at"], "text": acc["spam_text"], "appeal": {k: ap.get(k) for k in ("state", "state_ru", "updated_at", "text_sent_at", "submitted_at", "ai_steps", "ai_model", "bot_text", "last_text", "texts_sent")}},
            "flood_until": (acc["wstate"] or {}).get("wait_until")}

async def center_id_by_number(number):
    """Номер аккаунта в боте → id в центре (None, если не подключён)."""
    if not ready(): return None
    return await pool.fetchval("select id from center_accounts where bot_number=$1 or (bot_number is null and $1=$2+id) order by (bot_number is not null) desc limit 1", int(number), FUNNEL_BASE)

async def h_activity(aid: int, kind: str = "all", limit: int = 100, days: int = 14, before: int = 0):
    return J(await activity_for(aid, kind, limit, days, before))

async def h_activity_all(limit: int = 80, kind: str = "all", days: int = 7):
    kinds = [k for k in (kind or "").split(",") if k in activity.KINDS_RU] if kind and kind != "all" else None
    args = [datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 60))), max(1, min(limit, 300))]
    cond = "x.ts >= $1" + (" and x.kind = any($3)" if kinds else "")
    if kinds: args.append(kinds)
    rows = await pool.fetch(f"""select x.id,x.ts,x.kind,x.channel,x.post_id,x.post_url,x.post_text,x.emoji,x.text,x.ok,a.id as account_id,a.label,a.username
        from center_activity x join center_accounts a on a.id=x.account_id where {cond} order by x.id desc limit $2""", *args)
    out = []
    for r in rows:
        d = dict(r); d["title"] = activity.describe(d); d["kind_ru"] = activity.KINDS_RU.get(d["kind"], d["kind"]); out.append(d)
    return J({"items": out})

async def h_logs(aid: int):
    return J([dict(r) for r in await pool.fetch("select ts,kind,text from center_logs where account_id=$1 order by ts desc limit 150", aid)])

async def h_tasks(aid: int):
    return J([dict(r) for r in await pool.fetch("""select id,kind,run_at,status,result,payload from center_tasks
        where account_id=$1 and run_at > now() - interval '3 days' order by run_at desc limit 80""", aid)])

async def h_patch(aid: int, req: Request):
    d = await req.json(); acc = await get_acc(aid); q = {}
    for k in ("label", "notes"):
        if k in d: q[k] = (d[k] or "").strip() or None
    if "lang" in d: q["lang"] = d["lang"] if d["lang"] in ("ru", "uk", "en") else "ru"
    if "proxy_on" in d: q["proxy_on"] = bool(d["proxy_on"])
    if "status" in d and d["status"] in ("new", "warming", "ready", "working", "banned", "dead") and d["status"] != acc["status"]:
        if d["status"] == "working": raise HTTPException(400, "в воронку переносят кнопкой «В основную воронку»")
        if d["status"] == "warming": raise HTTPException(400, "прогрев запускается кнопкой «Запустить» во вкладке «Прогрев»")
        q["status"] = d["status"]
        if acc["status"] == "working": q["farm_enabled"] = False         # вывод из воронки: бот остановит аккаунт в течение минуты
        q["warmup_enabled"] = False
    if "country" in d: q["country"] = (d["country"] or "").strip().upper()[:12] or None
    if "proxy" in d: q["proxy"] = norm_proxy(d["proxy"])
    if "registered_at" in d: q["registered_at"] = parse_date(d["registered_at"])
    if "added_manual" in d: q["added_manual"] = parse_date(d["added_manual"])
    if "worked_days_before" in d: q["worked_days_before"] = _clamp(d["worked_days_before"], 0, 3650, 0)
    if "channels" in d: q["channels"] = norm_channels(d["channels"])
    if "profile_plan" in d:
        pp = d["profile_plan"]; pp["username"] = (pp.get("username") or "").lstrip("@").strip()
        if pp["username"] and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", pp["username"]): raise HTTPException(400, "юзернейм: 5–32 символа, латиница/цифры/_, начинается с буквы")
        pp["bio"] = (pp.get("bio") or "")[:70]
        q["profile_plan"] = pp
    if q:
        sets = ",".join(f"{k}=${i+2}" for i, k in enumerate(q))
        await pool.execute(f"update center_accounts set {sets} where id=$1", aid, *q.values())
    return J(pub(await get_acc(aid)))

async def h_refresh(aid: int, spam: int = 0):
    await refresh(aid, spam=bool(spam)); return J(pub(await get_acc(aid)))

async def h_check_username(aid: int, req: Request):
    acc = await get_acc(aid); name = (await req.json())["username"].lstrip("@")
    async with session_of(acc) as c:
        ok = await c(functions.account.CheckUsernameRequest(name))
    return J({"free": bool(ok)})

async def start_warm(aid):
    acc = await get_acc(aid)
    if acc["status"] in ("working", "dead", "banned"): raise HTTPException(400, f"нельзя запускать прогрев: статус «{acc['status']}»")
    if acc["status"] == "ready" and (day_index(acc) or 0) > plan_for(acc, await plan_cfg())["days"]:
        raise HTTPException(400, "прогрев уже завершён. Чтобы повторить с дня 1 — «С нуля»; чтобы работать дальше — «В воронку»")
    if not acc["channels"]: await auto_channels(aid, quiet=True)
    await pool.execute("""update center_accounts set status='warming', warmup_enabled=true,
        warmup_started_at=coalesce(warmup_started_at, now()),
        spam_checked_at=case when status='new' then null else spam_checked_at end where id=$1""", aid)

async def h_warm(aid: int, act: str):
    acc = await get_acc(aid)
    if act == "start":
        await start_warm(aid)
    elif act == "stop":
        await pool.execute("update center_accounts set warmup_enabled=false where id=$1", aid)
    elif act == "replan":
        await pool.execute("delete from center_tasks where account_id=$1 and status='pending'", aid)
        await pool.execute("update center_accounts set wstate = wstate - 'plan_date' where id=$1", aid)
    elif act == "reset":
        if acc["status"] == "working": raise HTTPException(400, "аккаунт уже в воронке")
        await pool.execute("delete from center_tasks where account_id=$1", aid)
        await pool.execute("""update center_accounts set warmup_started_at=now(), wstate='{}'::jsonb, status='warming',
            warmup_enabled=true where id=$1""", aid)
    elif act == "next":
        await pool.execute("""update center_tasks set run_at=now() where id=(select id from center_tasks
            where account_id=$1 and status='pending' order by run_at limit 1)""", aid)
    else: raise HTTPException(400, "неизвестное действие")
    await log(aid, "info", f"прогрев: {act}")
    if act in ("start", "stop", "reset"):
        await event(aid, {"start": "Прогрев <b>запущен</b>.", "stop": "Прогрев <b>на паузе</b>.", "reset": "Прогрев <b>начат заново</b> с дня 1."}[act], {"start": "start", "stop": "stop", "reset": "start"}[act])
    return J(pub(await get_acc(aid)))

async def h_bulk_start():
    ids = [r["id"] for r in await pool.fetch("select id from center_accounts where status='new' order by id")]
    n = 0
    for i in ids:
        try: await start_warm(i); await log(i, "info", "прогрев: start (массово)"); n += 1
        except Exception as e: logger.warning("bulk start %s: %r", i, e)
    return J({"started": n})

async def auto_channels(aid, quiet=False):
    poolc = norm_channels((await plan_cfg())["channel_pool"], 60)
    if len(poolc) < 5:
        if quiet: return
        raise HTTPException(400, "в общем пуле меньше 5 каналов (Настройки плана → пул каналов)")
    use = Counter()
    for r in await pool.fetch("select channels from center_accounts where id<>$1", aid):
        use.update(r["channels"] or [])
    pick = sorted(poolc, key=lambda x: (use[x], random.random()))[:5]       # реже всего занятые каналы — наборы не совпадают
    await pool.execute("update center_accounts set channels=$2 where id=$1", aid, pick)

async def h_channels_auto(aid: int):
    await auto_channels(aid); return J(pub(await get_acc(aid)))

async def h_channels_check(aid: int):
    acc = await get_acc(aid); res = []
    async with session_of(acc) as c:
        for ch in acc["channels"] or []:
            try:
                ent = await c.get_entity(ch)
                if not (isinstance(ent, types.Channel) and ent.broadcast):
                    res.append({"ch": ch, "ok": False, "err": "это не канал"}); continue
                full = await c(functions.channels.GetFullChannelRequest(ent))
                res.append({"ch": ch, "ok": True, "title": ent.title, "members": getattr(full.full_chat, "participants_count", None),
                            "comments": bool(getattr(full.full_chat, "linked_chat_id", None))})
            except errors.FloodWaitError: raise
            except Exception as e: res.append({"ch": ch, "ok": False, "err": type(e).__name__})
            await asyncio.sleep(random.uniform(1.5, 4))
    return J(res)

async def h_funnel(aid: int):
    acc = await get_acc(aid)
    if acc["status"] in ("dead", "banned"): raise HTTPException(400, "аккаунт мёртв — в воронку нельзя")
    if acc["status"] == "working": raise HTTPException(400, "аккаунт уже в воронке")
    if (acc["source"] or "center") == "env": raise HTTPException(400, "аккаунт запущен из переменной сессии — он уже работает в боте")
    days = plan_for(acc, await plan_cfg())["funnel_days"]
    await pool.execute("""update center_accounts set status='working', farm_enabled=true, warmup_enabled=false, moved_at=now(),
        funnel_warmup_until=now() + make_interval(days => $2) where id=$1""", aid, days)
    await pool.execute("delete from center_tasks where account_id=$1 and status='pending'", aid)
    _kick_funnel()
    await log(aid, "info", f"перенесён в основную воронку (в боте №{FUNNEL_BASE + aid}); обычный прогрев в воронке {days} дн.")
    await event(aid, f"Перенесён в <b>основную воронку</b>. В боте появится как «Аккаунт {FUNNEL_BASE + aid}» в течение минуты, обычный прогрев — {days} дн.", "done")
    return J(pub(await get_acc(aid)))

async def h_delete(aid: int):
    acc = await get_acc(aid)
    if (acc["source"] or "center") == "env": raise HTTPException(400, "аккаунт запущен из переменной TELEGRAM_SESSION_N — удалите переменную на Render, а не запись в центре (иначе при перезапуске он вернётся)")
    if acc["status"] == "working": raise HTTPException(400, "аккаунт работает в воронке — сначала смени статус (напр. «пауза») и подожди минуту")
    await pool.execute("delete from center_accounts where id=$1", aid); _kick_funnel(); return J({"ok": True})

async def h_settings_get():
    _ncache["v"] = None
    return J({"plan": await plan_cfg(), "gemini": await gem_cfg(), "gemini_key_set": bool(GEMINI_KEY), "funnel_base": FUNNEL_BASE, "ai": await spamfix.settings(),
              "notify": await notify_cfg(), "notify_status": {**notifier.status(), "last_cycle": _last["cycle"], "last_cycle_info": _last["cycle_info"]}})

async def h_settings_put(req: Request):
    d = await req.json()
    if "plan" in d: d["plan"] = sanitize_plan(deep(DEFAULT_PLAN, d["plan"]))
    if "gemini" in d:
        g = {**DEFAULT_GEMINI, **d["gemini"]}; g["temperature"] = _clamp(g.get("temperature"), 0.0, 2.0, 0.9)
        g["model"] = (g.get("model") or DEFAULT_GEMINI["model"]).strip(); d["gemini"] = g
    if "notify" in d:
        n = {**DEFAULT_NOTIFY, **d["notify"]}
        for k in ("enabled", "task_results", "plan", "comments", "monitor", "digest"): n[k] = bool(n.get(k))
        n["monitor_interval_min"] = _clamp(n.get("monitor_interval_min"), 5, 120, 10)
        n["heartbeat_min"] = _clamp(n.get("heartbeat_min"), 0, 1440, 0)
        n["digest_hour"] = _clamp(n.get("digest_hour"), 0, 23, 23)
        n["spam_check_days"] = _clamp(n.get("spam_check_days"), 1, 30, 3); d["notify"] = n
    if "ai" in d: d["ai"] = {k: bool((d["ai"] or {}).get(k, spamfix.DEFAULT_AI[k])) for k in spamfix.DEFAULT_AI}
    for k in ("plan", "gemini", "notify", "ai"):
        if k in d: await pool.execute("insert into center_settings(key,value) values($1,$2) on conflict(key) do update set value=excluded.value", k, d[k])
    return await h_settings_get()

async def h_notify_test():
    ok, err = await notifier.post("🔔 <b>Тест уведомлений</b>\nЕсли вы это читаете — доставка в Telegram работает.\n\n" + await summary_text(compact=True))
    if not ok: logger.warning("notify test: %s", err)
    return J({"ok": ok, "error": err, **notifier.status()})

async def h_monitor_run():
    if _last.get("running"): raise HTTPException(409, "проверка уже идёт")
    async def go():
        _last["running"] = True
        try: await monitor_cycle(force=True)
        finally: _last["running"] = False
    asyncio.create_task(go())
    return J({"started": True})

async def h_gem_test(req: Request):
    d = await req.json(); g = {**await gem_cfg(), **(d.get("gemini") or {})}
    return J({"text": await gemini_comment(d["text"], g)})

# — вход —
async def h_phone(req: Request):
    d = await req.json(); phone = re.sub(r"\D", "", d["phone"]); dm, sv, av = random.choice(DEVICES); d["proxy"] = norm_proxy(d.get("proxy"))
    c = make_client("", d.get("proxy"), d.get("lang"), device={"device_model": dm, "system_version": sv, "app_version": av})
    await c.connect(); sent = await c.send_code_request("+" + phone); tok = secrets.token_urlsafe(8)
    pending[tok] = dict(c=c, phone=phone, hash=sent.phone_code_hash, proxy=d.get("proxy"), lang=d.get("lang"), t=time.time(), extra=d)
    return J({"token": tok})

async def h_qr(req: Request):
    d = await req.json(); dm, sv, av = random.choice(DEVICES); d["proxy"] = norm_proxy(d.get("proxy"))
    c = make_client("", d.get("proxy"), d.get("lang"), device={"device_model": dm, "system_version": sv, "app_version": av})
    await c.connect(); qr = await c.qr_login(); tok = secrets.token_urlsafe(8)
    pending[tok] = dict(c=c, qr=qr, proxy=d.get("proxy"), lang=d.get("lang"), t=time.time(), extra=d)
    return J({"token": tok, "url": qr.url})

async def h_qr_poll(token: str):
    p = pending.get(token)
    if not p: raise HTTPException(404, "вход устарел — начни заново")
    qr = p["qr"]
    try: await asyncio.wait_for(qr.wait(), timeout=2)
    except asyncio.TimeoutError:
        try:
            if qr.expires < datetime.now(timezone.utc): await qr.recreate()
        except Exception: pass
        return J({"waiting": True, "url": qr.url})
    except errors.SessionPasswordNeededError: return J({"need_password": True})
    pending.pop(token); return J({"id": await save_new(p["c"], p["proxy"], p["lang"], p["extra"].get("label"), p["extra"])})

async def h_code(req: Request):
    d = await req.json(); p = pending.get(d.get("token"))
    if not p: raise HTTPException(404, "вход устарел — начни заново")
    c = p["c"]
    try:
        if d.get("code"): await c.sign_in(phone="+" + p["phone"], code=d["code"], phone_code_hash=p["hash"])
        else: await c.sign_in(password=d["password"])
    except errors.SessionPasswordNeededError:
        if not d.get("password"): return J({"need_password": True})
        await c.sign_in(password=d["password"])
    pending.pop(d["token"]); return J({"id": await save_new(c, p["proxy"], p["lang"], p["extra"].get("label"), p["extra"])})

async def _import(blob, fname, f):
    proxy, lang, tmp = norm_proxy(f.get("proxy")), f.get("lang") or "ru", tempfile.mkdtemp()
    aid_ = int(f["api_id"]) if str(f.get("api_id") or "").isdigit() else None
    ah_ = (f.get("api_hash") or "").strip() or None
    c = None
    try:
        if blob is None:
            if not (f.get("session") or "").strip(): raise RuntimeError("пустая строка сессии")
            c = make_client(f["session"].strip(), proxy, lang, aid_, ah_)
        elif fname.lower().endswith(".zip"):
            try:
                from opentele.td import TDesktop
                from opentele.api import UseCurrentSession
            except ImportError: raise RuntimeError("для tdata нужен пакет opentele (pip install opentele) — либо импортируй .session / строку")
            with zipfile.ZipFile(io.BytesIO(blob)) as z: z.extractall(tmp)
            td = next((p.parent for p in Path(tmp).rglob("key_data*")), None) or next(Path(tmp).rglob("tdata"))
            c = await TDesktop(str(td)).ToTelethon(session=f"{tmp}/s.session", flag=UseCurrentSession, proxy=parse_proxy(proxy))
        else:
            Path(f"{tmp}/s.session").write_bytes(blob)
            c = TelegramClient(f"{tmp}/s", aid_ or API_ID, ah_ or API_HASH, proxy=parse_proxy(proxy))
        await c.connect()
        if not await c.is_user_authorized(): raise RuntimeError("сессия не авторизована (мертва или не тот формат/api_id)")
        return J({"id": await save_new(c, proxy, lang, f.get("label"), f)})
    except Exception:
        if c is not None:
            try: await c.disconnect()
            except Exception: pass
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

async def h_import_str(req: Request):
    return await _import(None, "", await req.json())

async def h_import_file(req: Request):
    q = dict(req.query_params); blob = await req.body()
    if not blob: raise HTTPException(400, "пустой файл")
    if len(blob) > 40_000_000: raise HTTPException(400, "файл больше 40 МБ")
    return await _import(blob, req.headers.get("x-filename", ""), q)

async def h_page(): return FileResponse(HERE / "accounts.html")

def setup(app, check_auth):
    """check_auth(authorization_header) — функция проверки админа из main.py (бросает HTTPException)."""
    global _check_auth
    _check_auth = check_auth
    R = router; add = lambda path, fn, m: R.add_api_route(path, handler(fn), methods=[m])
    add("", h_list, "GET"); add("/activity", h_activity_all, "GET"); add("/{aid:int}/activity", h_activity, "GET")
    add("/settings", h_settings_get, "GET"); add("/settings", h_settings_put, "PUT")
    add("/gemini/test", h_gem_test, "POST"); add("/bulk/start", h_bulk_start, "POST")
    add("/appeal/texts", h_appeal_texts, "GET"); add("/{aid:int}/spam/appeal", h_appeal, "POST")
    add("/notify/test", h_notify_test, "POST"); add("/monitor/run", h_monitor_run, "POST")
    add("/login/phone", h_phone, "POST"); add("/login/code", h_code, "POST")
    add("/login/qr", h_qr, "POST"); add("/login/qr/poll", h_qr_poll, "GET")
    add("/import", h_import_str, "POST"); add("/import/file", h_import_file, "POST")
    add("/{aid:int}", h_patch, "PATCH"); add("/{aid:int}", h_delete, "DELETE")
    add("/{aid:int}/refresh", h_refresh, "POST"); add("/{aid:int}/logs", h_logs, "GET")
    add("/{aid:int}/tasks", h_tasks, "GET"); add("/{aid:int}/funnel", h_funnel, "POST")
    add("/{aid:int}/channels/auto", h_channels_auto, "POST"); add("/{aid:int}/channels/check", h_channels_check, "POST")
    add("/{aid:int}/check-username", h_check_username, "POST"); add("/{aid:int}/warmup/{act}", h_warm, "POST")
    app.include_router(R)
    app.add_api_route("/accounts", h_page, methods=["GET"], include_in_schema=False)

