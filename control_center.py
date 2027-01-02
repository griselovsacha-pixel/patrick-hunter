"""
Центр управления аккаунтом (админка → «Центр управления»).

Работает с УЖЕ подключёнными аккаунтами сервиса (в том числе теми, что ждут ручного запуска):
  GET  /api/admin/cc/info?account=N        телефон, username, ID, статус 2FA, сохранённый пароль 2FA
  POST /api/admin/cc/twofa                 {account, password} — сохранить пароль 2FA (пусто — удалить)
  GET  /api/admin/cc/codes?account=N       последние сообщения от Telegram (777000): коды входа
  GET  /api/admin/cc/sessions?account=N    все авторизации аккаунта (устройства)
  POST /api/admin/cc/sessions/terminate    {account, hash} — завершить одну; {account, all:true} — все, кроме текущей
  POST /api/admin/cc/session-string        {account} — НОВАЯ строка сессии (отдельная авторизация, текущая не трогается)
  POST /api/admin/cc/tdata                 {account} — НОВЫЙ tdata.zip (тоже отдельная авторизация)

Ключевой принцип: действующую сессию, которой работает бот, НИКУДА не выдаём. Иначе два клиента с одним ключом
= AuthKeyDuplicated и мёртвая сессия. Вместо этого живой клиент подтверждает вход новому (как «войти по QR» на
другом устройстве), и мы отдаём ключ этой новой, независимой авторизации. Она видна в списке сессий и завершается отдельно.

Пароль 2FA хранится в Supabase зашифрованным (Fernet, ключ выводится из SUPABASE_SERVICE_ROLE_KEY, одинаковый на
всех серверах кластера); сам Telegram пароль не отдаёт — это то, что вы установили вручную и сохранили здесь.
"""
import asyncio
import base64
import hashlib
import io
import logging
import os
import re
import shutil
import tempfile
import zipfile
from datetime import timezone

from fastapi import Header, HTTPException, Request
from fastapi.responses import Response
from telethon import TelegramClient, functions, errors
from telethon.sessions import StringSession

logger = logging.getLogger(__name__)

VAULT_JOB = "vault"
_locks: dict = {}

CODE_RE = re.compile(r"(?<!\d)(\d{5,6})(?!\d)")


def _fernet():
    from cryptography.fernet import Fernet
    seed = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "") or os.getenv("CLUSTER_TOKEN", "") or os.getenv("ADMIN_PASSWORD", "")
    if not seed:
        return None
    key = base64.urlsafe_b64encode(hashlib.sha256(("ph-vault:" + seed).encode()).digest())
    return Fernet(key)


