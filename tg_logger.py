"""
TgLogger — логи проекта в Telegram через ОТДЕЛЬНОГО БОТА (аккаунты ни в какую группу не вступают).

Что и куда уходит:
  * ошибки (error=...) и вехи (pin=True, «можно выводить») — сразу, со звуком;
    одна и та же ошибка одного аккаунта чаще, чем раз в LOG_ERROR_DEDUP_MIN минут, не шлётся
    (повторы считаются и попадают в сводку); не больше LOG_ERROR_BURST сообщений в минуту;
  * всё остальное (обычные события) — копится в памяти и раз в LOG_DIGEST_HOURS часов (по умолчанию 5)
    уходит ОДНОЙ сводкой: по каждому аккаунту — что делал и сколько раз. Перед остановкой сервиса
    остаток тоже отправляется.
  * в Supabase и в консоль Render пишется всё как раньше (вкладка «Логи» в админке не меняется).

ENV:
  LOG_BOT_TOKEN        токен бота логов (BotFather). Если не задан — берётся CENTER_NOTIFY_BOT_TOKEN.
  LOG_BOT_CHAT_ID      куда слать (по умолчанию CENTER_NOTIFY_CHAT_ID). Этот пользователь должен один раз
                       нажать у бота /start.
  LOG_DIGEST_HOURS     период сводки, по умолчанию 5
  LOG_ERROR_DEDUP_MIN  окно «та же ошибка», по умолчанию 15
  LOG_ERROR_BURST      максимум мгновенных ошибок в минуту, по умолчанию 10

Премиум-эмодзи в сообщениях бота подставляет premium_emoji.html() (см. center_notify.Notifier.post).
"""
import asyncio
import datetime
import html
import logging
import os
import re
import time
from collections import deque

from config import TIMEZONE_OFFSET
import center_notify
import cluster

logger = logging.getLogger(__name__)

LOG_BOT_TOKEN = (os.getenv("LOG_BOT_TOKEN") or "").strip()
LOG_BOT_CHAT_ID = (os.getenv("LOG_BOT_CHAT_ID") or "").strip()
DIGEST_HOURS = max(0.05, float(os.getenv("LOG_DIGEST_HOURS", "5") or 5))
ERROR_DEDUP_SEC = max(0, float(os.getenv("LOG_ERROR_DEDUP_MIN", "15") or 15)) * 60
ERROR_BURST = max(1, int(os.getenv("LOG_ERROR_BURST", "10") or 10))

_bot = center_notify.Notifier()
if LOG_BOT_TOKEN:
    _bot.token = LOG_BOT_TOKEN
if LOG_BOT_CHAT_ID:
    _bot.chat_id = LOG_BOT_CHAT_ID

_post_lock = None            # создаётся лениво внутри event loop


def _esc(s: str) -> str:
    return re.sub(r"`([^`\n]+)`", r"<code>\1</code>", html.escape(s, quote=False))


def _now_str() -> str:
    now = datetime.datetime.utcnow() + datetime.timedelta(hours=TIMEZONE_OFFSET)
    return now.strftime("%d.%m %H:%M:%S")


def _node_suffix() -> str:
    """При нескольких сервисах добавляем имя ноды, чтобы было видно, откуда запись."""
    return f" · {cluster.NODE_NAME}" if (cluster.CLUSTER_TOKEN or cluster.PEERS) else ""


def format_card(label: str, action: str, error: str = None) -> str:
    """Карточка лога: заголовок, подробности цитатой, ошибка отдельно, подпись с аккаунтом и временем."""
    title, _, body = action.strip().partition("\n")
    body = body.strip()
    if len(body) > 2500:
        body = body[:2500] + "…"
    if not title[:1] or title[0].isalnum():
        title = ("⚠️ " if error else "ℹ️ ") + title
    out = [f"<b>{_esc(title[:500])}</b>"]
    if body:
        tag = "blockquote expandable" if body.count("\n") >= 5 else "blockquote"
        out.append(f"<{tag}>{_esc(body)}</blockquote>")
    if error:
        out.append(f"<blockquote>❌ <b>Ошибка:</b> {_esc(str(error)[:600])}</blockquote>")
    out.append(f"👤 <i>{html.escape(label)}{html.escape(_node_suffix())}</i>  🕐 <i>{_now_str()}</i>")
    return "\n\n".join(out)


