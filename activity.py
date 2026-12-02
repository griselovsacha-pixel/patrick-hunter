"""
Журнал активности аккаунтов: что именно сделал аккаунт — какой пост прочитал, на какой поставил реакцию (какую),
какой комментарий и под каким постом написал, куда вступил, как прошла сессия, что делал мастер снятия спамблока.

Таблица center_activity создаётся автоматически (см. DDL), старые данные не затрагиваются.
Работает для ВСЕХ аккаунтов: и перенесённых из «Центра», и запущенных из переменных TELEGRAM_SESSION_N
(они автоматически заводятся в центре — см. accounts_center.adopt_bot_account).
"""
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger("accounts_center.activity")
KYIV = ZoneInfo("Europe/Kyiv")

DDL = """
create table if not exists center_activity(
  id bigserial primary key,
  account_id int references center_accounts(id) on delete cascade,
  ts timestamptz default now(),
  kind text not null,            -- read | react | comment | join | session | profile | spam | appeal | error
  channel text, post_id bigint, post_url text, post_text text,
  emoji text, text text, ok boolean default true, meta jsonb default '{}'::jsonb);
create index if not exists center_activity_acc_ts on center_activity(account_id, ts desc);
create index if not exists center_activity_kind on center_activity(account_id, kind, ts desc);
alter table center_activity enable row level security;
"""

KINDS_RU = {
    "read": "прочитан пост", "react": "реакция", "comment": "комментарий", "join": "вступление",
    "session": "сессия", "profile": "профиль", "spam": "спамблок", "appeal": "апелляция", "error": "ошибка",
}


def post_url(channel, post_id, comment_id=None):
    """https://t.me/<канал>/<id> (для комментария — с ?comment=<id>). Для каналов без username ссылки нет."""
    ch = (channel or "").lstrip("@")
    if not ch or not post_id or not ch.replace("_", "").isalnum():
        return None
    u = f"https://t.me/{ch}/{int(post_id)}"
    return u + (f"?comment={int(comment_id)}" if comment_id else "")


def _clip(s, n):
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


async def rec(pool, aid, kind, *, channel=None, post_id=None, post_text=None, emoji=None, text=None,
              ok=True, meta=None, url=None, comment_id=None):
    """Записать действие. Никогда не бросает исключение: журнал не должен ломать работу аккаунта."""
    if pool is None or not aid:
        return
    try:
        await pool.execute(
            """insert into center_activity(account_id,kind,channel,post_id,post_url,post_text,emoji,text,ok,meta)
               values($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)""",
            aid, kind, channel, int(post_id) if post_id else None,
            url or post_url(channel, post_id, comment_id), _clip(post_text, 220) or None, emoji,
            _clip(text, 600) or None, bool(ok), meta or {})
    except Exception as e:                                               # pragma: no cover
        logger.warning("activity.rec: %r", e)


def describe(r):
    """Одна человекочитаемая строка по записи — для ленты и для ИИ."""
    k, ch = r["kind"], r.get("channel") or ""
    pid = f" #{r['post_id']}" if r.get("post_id") else ""
    if k == "read":
        return f"Прочитал пост{pid} в {ch}"
    if k == "react":
        return f"Поставил реакцию {r.get('emoji') or ''} на пост{pid} в {ch}"
    if k == "comment":
        return f"Написал комментарий под постом{pid} в {ch}: «{r.get('text') or ''}»"
    if k == "join":
        return f"Вступил в {ch}" + (f" ({r['text']})" if r.get("text") else "")
    return r.get("text") or KINDS_RU.get(k, k)


async def feed(pool, aid, *, limit=100, kind=None, days=14, before_id=None):
    """Лента активности аккаунта (новые сверху)."""
    limit = max(1, min(int(limit or 100), 300))
    args, cond = [aid, datetime.now(timezone.utc) - timedelta(days=max(1, min(int(days or 14), 90)))], ["account_id=$1", "ts>=$2"]
    if kind and kind != "all":
        kinds = [k for k in str(kind).split(",") if k in KINDS_RU]
        if kinds:
            args.append(kinds); cond.append(f"kind = any(${len(args)})")
    if before_id:
        args.append(int(before_id)); cond.append(f"id < ${len(args)}")
    args.append(limit)
    rows = await pool.fetch(
        f"""select id,ts,kind,channel,post_id,post_url,post_text,emoji,text,ok,meta from center_activity
            where {' and '.join(cond)} order by id desc limit ${len(args)}""", *args)
    out = []
    for r in rows:
        d = dict(r); d["title"] = describe(d); d["kind_ru"] = KINDS_RU.get(d["kind"], d["kind"]); out.append(d)
    return out


async def summary(pool, aid):
    """Счётчики: сегодня / 7 дней / всего + по дням за неделю + последнее действие каждого вида."""
    now = datetime.now(KYIV); d0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = await pool.fetch(
        """select kind,
              count(*) filter (where ts >= $2) as today,
              count(*) filter (where ts >= $3) as week,
              count(*) as total, max(ts) as last
           from center_activity where account_id=$1 and kind in ('read','react','comment','join','session') group by kind""",
        aid, d0, d0 - timedelta(days=6))
    by = {r["kind"]: {"today": int(r["today"]), "week": int(r["week"]), "total": int(r["total"]), "last": r["last"]} for r in rows}
    days = await pool.fetch(
        """select (ts at time zone 'Europe/Kyiv')::date as d, kind, count(*) n from center_activity
           where account_id=$1 and ts >= $2 and kind in ('read','react','comment') group by 1,2 order by 1""",
        aid, d0 - timedelta(days=6))
    per_day = {}
    for r in days:
        per_day.setdefault(str(r["d"]), {"read": 0, "react": 0, "comment": 0})[r["kind"]] = int(r["n"])
    return {"kinds": by, "per_day": per_day}


async def counts_since(pool, aid, days=14):
    """Для ИИ: что аккаунт делал за последние N дней (числа, без текста постов)."""
    rows = await pool.fetch(
        """select kind, count(*) n, count(distinct channel) ch from center_activity
           where account_id=$1 and ts >= now() - make_interval(days => $2) and kind in ('read','react','comment','join') group by kind""",
        aid, int(days))
    return {r["kind"]: {"count": int(r["n"]), "channels": int(r["ch"])} for r in rows}