def _iso(dt):
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def register(app, get_accounts, check_admin_auth, number_of):
    def find(n: int):
        acc = next((a for a in get_accounts() if number_of(a) == n), None)
        if not acc:
            raise HTTPException(status_code=404, detail="Аккаунт не найден")
        return acc

    def live(n: int):
        """Аккаунт с подключённым клиентом (ready не нужен: на паузе ожидания запуска клиент тоже подключён)."""
        acc = find(n)
        c = getattr(acc, "client", None)
        if c is None or not c.is_connected() or acc.dead:
            raise HTTPException(status_code=409, detail="Аккаунт сейчас не подключён к Telegram")
        return acc, c

    async def body_of(request: Request) -> dict:
        try:
            b = await request.json()
        except Exception:
            b = {}
        return b if isinstance(b, dict) else {}

    # ---------- хранилище 2FA ----------
    async def vault_get(acc) -> dict:
        try:
            rows = await acc.db.job_load() or []
        except Exception as e:
            logger.warning("cc: vault read: %r", e)
            return {}
        for r in rows:
            if r.get("job") == VAULT_JOB:
                return r.get("data") or {}
        return {}

    async def vault_put(acc, data: dict):
        await acc.db.job_save(VAULT_JOB, None, None, "ok", "", data)

    # ---------- info ----------
    @app.get("/api/admin/cc/info")
    async def cc_info(account: int, authorization: str | None = Header(default=None)):
        check_admin_auth(authorization)
        acc, c = live(account)
        me = getattr(acc, "me", None)
        try:
            me = await c.get_me()
        except Exception:
            pass
        has_2fa = None
        try:
            pw = await c(functions.account.GetPasswordRequest())
            has_2fa = bool(pw.has_password)
        except Exception as e:
            logger.debug("cc: get_password: %r", e)
        saved = None
        v = await vault_get(acc)
        f = _fernet()
        if v.get("twofa_enc") and f:
            try:
                saved = f.decrypt(v["twofa_enc"].encode()).decode()
            except Exception:
                saved = None
        return {
            "account": account, "label": acc.label, "held": bool(getattr(acc, "held", False)),
            "phone": ("+" + me.phone) if me and getattr(me, "phone", None) and not str(me.phone).startswith("+") else getattr(me, "phone", None),
            "username": getattr(me, "username", None), "tg_id": getattr(me, "id", None),
            "name": " ".join(x for x in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if x) or None,
            "has_2fa": has_2fa, "twofa": saved, "twofa_saved_at": v.get("saved_at"),
        }

    @app.post("/api/admin/cc/twofa")
    async def cc_twofa(request: Request, authorization: str | None = Header(default=None)):
        check_admin_auth(authorization)
        b = await body_of(request)
        acc = find(int(b.get("account") or 0))
        pwd = str(b.get("password") or "")
        f = _fernet()
        if not f:
            raise HTTPException(status_code=500, detail="Нет ключа шифрования (SUPABASE_SERVICE_ROLE_KEY)")
        from datetime import datetime
        data = {"twofa_enc": f.encrypt(pwd.encode()).decode(), "saved_at": datetime.now(timezone.utc).isoformat()} if pwd else {}
        await vault_put(acc, data)
        return {"ok": True, "saved": bool(pwd)}

    # ---------- коды входа ----------
    @app.get("/api/admin/cc/codes")
    async def cc_codes(account: int, authorization: str | None = Header(default=None)):
        check_admin_auth(authorization)
        acc, c = live(account)
        try:
            msgs = await c.get_messages(777000, limit=8)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Не удалось прочитать сообщения Telegram: {e}")
        out = []
        for m in msgs:
            txt = (m.message or "").strip()
            if not txt:
                continue
            code = CODE_RE.search(txt)
            out.append({"date": _iso(m.date), "code": code.group(1) if code else None, "text": txt[:400]})
        return {"account": account, "messages": out}

    # ---------- список сессий ----------
    @app.get("/api/admin/cc/sessions")
    async def cc_sessions(account: int, authorization: str | None = Header(default=None)):
        check_admin_auth(authorization)
        acc, c = live(account)
        try:
            r = await c(functions.account.GetAuthorizationsRequest())
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Не удалось получить список сессий: {e}")
        items = []
        for a in r.authorizations:
            items.append({
                "hash": str(a.hash), "current": bool(a.current), "official": bool(getattr(a, "official_app", False)),
                "device": a.device_model, "platform": a.platform, "system": a.system_version,
                "app": a.app_name, "app_version": a.app_version, "ip": a.ip, "country": a.country, "region": a.region,
                "created": _iso(a.date_created), "active": _iso(a.date_active),
                "password_pending": bool(getattr(a, "password_pending", False)),
            })
        items.sort(key=lambda x: (not x["current"], x["active"] or ""), reverse=False)
        return {"account": account, "sessions": items}

    @app.post("/api/admin/cc/sessions/terminate")
    async def cc_terminate(request: Request, authorization: str | None = Header(default=None)):
        check_admin_auth(authorization)
        b = await body_of(request)
        acc, c = live(int(b.get("account") or 0))
        try:
            if b.get("all"):
                await c(functions.auth.ResetAuthorizationsRequest())
                return {"ok": True, "detail": "Все остальные сессии завершены"}
            h = int(b.get("hash"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="hash: число")
        except errors.FreshResetAuthorisationForbiddenError:
            raise HTTPException(status_code=409, detail="Telegram не даёт завершать сессии, пока текущей нет 24 часов")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Ошибка Telegram: {e}")
        try:
            await c(functions.account.ResetAuthorizationRequest(hash=h))
        except errors.FreshResetAuthorisationForbiddenError:
            raise HTTPException(status_code=409, detail="Telegram не даёт завершать сессии, пока текущей нет 24 часов")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Ошибка Telegram: {e}")
        return {"ok": True, "detail": "Сессия завершена"}

    # ---------- новая авторизация через подтверждение «входа по QR» ----------
    async def new_authorization(acc, c, api_id: int, api_hash: str):
        """Создаёт НОВУЮ независимую авторизацию, подтверждённую живым клиентом. -> (клиент, строка сессии)."""
        kw = {}
        try:
            px = c._proxy          # тот же маршрут, что у аккаунта (страна IP не должна внезапно меняться)
            if px:
                kw["proxy"] = px
        except Exception:
            pass
        nc = TelegramClient(StringSession(), api_id, api_hash, **kw)
        await nc.connect()
        try:
            qr = await nc.qr_login()
            await c(functions.auth.AcceptLoginTokenRequest(token=qr.token))
            try:
                await qr.wait(timeout=30)
            except errors.SessionPasswordNeededError:
                raise HTTPException(status_code=409, detail="Для нового входа требуется пароль 2FA — он не подтверждается автоматически")
            return nc, nc.session.save()
        except BaseException:
            try:
                await nc.disconnect()
            except Exception:
                pass
            raise

    def single(n):
        lock = _locks.setdefault(n, asyncio.Lock())
        if lock.locked():
            raise HTTPException(status_code=409, detail="Для этого аккаунта уже идёт генерация — подождите")
        return lock

    @app.post("/api/admin/cc/session-string")
    async def cc_session_string(request: Request, authorization: str | None = Header(default=None)):
        check_admin_auth(authorization)
        b = await body_of(request)
        n = int(b.get("account") or 0)
        acc, c = live(n)
        async with single(n):
            api_id, api_hash = c.api_id, c.api_hash
            try:
                nc, s = await asyncio.wait_for(new_authorization(acc, c, api_id, api_hash), 60)
            except HTTPException:
                raise
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail="Telegram не подтвердил вход вовремя")
            except Exception as e:
                raise HTTPException(status_code=502, detail=f"Не удалось создать сессию: {type(e).__name__}: {e}")
            try:
                await nc.disconnect()
            except Exception:
                pass
        return {"ok": True, "session": s, "api_id": api_id,
                "note": "Это новая отдельная авторизация. Текущая сессия аккаунта не затронута. Не запускайте эту строку на втором сервисе, пока аккаунт работает тут."}

    @app.post("/api/admin/cc/tdata")
    async def cc_tdata(request: Request, authorization: str | None = Header(default=None)):
        check_admin_auth(authorization)
        b = await body_of(request)
        n = int(b.get("account") or 0)
        acc, c = live(n)
        try:
            from opentele.api import API, UseCurrentSession
            from opentele.tl import TelegramClient as OClient
        except BaseException as e:
            raise HTTPException(status_code=500, detail=f"opentele недоступен ({e}). Нужен Python 3.11/3.12 и пакет opentele")
        async with single(n):
            api = API.TelegramDesktop
            tmp = tempfile.mkdtemp(prefix="cc_tdata_")
            oc = None
            try:
                nc, s = await asyncio.wait_for(new_authorization(acc, c, api.api_id, api.api_hash), 60)
                await nc.disconnect()
                oc = OClient(StringSession(s), api=api)
                await oc.connect()
                tdesk = await oc.ToTDesktop(flag=UseCurrentSession, api=api)
                folder = os.path.join(tmp, "tdata")
                tdesk.SaveTData(folder)
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for root, _d, files in os.walk(folder):
                        for fn in files:
                            p = os.path.join(root, fn)
                            z.write(p, os.path.relpath(p, tmp))
                data = buf.getvalue()
            except HTTPException:
                raise
            except asyncio.TimeoutError:
                raise HTTPException(status_code=504, detail="Telegram не подтвердил вход вовремя")
            except BaseException as e:
                if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
                    raise
                raise HTTPException(status_code=502, detail=f"Не удалось собрать tdata: {type(e).__name__}: {e}")
            finally:
                try:
                    if oc:
                        await oc.disconnect()
                except BaseException:
                    pass
                shutil.rmtree(tmp, ignore_errors=True)
        return Response(content=data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="tdata_account{n}.zip"'})