async def _bot_post(text: str, silent: bool = False, pin: bool = False):
    """Все отправки бота логов идут по одной, ~1 сообщение/сек (лимит Telegram на чат)."""
    global _post_lock
    if not _bot.configured():
        return False, "не задан токен бота логов (LOG_BOT_TOKEN)"
    if _post_lock is None:
        _post_lock = asyncio.Lock()
    async with _post_lock:
        res = await _bot.post(text, silent=silent, pin=pin)
        await asyncio.sleep(1.1)
    return res


_NORM_RX = re.compile(r"`[^`\n]*`|\d+(?:[.,]\d+)?")


def _norm(text: str) -> str:
    """Ключ для группировки одинаковых событий: без кодов, чисел и подробностей на следующих строках."""
    return _NORM_RX.sub("#", text.split("\n", 1)[0]).strip()[:120]


def _dur(sec: float) -> str:
    m = max(1, int(sec // 60))
    return f"{m // 60} ч {m % 60} мин" if m >= 60 else f"{m} мин"


class _Digest:
    """Копит обычные события и раз в DIGEST_HOURS часов шлёт по ним сводку."""

    MAX_KEYS_PER_ACCOUNT = 200

    def __init__(self):
        self._data: dict = {}            # label -> {"total": int, "keys": {norm: [count, last_text]}}
        self._suppressed: dict = {}      # label -> сколько повторов ошибок не отправили сразу
        self._since = time.time()
        self._task = None

    def add(self, label: str, action: str):
        d = self._data.setdefault(label, {"total": 0, "keys": {}})
        d["total"] += 1
        k = _norm(action)
        if k not in d["keys"] and len(d["keys"]) >= self.MAX_KEYS_PER_ACCOUNT:
            k = "(прочее)"
        e = d["keys"].setdefault(k, [0, ""])
        e[0] += 1
        e[1] = action.split("\n", 1)[0]

    def suppressed(self, label: str):
        self._suppressed[label] = self._suppressed.get(label, 0) + 1

    def empty(self) -> bool:
        return not self._data and not self._suppressed

    def compose(self, reason: str = "") -> str | None:
        if self.empty():
            return None
        total = sum(v["total"] for v in self._data.values())
        head = (f"📊 <b>Сводка логов</b>{html.escape(_node_suffix())}\n"
                f"🕐 <i>{_now_str()} · за {_dur(time.time() - self._since)}"
                f"{' · ' + html.escape(reason) if reason else ''}</i>\n"
                f"Событий: <b>{total}</b> · аккаунтов: <b>{len(self._data)}</b>")
        parts = [head]
        for label in sorted(self._data):
            d = self._data[label]
            rows = sorted(d["keys"].values(), key=lambda e: -e[0])[:10]
            lines = []
            for n, text in rows:
                t = re.sub(r"`", "", text)[:160]
                lines.append(f"×{n}  {html.escape(t, quote=False)}")
            more = len(d["keys"]) - len(rows)
            if more > 0:
                lines.append(f"… и ещё {more} видов событий")
            sup = self._suppressed.pop(label, 0)
            if sup:
                lines.append(f"🔁 повторов ошибок (не слали сразу): {sup}")
            tag = "blockquote expandable" if len(lines) > 5 else "blockquote"
            parts.append(f"👤 <b>{html.escape(label)}</b> · {d['total']}\n<{tag}>" + "\n".join(lines) + f"</{tag}>")
        for label, sup in sorted(self._suppressed.items()):
            parts.append(f"👤 <b>{html.escape(label)}</b>\n<blockquote>🔁 повторов ошибок (не слали сразу): {sup}</blockquote>")
        return "\n\n".join(parts)

    async def flush(self, reason: str = ""):
        text = self.compose(reason)
        if not text:
            return
        ok, err = await _bot_post(text, silent=True)
        if ok:
            self._data.clear()
            self._suppressed.clear()
            self._since = time.time()
        else:
            # не доставили — оставляем накопленное до следующей попытки (но не растим бесконечно)
            logger.warning("Сводка логов не доставлена: %s", err)

    async def _loop(self):
        while True:
            await asyncio.sleep(DIGEST_HOURS * 3600)
            try:
                await self.flush()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Сводка логов: %r", e)

    def start(self):
        if self._task is None or self._task.done():
            self._since = time.time()
            self._task = asyncio.create_task(self._loop())
        if not _bot.configured():
            logger.warning("Логи в Telegram выключены: не задан LOG_BOT_TOKEN (или CENTER_NOTIFY_BOT_TOKEN). "
                           "Логи идут только в Supabase и консоль Render.")
        elif not LOG_BOT_TOKEN:
            logger.warning("LOG_BOT_TOKEN не задан — логи идут через бота центра (CENTER_NOTIFY_BOT_TOKEN).")

    async def stop(self):
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        try:
            await asyncio.wait_for(self.flush("перед остановкой сервиса"), 20)
        except Exception as e:
            logger.debug("финальная сводка: %r", e)
        try:
            await _bot.stop(flush_sec=0)
        except Exception:
            pass


digest = _Digest()
_recent_errors: dict = {}                 # (label, норм. текст ошибки) -> время последней отправки
_burst: deque = deque()                   # времена последних мгновенных отправок


def start_digest():
    digest.start()


async def stop_digest():
    await digest.stop()


def _allow_immediate(label: str, error: str) -> bool:
    now = time.monotonic()
    key = (label, _norm(str(error)))
    last = _recent_errors.get(key)
    if last is not None and now - last < ERROR_DEDUP_SEC:
        return False
    while _burst and now - _burst[0] > 60:
        _burst.popleft()
    if len(_burst) >= ERROR_BURST:
        return False
    _burst.append(now)
    _recent_errors[key] = now
    if len(_recent_errors) > 2000:
        cutoff = now - ERROR_DEDUP_SEC
        for k in [k for k, v in _recent_errors.items() if v < cutoff]:
            _recent_errors.pop(k, None)
    return True


class TgLogger:
    def __init__(self, client, label: str, db=None):
        self.client = client
        self.label = label
        self.db = db
        self.protection = None    # оставлено для совместимости с account.py
        # log() только кладёт запись в очередь — ни сеть, ни БД не тормозят рабочий код.
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._worker = None

    async def setup(self):
        """Раньше тут аккаунт вступал в группу логов. Теперь ничего не делаем: логи шлёт бот."""
        return

    def start_worker(self):
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run_worker())

    async def stop_worker(self):
        if self._worker and not self._worker.done():
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass
        self._worker = None

    async def _run_worker(self):
        while True:
            action, error, pin = await self._queue.get()
            try:
                await self._deliver(action, error, pin)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[{self.label}] Воркер логов: {e}")

    async def log(self, action: str, error: str = None, pin: bool = False):
        """Основной метод: 'время / действие / ошибка'. Возвращается сразу —
        консоль пишем тут же (Render-логи), Supabase и бота — воркер."""
        status = f"❌ ОШИБКА: {error}" if error else "✅ OK"
        (logger.error if error else logger.info)(f"[{self.label}] {action} | {status}")
        item = (action, error, pin)
        if self._worker is None:
            self.start_worker()
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()  # выбрасываем самую старую
            except asyncio.QueueEmpty:
                pass
            try:
                self._queue.put_nowait(item)
            except asyncio.QueueFull:
                pass

    async def _deliver(self, action: str, error: str, pin: bool):
        if self.db:
            await self.db.log("ERROR" if error else "INFO", "telegram", action, error=error)

        if not (error or pin):
            digest.add(self.label, action)          # обычное событие — в сводку
            return

        # ошибка / веха — сразу
        if error and not pin and not _allow_immediate(self.label, error):
            digest.suppressed(self.label)
            return
        card = format_card(self.label, action, error)
        ok, err = await _bot_post(card, silent=False, pin=bool(pin))
        if not ok:
            logger.warning(f"[{self.label}] Бот логов не доставил ({err}) — запись уйдёт в сводку")
            digest.add(self.label, ("❌ " if error else "") + action)

    async def milestone(self, stars: float):
        """Закреплённое сообщение о достижении звёздной вехи."""
        text = f"🌟 Накоплено {stars:.2f}⭐ — можно выводить!"
        await self.log(text, pin=True)
