"""
DailyClaimer — сбор ежедневного бонуса.

Отдельно обрабатывает всплывашку "поставь свою личную ссылку в описание
профиля, чтобы получать +1⭐ каждый день": проставляет REFERRAL_LINK в bio
через BioManager, парсит из текста всплывашки "через сколько можно забрать"
и планирует следующую попытку ровно на это время.
"""
import asyncio
import datetime
import logging
import random

from utils import human_delay, parse_next_daily_seconds, looks_like_bio_link_popup, solve_math
from core import utcnow
from antiban import CooldownActiveError, OperationFrozen
from knowledge import is_ad

logger = logging.getLogger(__name__)


class DailyClaimer:
    def __init__(self, client, core, tg_logger, profile_stats, bio_manager, label: str, db=None):
        self.client = client
        self.core = core
        self.tg_logger = tg_logger
        self.profile_stats = profile_stats
        self.bio_manager = bio_manager
        self.label = label
        self.db = db
        self._wake = asyncio.Event()
        self._woken_manually = False
        self.sched = None  # scheduler.JobScheduler, ставится из account.py

    async def collect_once(self) -> int:
        """Возвращает количество секунд до следующей попытки."""
        try:
            await self.tg_logger.log("📅 Начинаю сбор ежедневки...")
            ad_seen = False   # бот ответил рекламой вместо всплывающего окна (см. ниже)

            for attempt in range(3):
                if attempt > 0:
                    await self.core.delay(8, 13)

                async with self.core.bot_lock.acquire():
                    msg = await self.core._open_unlocked()
                    if not msg or not msg.buttons:
                        self.profile_stats.add_error("Ежедневка: бот не ответил")
                        continue

                    profile_clicked = False
                    since = utcnow()
                    for row in msg.buttons:
                        for btn in row:
                            if any(w in btn.text.lower() for w in ["профил", "profile"]):
                                await self.core.click_raw(btn)
                                profile_clicked = True
                                break
                        if profile_clicked:
                            break
                    if not profile_clicked:
                        self.profile_stats.add_error("Ежедневка: профиль не найден")
                        continue

                    msg = await self.core.wait_fresh(since, timeout=8)
                    if msg:
                        await self.profile_stats.update_from_profile_text(msg.text or "")
                    if not msg or not msg.buttons:
                        self.profile_stats.add_error("Ежедневка: нет ответа после профиля")
                        continue

                    daily_clicked = False
                    daily_btn = None
                    for row in msg.buttons:
                        for btn in row:
                            if any(w in btn.text.lower() for w in ["еже", "daily", "бонус"]):
                                daily_btn = btn
                                daily_clicked = True
                                break
                        if daily_clicked:
                            break
                    if not daily_clicked:
                        self.profile_stats.add_error("Ежедневка: кнопка не найдена")
                        continue

                    # ГЛАВНЫЙ ФИКС: бот отвечает на эту кнопку через
                    # ВСПЛЫВАЮЩЕЕ ОКНО (Telegram callback-алерт), а не новым
                    # сообщением — см. скриншоты "Бонус можно получить раз в
                    # 24 часа! Осталось: Xч Yм". Раньше мы этот алерт вообще
                    # не читали, ждали новое сообщение (которое никогда не
                    # придёт), проваливались в фолбэк-опрос истории и там
                    # случайно ловили СТАРЫЙ текст экрана Профиля — из-за
                    # этого рождался ложный детект "всплывашка про био" при
                    # каждом клике, даже когда реальная причина — обычный
                    # суточный кулдаун.
                    since = utcnow()
                    alert_text, _ = await self.core.click_button(daily_btn)

                    if alert_text:
                        return await self._handle_alert(alert_text, claimed_hint=ad_seen)

                    # Алерта не было (редкий случай, обычно сразу после
                    # рестарта — Telegram не всегда возвращает алерт на
                    # первый клик после реконнекта). Раньше здесь стояла
                    # проверка looks_like_bio_link_popup(text), но она
                    # оказалась ложной: text в этом фолбэке — это СТАРОЕ
                    # сообщение (экран Профиля), а не реальный ответ бота,
                    # и статичная подсказка "поставь ссылку в био" есть на
                    # этом экране ВСЕГДА. Из-за этого ссылка переставлялась
                    # заново на каждый такой случай, хотя она уже стояла.
                    # Теперь просто честно логируем и коротко ретраим —
                    # без спекулятивных действий по непроверенному тексту.
                    msg = await self.core.wait_fresh(since, timeout=8)
                    if not msg:
                        self.profile_stats.add_error("Ежедневка: нет ответа после нажатия")
                        continue

                    text = msg.text or ""

                    # По «Обучению» бот ВСЕГДА отвечает на «Ежедневку» рекламой (NFT/магазин/PvP/ГДЗ…) вместо
                    # всплывающего окна, но бонус при этом засчитывается: повторное нажатие через минуты
                    # даёт «Бонус можно получить раз в 24 часа! Осталось: 23 ч 5x мин». Раньше реклама
                    # разбиралась как «непонятный ответ» (а текст «…тебе уже доступны…» — даже как «уже
                    # забрана»), и сбор не попадал в статистику. Теперь: помечаем и перепроверяем нажатием.
                    if is_ad(msg) or ("новые задания" in text.lower() and "доступны" in text.lower()):
                        ad_seen = True
                        first = (text.strip().splitlines() or [""])[0][:50]
                        await self.tg_logger.log(f"📅 Вместо ответа бот показал рекламу «{first}» — проверю повторным нажатием")
                        continue

                    if looks_like_bio_link_popup(text):
                        await self.tg_logger.log(
                            f"⚠️ Не получил алерт-ответ на клик ежедневки, "
                            f"похоже на старый экран Профиля (не действие, просто лог):\n{text[:200]}"
                        )
                        wait_sec = 5 * 60
                        await self.tg_logger.log(f"⏳ Не смог понять ответ, перепроверю через {wait_sec // 60}м")
                        return wait_sec

                    if any(w in text.lower() for w in ["уже", "завтра", "получил", "следующ", "приходи", "через"]):
                        wait_sec = parse_next_daily_seconds(text)
                        h, m = wait_sec // 3600, (wait_sec % 3600) // 60
                        await self.tg_logger.log(f"ℹ️ Ежедневка уже забрана, следующая через {h}ч {m}м")
                        return wait_sec

                    if not msg.buttons:
                        self.profile_stats.add_error(f"Ежедневка: нет кнопок: {text[:80]}")
                        continue

                    if "проверка" in text.lower() or any(op in text for op in ["+", "-", "*", "/"]):
                        since2 = utcnow()
                        solved = await self.core.captcha.solve_if_needed(msg)
                        if solved:
                            resp = await self.core.wait_fresh(since2, timeout=8)
                            return await self._finish_collect(resp)
                        else:
                            self.profile_stats.add_error("Ежедневка: капча не решена")
                            continue

                    res = solve_math(text)
                    if res is not None:
                        clicked_math = False
                        for row in msg.buttons:
                            for btn in row:
                                if btn.text.strip() == str(res):
                                    since2 = utcnow()
                                    await self.core.click_raw(btn)
                                    clicked_math = True
                                    break
                            if clicked_math:
                                break
                        if clicked_math:
                            resp = await self.core.wait_fresh(since2, timeout=8)
                            return await self._finish_collect(resp)
                        self.profile_stats.add_error(f"Ежедневка: ответ {res} не найден")
                        continue

                    self.profile_stats.add_error(f"Ежедневка: непонятный ответ: {text[:60]}")
                    continue

            await self.tg_logger.log("Ежедневка: все 3 попытки провалились", error="3 попытки")
            return 3600

        except CooldownActiveError as e:
            wait = int(e.remaining + random.uniform(60, 240))
            await self.tg_logger.log(f"🛡 Ежедневка отложена: КД аккаунта, повтор через {wait // 60} мин")
            return wait
        except OperationFrozen:
            raise
        except Exception as e:
            logger.error(f"[{self.label}] Ошибка ежедневки: {e}")
            self.profile_stats.add_error(f"Ежедневка exception: {str(e)[:50]}")
            await self.tg_logger.log("Ошибка ежедневки", error=str(e))
            return 3600

    async def _record_claim(self, note: str):
        self.profile_stats.daily_collected_today = True
        now = utcnow()
        last = getattr(self, "_last_recorded", None)
        if last and (now - last).total_seconds() < 20 * 3600:
            return   # защита от двойной записи за одни сутки
        self._last_recorded = now
        if self.db:
            await self.db.event("daily_bonus", stars=1.0)
        await self.tg_logger.log(f"📅 Ежедневка собрана (+1⭐): {note}")

    async def _handle_alert(self, alert_text: str, claimed_hint: bool = False) -> int:
        """Реальный ответ бота на кнопку ежедневки, полученный как
        всплывающее окно (см. click_button). Бывает ДВУХ типов, и это
        разные ситуации:

        1. Кулдаун: "Бонус можно получить раз в 24 часа! Осталось: Xч Yм"
           — ничего делать не нужно, просто ждём это время.
        2. Нет ссылки в био: "Сначала поставьте свою личную ссылку в
           описание или измените настройки конфиденциальности" — вот тут
           ДЕЙСТВИТЕЛЬНО нужно ставить ссылку (и перепроверять чаще, а не
           ждать полные сутки).

        Раньше это не различалось: код либо не читал алерт вообще (и путал
        с ним старый текст экрана Профиля), либо читал, но не проверял,
        ПРО ЧТО алерт, и одинаково молча ждал 24ч в обоих случаях."""
        if looks_like_bio_link_popup(alert_text):
            if not self.bio_manager.allowed():
                await self.tg_logger.log("📎 Бот просит ссылку в био, но аккаунт ещё прогревается — поставлю после прогрева")
                return 6 * 60 * 60
            await self.tg_logger.log(f"📎 Бот просит ссылку в био (реальный алерт):\n{alert_text}")
            ok = await self.bio_manager.ensure_referral_bio(force=True)
            self._bio_retries = getattr(self, "_bio_retries", 0) + 1
            # после нескольких неудач не долбим бота каждые 10 минут
            wait_sec = 10 * 60 if self._bio_retries <= 3 else 60 * 60
            status = "поставил, перепроверю" if ok else "не смог поставить, попробую снова"
            await self.tg_logger.log(f"⏳ Ссылку в био {status} через {wait_sec // 60}м")
            return wait_sec

        low = alert_text.lower()
        wait_sec = parse_next_daily_seconds(alert_text)
        if claimed_hint and wait_sec >= 22 * 3600:
            # до следующего бонуса почти полные сутки + перед этим была реклама вместо ответа =
            # бонус только что засчитан
            await self._record_claim("бот показал рекламу, повторное нажатие подтвердило кулдаун")
            return wait_sec
        if "получил" in low and "осталось" not in low and "раз в" not in low:
            # настоящий успешный ответ (если бот когда-нибудь вернёт его всплывающим окном)
            await self._record_claim(alert_text[:100])
            return 24 * 3600
        await self.tg_logger.log(f"⏳ Ежедневка на кулдауне (реальный алерт бота):\n{alert_text}")
        return wait_sec

    async def _finish_collect(self, resp) -> int:
        resp_text = (resp.text or "") if resp else ""
        wait_sec = parse_next_daily_seconds(resp_text) if resp_text else 24 * 3600
        h, m = wait_sec // 3600, (wait_sec % 3600) // 60
        self.profile_stats.daily_collected_today = True
        if self.db:
            await self.db.event("daily_bonus", stars=1.0)
        if resp:
            await self.profile_stats.update_from_profile_text(resp_text)
        await self.tg_logger.log(f"📅 Ежедневка собрана!\n📩 {resp_text[:150]}\n⏳ Следующая через {h}ч {m}м")
        return wait_sec

    def request(self) -> bool:
        """Ручной запуск из админки."""
        self._wake.set()
        return True

    async def _sleep(self, sec: float, shown: float = None):
        """Спим sec секунд; ручной запуск (админка) будит раньше. shown — что показывать как «следующий запуск»."""
        await self.sched.set_next("daily", shown if shown is not None else sec)
        self._woken_manually = False
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=sec)
            self._woken_manually = True
        except asyncio.TimeoutError:
            pass
        self._wake.clear()

    async def _wait_allowed(self):
        """Затишье/тихие часы ультра-прогрева и КД аккаунта: ежедневку не трогаем.
        Ручной запуск из админки (request) прерывает ожидание."""
        prot = self.core.protection
        if prot is None:
            return
        while True:
            wait = prot.job_block_seconds("daily")
            if wait <= 0:
                return
            await self._sleep(min(wait, 1800), wait)
            if self._woken_manually:
                return

    async def run_forever(self):
        # Не стартуем сразу после рестарта: ждём по сохранённому расписанию (scheduler.py)
        await self._sleep(await self.sched.plan_initial("daily", (120, 420)))
        prot = self.core.protection
        while True:
            await self._wait_allowed()
            self.sched.begin("daily")
            wait_sec = 3600
            try:
                if prot is not None:
                    wait_sec = await prot.run_op("daily", self.collect_once)
                else:
                    wait_sec = await self.collect_once()
                await self.sched.end("daily", "ok", f"следующая попытка через {int(wait_sec // 60)} мин")
            except OperationFrozen as e:
                await self.sched.end("daily", "error", str(e)[:200])
                await self.tg_logger.log("Ежедневка зависла и была прервана", error=str(e)[:120])
                wait_sec = 1800
            except Exception as e:
                await self.sched.end("daily", "error", str(e)[:200])
                raise
            await self._sleep(wait_sec)
