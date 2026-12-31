"""Автовывод: как только на балансе набралось N звёзд — запускает обычный сценарий withdraw.py.

Настройки хранятся по аккаунтам (job_schedule → settings) и меняются через ИИ-ассистента.
ENV (значения по умолчанию): AUTO_WITHDRAW=1, AUTO_WITHDRAW_THRESHOLD=15,
AUTO_WITHDRAW_GIFT=15_1, AUTO_WITHDRAW_MODE=friend (получатель — WITHDRAW_FRIEND_ID).

Защиты: результат «unverified» (баланс не уменьшился) сразу выключает автовывод аккаунта;
три неудачи подряд — тоже; между попытками не меньше 30 минут.
"""
import asyncio
import logging
import os
import time

import withdraw as wd

logger = logging.getLogger(__name__)

DEFAULTS = {
    "enabled": os.getenv("AUTO_WITHDRAW", "1") != "0",
    "threshold": float(os.getenv("AUTO_WITHDRAW_THRESHOLD", "15") or 15),
    "gift": os.getenv("AUTO_WITHDRAW_GIFT", "15_1"),
    "mode": os.getenv("AUTO_WITHDRAW_MODE", "friend"),
    "fails": 0,
}
CHECK_EVERY = 60
MIN_GAP = 30 * 60
_last_try: dict = {}


def config(acc) -> dict:
    saved = acc.sched.setting("auto_withdraw")
    return {**DEFAULTS, **(saved if isinstance(saved, dict) else {})}


def price_of(gift: str, mode: str):
    g = wd.GIFT_BY_CODE.get(gift)
    return (g["self_stars"] if mode == "self" else g["stars"]) if g else None


async def update(acc, **changes) -> dict:
    cfg = {**config(acc), **changes}
    if cfg["mode"] not in ("self", "friend"):
        raise ValueError("режим: self или friend")
    if not price_of(cfg["gift"], cfg["mode"]):
        raise ValueError(f"подарок {cfg['gift']} недоступен")
    cfg["threshold"] = max(15.0, float(cfg["threshold"]))
    if changes.get("enabled"):
        cfg["fails"] = 0
    await acc.sched.set_settings(auto_withdraw=cfg)
    return cfg


def ready_to_withdraw(acc, cfg) -> bool:
    ps = acc.profile_stats
    price = price_of(cfg["gift"], cfg["mode"])
    if not (cfg["enabled"] and price and acc.ready and not acc.dead):
        return False
    if not ps.balance_updated_at or ps.balance < max(cfg["threshold"], price):
        return False
    if int(ps.activated or 0) < wd.MIN_ACTIVATED:
        return False
    # те же запреты, что и у ручного вывода из админки
    return acc.protection.cooldown_left() <= 0 and not acc.sched.lurking()


async def _attempt(acc, cfg):
    _last_try[acc.label] = time.monotonic()
    await acc.tg_logger.log(f"💸 Автовывод: на балансе {acc.profile_stats.balance:.2f}⭐, запускаю")
    job = await wd.manager.start(acc, cfg["gift"], cfg["mode"])
    while not job.get("finished_at"):
        await asyncio.sleep(3)
    if job["status"] == "success":
        if cfg["fails"]:
            await update(acc, fails=0)
        return
    fails = cfg["fails"] + 1
    stop = job["status"] == "unverified" or fails >= 3
    await update(acc, fails=fails, enabled=not stop)
    if stop:
        await acc.tg_logger.log("🛑 Автовывод выключен: проверь вкладку «Выводы»",
                                error=job.get("error") or job["status"], pin=True)


async def loop(get_accounts):
    while True:
        await asyncio.sleep(CHECK_EVERY)
        if not wd.ENABLED:
            continue
        for acc in list(get_accounts() or []):
            try:
                if wd.manager.is_running():
                    break
                if time.monotonic() - _last_try.get(acc.label, -MIN_GAP) < MIN_GAP:
                    continue
                cfg = config(acc)
                if ready_to_withdraw(acc, cfg):
                    await _attempt(acc, cfg)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("[%s] автовывод: %s", acc.label, e)
