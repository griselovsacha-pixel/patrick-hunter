"""Уведомления центра аккаунтов в Telegram (Bot API) — отдельный модуль без зависимостей от БД.

ENV:
  CENTER_NOTIFY_BOT_TOKEN  — токен бота (BotFather). Обязателен. Допустимо и NOTIFY_BOT_TOKEN.
  CENTER_NOTIFY_CHAT_ID    — куда слать (по умолчанию 5458870502). ВАЖНО: этот пользователь должен один раз
                             написать боту /start, иначе Telegram не даст боту писать первым.

Свойства:
  * send() только кладёт сообщение в очередь и сразу возвращается — основной код никогда не ждёт сеть;
  * один воркер, темп ~1 сообщение/сек, ретраи при 429 и сетевых ошибках;
  * key+ttl — защита от повторов: одно и то же событие не чаще, чем раз в ttl секунд;
  * при ошибке доставки (бот не запущен пользователем, неверный токен) ошибка запоминается (last_error)
    и пишется в лог сервера — основная работа не страдает.
"""
import asyncio
import logging
import os
import time

logger = logging.getLogger("accounts_center.notify")

API = "https://api.telegram.org"
MAX_LEN = 3900


class Notifier:
    def __init__(self):
        self.token = (os.getenv("CENTER_NOTIFY_BOT_TOKEN") or os.getenv("NOTIFY_BOT_TOKEN") or "").strip()
        self.chat_id = (os.getenv("CENTER_NOTIFY_CHAT_ID") or "5458870502").strip()
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.last_error = ""
        self._q = None
        self._task = None
        self._ses = None
        self._ttl: dict = {}
        self._blocked_until = 0.0

    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def status(self) -> dict:
        return {"configured": self.configured(), "token_set": bool(self.token), "chat_id": self.chat_id,
                "sent": self.sent, "failed": self.failed, "dropped": self.dropped,
                "queue": self._q.qsize() if self._q else 0, "last_error": self.last_error}

    def start(self):
        if self._q is None:
            self._q = asyncio.Queue(maxsize=300)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._worker())

    async def stop(self, flush_sec: float = 6.0):
        """Пытается доставить остаток очереди (например, сообщение «центр остановлен»), затем закрывается."""
        end = time.monotonic() + flush_sec
        while self._q is not None and not self._q.empty() and time.monotonic() < end:
            await asyncio.sleep(0.3)
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._ses is not None and not self._ses.closed:
            await self._ses.close()

    def send(self, text: str, key: str | None = None, ttl: float = 0, silent: bool = False) -> bool:
        """Ставит сообщение в очередь. Всегда пишет событие в лог сервера."""
        logger.info("[notify] %s", text.replace("\n", " | ")[:300])
        now = time.monotonic()
        if key and ttl:
            if self._ttl.get(key, 0) > now:
                return False
            self._ttl[key] = now + ttl
            if len(self._ttl) > 2000:
                self._ttl = {k: v for k, v in self._ttl.items() if v > now}
        if not self.configured() or self._q is None:
            return False
        try:
            self._q.put_nowait((text, silent))
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            return False

    async def _session(self):
        import aiohttp
        if self._ses is None or self._ses.closed:
            self._ses = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._ses

    async def post(self, text: str, silent: bool = False) -> tuple[bool, str]:
        """Одна отправка (с ретраями). Возвращает (успех, описание ошибки)."""
        if not self.configured():
            return False, "не задан CENTER_NOTIFY_BOT_TOKEN"
        err = ""
        for chunk_start in range(0, max(len(text), 1), MAX_LEN):
            chunk = text[chunk_start:chunk_start + MAX_LEN]
            for attempt in range(3):
                try:
                    ses = await self._session()
                    async with ses.post(f"{API}/bot{self.token}/sendMessage", json={
                        "chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                        "disable_web_page_preview": True, "disable_notification": silent}) as r:
                        j = await r.json(content_type=None)
                    if j.get("ok"):
                        err = ""
                        break
                    code, desc = j.get("error_code"), j.get("description", "")
                    if code == 429:
                        await asyncio.sleep(min(float((j.get("parameters") or {}).get("retry_after", 5)) + 1, 60))
                        err = "429 too many requests"
                        continue
                    if code == 400 and "parse" in desc.lower():       # сломанная HTML-разметка — шлём простым текстом
                        import re
                        plain = re.sub(r"<[^>]+>", "", chunk)
                        async with ses.post(f"{API}/bot{self.token}/sendMessage", json={
                                "chat_id": self.chat_id, "text": plain, "disable_web_page_preview": True}) as r2:
                            j2 = await r2.json(content_type=None)
                        if j2.get("ok"):
                            err = ""
                            break
                    err = f"{code} {desc}"
                    break                                              # 400/401/403/404: повтор бессмысленен
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    err = f"{type(e).__name__}: {e}"
                    await asyncio.sleep(2 * (attempt + 1))
            if err:
                return False, err
        return True, ""

    async def _worker(self):
        while True:
            text, silent = await self._q.get()
            if time.monotonic() < self._blocked_until:
                self.dropped += 1
                continue
            ok, err = await self.post(text, silent)
            if ok:
                self.sent += 1
            else:
                self.failed += 1
                self.last_error = err
                logger.error("Уведомление не доставлено: %s", err)
                if err.startswith(("401", "403", "404")):
                    # токен неверный / пользователь не нажал /start у бота: пауза, чтобы не долбить API
                    self._blocked_until = time.monotonic() + 300
            await asyncio.sleep(1.1)
