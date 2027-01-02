"""Supabase persistence for Patrick Hunter."""
import json
import logging
import log_privacy
import os
import time
from datetime import datetime, timezone
from typing import Any, Optional

import aiohttp

logger = logging.getLogger(__name__)

# Адрес проекта БЕЗ значения по умолчанию: старый проект удалён, нужен адрес нового
# (Supabase -> Project Settings -> API -> Project URL).
SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").strip().rstrip("/")

# service_role (legacy, JWT «eyJ…») или новый secret-ключ («sb_secret_…»).
SUPABASE_SERVICE_ROLE_KEY = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()

ACCOUNT_RETRY_SEC = 60


def supabase_headers(key: str) -> dict:
    """Новые secret-ключи (sb_secret_…) — не JWT и передаются только в apikey;
    legacy service_role (eyJ…) нужен ещё и в Authorization."""
    headers = {"apikey": key}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


class SupabaseStore:
    def __init__(self, label: str):
        self.label = label
        self.enabled = bool(
            SUPABASE_URL
            and SUPABASE_SERVICE_ROLE_KEY
        )
        self.account_id: Optional[int] = None
        self.session: Optional[aiohttp.ClientSession] = None
        self._last_resolve = 0.0

    async def start(self):
        if not self.enabled:
            logger.warning(
                "[%s] Supabase disabled: нужны переменные "
                "SUPABASE_URL и SUPABASE_SERVICE_ROLE_KEY",
                self.label,
            )
            return

        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=10)
        )
        await self._resolve_account()

    async def _resolve_account(self) -> bool:
        """Находит (или создаёт) строку accounts этого аккаунта. Безопасно вызывать повторно."""
        self._last_resolve = time.monotonic()
        try:
            rows = await self._request(
                "GET",
                "/rest/v1/accounts",
                params={
                    "account_number":
                        f"eq.{self._account_number()}",
                    "select":
                        "id,account_number,name",
                },
            )

            if rows:
                self.account_id = int(rows[0]["id"])
            else:
                # Строки нет (БД новая и без DATABASE_URL) — создаём сами
                created = await self._request(
                    "POST",
                    "/rest/v1/accounts",
                    params={"on_conflict": "account_number"},
                    payload={
                        "account_number": self._account_number(),
                        "name": self.label,
                    },
                    extra_headers={
                        "Prefer": "return=representation,resolution=merge-duplicates",
                    },
                )
                if created:
                    self.account_id = int(created[0]["id"])
                    logger.info("[%s] Supabase: создана строка accounts", self.label)

        except Exception as e:
            logger.warning(
                "[%s] Supabase: не удалось получить строку аккаунта (%s) — повторю позже",
                self.label, str(e)[:200],
            )
        return self.account_id is not None

    async def _ensure_account(self) -> bool:
        """Если БД была недоступна/пуста на старте — раз в минуту пробуем снова,
        а не молчим до следующего деплоя."""
        if self.account_id is not None:
            return True
        if not self.enabled or not self.session:
            return False
        if time.monotonic() - self._last_resolve < ACCOUNT_RETRY_SEC:
            return False
        return await self._resolve_account()

    async def stop(self):
        if self.session:
            await self.session.close()
            self.session = None

    def _account_number(self) -> int:
        digits = "".join(
            ch for ch in self.label
            if ch.isdigit()
        )
        return int(digits or "1")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params=None,
        payload=None,
        extra_headers=None,
    ):
        if not self.enabled or not self.session:
            return None

        headers = {
            **supabase_headers(SUPABASE_SERVICE_ROLE_KEY),
            "Content-Type": "application/json",
            **(extra_headers or {}),
        }

        async with self.session.request(
            method,
            log_privacy.https_base(SUPABASE_URL) + path,
            headers=headers,
            params=params,
            json=payload,
            allow_redirects=False, ssl=True,      # только HTTPS с проверкой сертификата, без перенаправлений
        ) as resp:
            body = await resp.text()

            if resp.status >= 300:
                raise RuntimeError(
                    f"Supabase HTTP {resp.status}: "
                    f"{body[:500]}"
                )

            if not body:
                return None

            return json.loads(body)

    async def set_connected(self, connected: bool):
        if not await self._ensure_account():
            return

        try:
            payload = {
                "connected": connected,
            }

            if connected:
                payload["last_connected_at"] = (
                    datetime.now(
                        timezone.utc
                    ).isoformat()
                )

            await self._request(
                "PATCH",
                "/rest/v1/accounts",
                params={
                    "id":
                        f"eq.{self.account_id}"
                },
                payload=payload,
            )

        except Exception:
            logger.exception(
                "[%s] Supabase connection status "
                "update failed",
                self.label,
            )

    async def balance_snapshot(self, balance: float):
        """Сохраняет реальный баланс, прочитанный из Профиля."""
        if not await self._ensure_account():
            return

        try:
            await self._request(
                "POST",
                "/rest/v1/balance_snapshots",
                payload={
                    "account_id": self.account_id,
                    "balance": round(float(balance), 2),
                    "captured_at":
                        datetime.now(
                            timezone.utc
                        ).isoformat(),
                },
            )
        except Exception:
            logger.exception(
                "[%s] Balance snapshot write failed",
                self.label,
            )

    async def event(
        self,
        event_type: str,
        *,
        stars: float = 0,
        task_type=None,
        promo_code=None,
        status=None,
        error_reason=None,
    ):
        if not await self._ensure_account():
            return

        payload = {
            "p_account_id":
                self.account_id,
            "p_event_type":
                event_type,
            "p_stars":
                stars,
            "p_task_type":
                task_type,
            "p_promo_code":
                promo_code,
            "p_status":
                status,
            "p_error_reason":
                error_reason,
        }

        try:
            await self._request(
                "POST",
                "/rest/v1/rpc/record_patrick_event",
                payload=payload,
            )
        except Exception:
            logger.exception(
                "[%s] Supabase event write failed: %s",
                self.label,
                event_type,
            )

    async def log(
        self,
        level: str,
        event_type: str,
        message: str,
        error: str = None,
        metadata: dict[str, Any] | None = None,
    ):
        if not await self._ensure_account():
            return

        payload = {
            "account_id":
                self.account_id,
            "level":
                level.upper(),
            "event_type":
                event_type,
            "message":
                message[:4000],
            "error":
                error[:4000]
                if error
                else None,
            "metadata":
                metadata or {},
        }

        try:
            await self._request(
                "POST",
                "/rest/v1/app_logs",
                payload=log_privacy.seal(payload),
            )
        except Exception:
            logger.exception(
                "[%s] Supabase log write failed",
                self.label,
            )

    async def knowledge(self, fingerprint, kind, title, text, data, account):
        """«Обучение»: запись о том, что отдал бот (knowledge.py). Ошибки глотаем."""
        if not self.enabled or not self.session:
            return
        try:
            await self._request(
                "POST",
                "/rest/v1/rpc/patrick_knowledge_upsert",
                payload={
                    "p_fingerprint": fingerprint,
                    "p_kind": kind,
                    "p_title": (title or "")[:200],
                    "p_text": (text or "")[:3000],
                    "p_data": data or {},
                    "p_account": account,
                },
            )
        except Exception as e:
            logger.debug("[%s] knowledge write failed: %s", self.label, e)

    async def job_load(self):
        """Расписание задач этого аккаунта (scheduler.py)."""
        if not self.enabled or not self.session:
            return []
        return await self._request(
            "GET", "/rest/v1/job_schedule",
            params={"select": "*", "account_number": f"eq.{self._account_number()}"},
        ) or []

    async def job_get(self, job):
        """Одна строка job_schedule этого аккаунта (свежее чтение, без кэша) или None."""
        if not self.enabled or not self.session:
            return None
        rows = await self._request(
            "GET", "/rest/v1/job_schedule",
            params={"select": "*", "account_number": f"eq.{self._account_number()}", "job": f"eq.{job}"},
        ) or []
        return rows[0] if rows else None

    async def job_save(self, job, next_run_at, last_run_at, status, message, data):
        """-> True, если запись попала в БД."""
        if not self.enabled or not self.session:
            return False
        await self._request(
            "POST", "/rest/v1/job_schedule",
            params={"on_conflict": "account_number,job"},
            payload={
                "account_number": self._account_number(), "job": job,
                "next_run_at": next_run_at, "last_run_at": last_run_at,
                "last_status": status, "last_message": message,
                "data": data or {},
            },
            extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )
        return True

    async def job_insert_new(self, job, data) -> bool:
        """Создать строку job_schedule, ТОЛЬКО если её ещё нет (атомарно: ON CONFLICT DO NOTHING).
        -> True, если строку создали мы. Нужно для аренды сессии: два инстанса не создадут её оба."""
        if not self.enabled or not self.session:
            return False
        rows = await self._request(
            "POST", "/rest/v1/job_schedule",
            params={"on_conflict": "account_number,job"},
            payload={"account_number": self._account_number(), "job": job, "last_status": "ok",
                     "last_message": "", "data": data or {}},
            extra_headers={"Prefer": "resolution=ignore-duplicates,return=representation"},
        )
        return bool(rows)

    # ---------- общие для всех нод захваты (кластер) ----------
    _claims_pruned = 0.0

    async def claim_global(self, key: str):
        """Атомарно занять общий ключ (например, чек) на весь кластер: строка job_schedule с account_number=0
        создаётся INSERT ... ON CONFLICT DO NOTHING — из нескольких нод выигрывает одна.
        -> True — ключ занят нами; False — уже занят другой нодой; None — БД недоступна (решает вызывающий)."""
        if not self.enabled or not self.session:
            return None
        try:
            rows = await self._request(
                "POST", "/rest/v1/job_schedule",
                params={"on_conflict": "account_number,job"},
                payload={"account_number": 0, "job": str(key)[:200], "last_status": "ok", "last_message": self.label,
                         "data": {"by": self.label, "ts": time.time()}},
                extra_headers={"Prefer": "resolution=ignore-duplicates,return=representation"},
            )
            won = bool(rows)
        except Exception as e:
            logger.warning("[%s] общий захват %s: %s", self.label, key, str(e)[:150])
            return None
        if time.monotonic() - SupabaseStore._claims_pruned > 3600:      # старые захваты чистим раз в час
            SupabaseStore._claims_pruned = time.monotonic()
            try:
                cutoff = datetime.fromtimestamp(time.time() - 3 * 86400, timezone.utc).isoformat()
                await self._request("DELETE", "/rest/v1/job_schedule",
                                    params={"account_number": "eq.0", "updated_at": f"lt.{cutoff}"},
                                    extra_headers={"Prefer": "return=minimal"})
            except Exception as e:
                logger.debug("claims prune: %s", e)
        return won

    async def job_cas(self, job, expect_boot, expect_seq, data) -> bool:
        """Условное обновление data строки job_schedule (compare-and-swap, одна атомарная операция в БД):
        запись меняется, только если в ней всё ещё boot/seq такие, какими мы их прочитали.
        -> True, если обновили; False — за это время строку изменил кто-то другой (гонка проиграна)."""
        if not self.enabled or not self.session:
            return False
        params = {"account_number": f"eq.{self._account_number()}", "job": f"eq.{job}"}
        params["data->>boot"] = f"eq.{expect_boot}" if expect_boot is not None else "is.null"
        params["data->>seq"] = f"eq.{int(expect_seq)}" if expect_seq is not None else "is.null"
        params["select"] = "account_number"        # нужен лишь факт обновления — не возвращаем всю строку
        rows = await self._request(
            "PATCH", "/rest/v1/job_schedule", params=params,
            payload={"data": data or {}, "last_status": "ok", "last_message": ""},
            extra_headers={"Prefer": "return=representation"},
        )
        return bool(rows)

    # ---------- автовывод (withdraw.py) ----------
    @staticmethod
    def _withdraw_payload(job):
        keys = ("gift_code", "gift_emoji", "gift_name", "stars", "friend_id", "mode", "status", "error",
                "balance_before", "balance_after", "steps", "bot_response", "finished_at")
        return {k: job.get(k) for k in keys}

    async def withdraw_create(self, job):
        if not self.enabled or not self.session:
            return None
        p = self._withdraw_payload(job)
        p["account_number"] = self._account_number()
        p["created_at"] = job.get("created_at")
        rows = await self._request("POST", "/rest/v1/withdrawals", payload=p,
                                   extra_headers={"Prefer": "return=representation"})
        return rows[0]["id"] if rows else None

    async def withdraw_update(self, wid, job):
        if not self.enabled or not self.session:
            return
        await self._request("PATCH", "/rest/v1/withdrawals", params={"id": f"eq.{wid}"},
                            payload=self._withdraw_payload(job),
                            extra_headers={"Prefer": "return=minimal"})
