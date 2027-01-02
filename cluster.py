"""
cluster.py — несколько сервисов Render («ноды») и ОДНА общая админка.

Зачем. Аккаунтов на один Render-сервис много не посадишь (память 512 МБ, один IP на всех).
Решение: тот же самый проект разворачивается ещё раз — в другом регионе, со своими аккаунтами
и со своим IP. Для Telegram это ровно то же самое, что ещё несколько аккаунтов в первом сервисе,
но управлять всеми хочется из одной админки.

Роли (переменная NODE_ROLE):
  panel  (по умолчанию) — ваш текущий сервис. Отдаёт админку (/admin), центр аккаунтов, ассистента
                          и САМ ходит к воркерам: команды по аккаунту воркера пересылает ему,
                          списки (аккаунты, задачи, прокси, защита, выводы…) склеивает в один.
  worker               — дополнительный сервис: запускает свои аккаунты и отвечает панели по тому же
                          API (/api/admin/*). Центр аккаунтов / воронка / обход бота на нём выключены
                          (иначе две ноды работали бы с одними и теми же сессиями).

Как панель находит воркеров. CLUSTER_PEERS = «имя=https://адрес,имя2=https://адрес2».
Авторизация между сервисами — общий секрет CLUSTER_TOKEN (одинаковый на всех нодах):
панель шлёт воркеру «Authorization: Bearer <CLUSTER_TOKEN>», main.check_admin_auth его принимает.

Номера аккаунтов НЕ должны пересекаться между нодами (по номеру хранятся строки в Supabase):
на панели — TELEGRAM_SESSION_1..5, на воркере — TELEGRAM_SESSION_6..10 (и MAX_ACCOUNTS=10).

Без CLUSTER_TOKEN и CLUSTER_PEERS модуль ничего не делает — проект работает как раньше.
"""
import asyncio
import json
import logging
import os
import time
from urllib.parse import parse_qs

import aiohttp

logger = logging.getLogger(__name__)

NODE_NAME = (os.getenv("NODE_NAME") or "main").strip() or "main"
NODE_ROLE = (os.getenv("NODE_ROLE") or "panel").strip().lower()
NODE_REGION = (os.getenv("NODE_REGION") or "").strip()
CLUSTER_TOKEN = (os.getenv("CLUSTER_TOKEN") or "").strip()
IS_WORKER = NODE_ROLE == "worker"

# Центр аккаунтов + воронка: только на панели (иначе две ноды поднимут одни и те же сессии)
CENTER_ENABLED = (os.getenv("CENTER_ENABLED") or ("0" if IS_WORKER else "1")) != "0"
# Обход кнопок бота («Обучение»): только на одной ноде
CRAWLER_ENABLED = (os.getenv("NODE_CRAWLER") or ("0" if IS_WORKER else "1")) != "0"
# «Чек забирает один аккаунт» — теперь на весь кластер (через БД), а не только внутри ноды
CHECK_CLAIM = bool(CLUSTER_TOKEN) and (os.getenv("CLUSTER_CHECK_CLAIM") or "1") != "0"

PEER_TIMEOUT_SEC = int(os.getenv("CLUSTER_PEER_TIMEOUT_SEC", "40"))   # воркер на Render может «просыпаться» долго
INFO_TTL_SEC = 15
HOP_HEADER = "x-cluster-hop"


def _parse_peers(raw: str):
    out = []
    for i, part in enumerate(p.strip() for p in (raw or "").split(",") if p.strip()):
        if "=" in part and not part.lower().startswith("http"):
            name, url = part.split("=", 1)
        else:
            name, url = f"node{i + 2}", part
        name, url = name.strip(), url.strip().rstrip("/")
        if url.startswith("http"):
            out.append(Peer(name or f"node{i + 2}", url))
    return out


class Peer:
    def __init__(self, name: str, url: str):
        self.name = name
        self.url = url
        self.info: dict | None = None     # последний ответ /api/admin/node-info
        self.info_ts = 0.0
        self.error: str | None = None

    @property
    def online(self) -> bool:
        return self.info is not None and self.error is None

    @property
    def numbers(self) -> set:
        return {int(a["account"]) for a in (self.info or {}).get("accounts", []) if a.get("account") is not None}


PEERS: list = _parse_peers(os.getenv("CLUSTER_PEERS", ""))


def active() -> bool:
    """Панель с настроенными воркерами."""
    return bool(CLUSTER_TOKEN and PEERS)


# ---------------------------------------------------------------------------
# HTTP к воркерам
# ---------------------------------------------------------------------------
_session: aiohttp.ClientSession | None = None


def _ses() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=PEER_TIMEOUT_SEC))
    return _session


async def close():
    if _session is not None and not _session.closed:
        await _session.close()


async def forward(peer: Peer, method: str, path: str, query: str = "", body: bytes | None = None,
                  content_type: str | None = None):
    """-> (status, content_type, cache_control, bytes). Бросает исключение, если воркер недоступен."""
    url = peer.url + path + (("?" + query) if query else "")
    headers = {"Authorization": f"Bearer {CLUSTER_TOKEN}", "X-Cluster-Hop": "1"}
    if content_type:
        headers["Content-Type"] = content_type
    async with _ses().request(method, url, data=body or None, headers=headers) as r:
        data = await r.read()
        return r.status, r.headers.get("Content-Type") or "application/json", r.headers.get("Cache-Control"), data


# ---------------------------------------------------------------------------
# Топология: какие аккаунты на каком воркере
# ---------------------------------------------------------------------------
async def refresh_peer(peer: Peer):
    try:
        st, _ct, _cc, data = await forward(peer, "GET", "/api/admin/node-info")
        if st != 200:
            raise RuntimeError(f"HTTP {st}")
        peer.info = json.loads(data)
        peer.error = None
    except Exception as e:
        peer.error = f"{type(e).__name__}: {str(e)[:120]}"
        logger.warning("кластер: воркер «%s» недоступен: %s", peer.name, peer.error)
    peer.info_ts = time.time()


async def refresh_all(force: bool = False):
    todo = [p for p in PEERS if force or time.time() - p.info_ts > INFO_TTL_SEC]
    if todo:
        await asyncio.gather(*(refresh_peer(p) for p in todo), return_exceptions=True)


async def refresh_loop():
    """Фоновое обновление списка аккаунтов воркеров (и заодно не даёт воркеру уснуть)."""
    await asyncio.sleep(5)
    while True:
        try:
            await refresh_all(force=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug("кластер: refresh_loop: %r", e)
        await asyncio.sleep(INFO_TTL_SEC)


async def owner(number: int) -> Peer | None:
    """Воркер, на котором работает аккаунт number (None — аккаунт локальный или неизвестен)."""
    for p in PEERS:
        if number in p.numbers:
            return p
    # не нашли — возможно, аккаунт только что добавили: один раз перечитываем устаревшие данные
    await refresh_all()
    for p in PEERS:
        if number in p.numbers:
            return p
    return None


def peer_by_name(name: str) -> Peer | None:
    return next((p for p in PEERS if p.name == name), None)


async def remote_runtime() -> dict:
    """номер аккаунта воркера -> {connected, dead, proxy, node, online} (из кэша)."""
    out = {}
    for p in PEERS:
        for a in (p.info or {}).get("accounts", []):
            try:
                n = int(a["account"])
            except Exception:
                continue
            out[n] = {"connected": bool(a.get("connected")) and p.online, "dead": a.get("dead"),
                      "proxy": a.get("proxy"), "node": p.name, "online": p.online, "ready": bool(a.get("ready"))}
    return out


def nodes_status(local_info: dict) -> list:
    """Сводка по сервисам для админки: сначала этот (панель), затем воркеры."""
    def row(name, role, region, accounts, rss, online, error, local):
        return {"name": name, "role": role, "region": region, "local": local, "online": online, "error": error,
                "accounts": len(accounts), "ready": sum(1 for a in accounts if a.get("ready")),
                "dead": sum(1 for a in accounts if a.get("dead")), "rss_mb": rss}
    out = [row(NODE_NAME, NODE_ROLE, NODE_REGION, local_info.get("accounts", []), local_info.get("rss_mb"), True, None, True)]
    for p in PEERS:
        info = p.info or {}
        out.append(row(p.name, info.get("role") or "worker", info.get("region") or "", info.get("accounts", []),
                       info.get("rss_mb"), p.online, p.error, False))
    return out


# ---------------------------------------------------------------------------
# ASGI-прослойка панели: пересылка команд воркерам и склейка списков
# ---------------------------------------------------------------------------
# запросы «по аккаунту»: номер — в query (?account=N) или в JSON-теле {"account": N}
ROUTED = {
    "/api/admin/run", "/api/admin/start", "/api/admin/proxy/mode", "/api/admin/proxy/url", "/api/admin/warmup",
    "/api/admin/protection/clear", "/api/admin/probe-withdraw", "/api/admin/refresh-profile",
    "/api/admin/withdraw", "/api/admin/account-avatar", "/api/admin/proxies/check",
    "/api/admin/cc/info", "/api/admin/cc/twofa", "/api/admin/cc/codes", "/api/admin/cc/sessions",
    "/api/admin/cc/sessions/terminate", "/api/admin/cc/session-string", "/api/admin/cc/tdata",
}
# списки вида {"accounts": [...]}: локальный + воркеров
MERGE_GET = {"/api/admin/jobs", "/api/admin/proxies", "/api/admin/protection", "/api/admin/accounts-info",
             "/api/admin/withdrawals"}
CRAWL_PATHS = {"/api/admin/knowledge/crawl", "/api/admin/knowledge/crawl-status"}


async def _read_body(receive) -> bytes:
    chunks = []
    while True:
        msg = await receive()
        if msg["type"] != "http.request":
            break
        chunks.append(msg.get("body", b""))
        if not msg.get("more_body"):
            break
    return b"".join(chunks)


def _replay(body: bytes):
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)          # после тела приложение ждёт «disconnect» — не отдаём его раньше времени
        return {"type": "http.disconnect"}
    return receive


async def _respond(send, status: int, body: bytes, content_type: str = "application/json", extra: dict | None = None):
    headers = [(b"content-type", content_type.encode()), (b"content-length", str(len(body)).encode())]
    for k, v in (extra or {}).items():
        if v:
            headers.append((k.lower().encode(), str(v).encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _json_error(send, status: int, detail: str, headers: dict | None = None):
    await _respond(send, status, json.dumps({"detail": detail}, ensure_ascii=False).encode(), extra=headers)


class ClusterMiddleware:
    def __init__(self, app, check_auth=None, local_accounts=None):
        self.app = app
        self.check_auth = check_auth              # main.check_admin_auth (бросает HTTPException)
        self.local_accounts = local_accounts or (lambda: [])

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not active() or not scope["path"].startswith("/api/admin/"):
            return await self.app(scope, receive, send)
        hdrs = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if HOP_HEADER in hdrs:                    # запрос уже пришёл от панели — обрабатываем только у себя
            return await self.app(scope, receive, send)

        path, method = scope["path"], scope["method"]
        query = scope.get("query_string", b"").decode()
        q = {k: v[0] for k, v in parse_qs(query).items()}

        try:
            if path in ROUTED:
                return await self._routed(scope, receive, send, path, method, query, q, hdrs)
            if method == "GET" and path in MERGE_GET:
                return await self._merged(scope, receive, send, path, method, query, b"", None)
            if path == "/api/admin/resources" and q.get("node") and q["node"] != NODE_NAME:
                return await self._to_peer_named(scope, receive, send, q["node"], path, method, query, hdrs)
            if path in CRAWL_PATHS and not any(getattr(a, "crawler", None) for a in self.local_accounts()):
                await refresh_all()
                peer = next((p for p in PEERS if (p.info or {}).get("crawler")), None)
                if peer:
                    return await self._to_peer(scope, receive, send, peer, path, method, query, hdrs, auth=True)
        except Exception as e:
            logger.exception("кластер: ошибка маршрутизации %s: %s", path, e)
            return await _json_error(send, 502, f"Ошибка связи между сервисами: {type(e).__name__}: {str(e)[:150]}")
        return await self.app(scope, receive, send)

    # --- локальный вызов приложения с перехватом ответа ---------------------
    async def _local(self, scope, body: bytes):
        status, headers, chunks = 200, [], []

        async def snd(msg):
            nonlocal status, headers
            if msg["type"] == "http.response.start":
                status, headers = msg["status"], msg.get("headers", [])
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))
        await self.app(scope, _replay(body), snd)
        return status, headers, b"".join(chunks)

    def _auth_error(self, hdrs):
        """None — админ; иначе (status, detail, headers)."""
        if not self.check_auth:
            return None
        try:
            self.check_auth(hdrs.get("authorization"))
        except Exception as e:                    # HTTPException
            return (getattr(e, "status_code", 401), str(getattr(e, "detail", e)), dict(getattr(e, "headers", None) or {}))
        return None

    async def _to_peer(self, scope, receive, send, peer, path, method, query, hdrs, auth=False, body: bytes | None = None):
        if auth:
            err = self._auth_error(hdrs)
            if err:
                return await _json_error(send, *err)
        if body is None:
            body = await _read_body(receive) if method not in ("GET", "HEAD") else b""
        try:
            st, ct, cc, data = await forward(peer, method, path, query, body, hdrs.get("content-type"))
        except Exception as e:
            peer.error = f"{type(e).__name__}: {str(e)[:120]}"       # сразу показываем воркер как недоступный
            return await _json_error(send, 502, f"Сервис «{peer.name}» недоступен: {type(e).__name__}: {str(e)[:120]}")
        await _respond(send, st, data, ct, {"cache-control": cc})

    async def _to_peer_named(self, scope, receive, send, name, path, method, query, hdrs):
        peer = peer_by_name(name)
        if not peer:
            return await _json_error(send, 404, f"Сервис «{name}» не найден")
        await self._to_peer(scope, receive, send, peer, path, method, query, hdrs, auth=True)

    # --- команда по аккаунту ---------------------------------------------
    async def _routed(self, scope, receive, send, path, method, query, q, hdrs):
        body = await _read_body(receive) if method not in ("GET", "HEAD") else b""
        number = q.get("account")
        if number is None and body:
            try:
                number = json.loads(body).get("account")
            except Exception:
                number = None
        try:
            number = int(number)
        except (TypeError, ValueError):
            number = None

        if path == "/api/admin/proxies/check" and number in (0, None):
            return await self._merged(scope, receive, send, path, method, query, body, hdrs.get("content-type"))

        peer = await owner(number) if number else None
        if peer is None:                         # аккаунт локальный (или неизвестен — локальный обработчик ответит 404)
            return await self.app(scope, _replay(body), send)
        await self._to_peer(scope, receive, send, peer, path, method, query, hdrs, auth=True, body=body)

    # --- склейка списков ------------------------------------------------------
    async def _merged(self, scope, receive, send, path, method, query, body, content_type):
        status, headers, data = await self._local(scope, body)
        if status != 200:
            out = [(k, v) for k, v in headers]
            await send({"type": "http.response.start", "status": status, "headers": out})
            return await send({"type": "http.response.body", "body": data})
        try:
            doc = json.loads(data)
        except Exception:
            return await _respond(send, 200, data)
        for a in doc.get("accounts", []) or []:
            if isinstance(a, dict):
                a.setdefault("node", NODE_NAME)

        async def one(peer):
            try:
                st, _ct, _cc, raw = await forward(peer, method, path, query, body or None, content_type)
                if st != 200:
                    return peer, None, f"HTTP {st}"
                return peer, json.loads(raw), None
            except Exception as e:
                peer.error = f"{type(e).__name__}: {str(e)[:100]}"
                return peer, None, peer.error

        errors = []
        for peer, pdoc, err in await asyncio.gather(*(one(p) for p in PEERS)):
            if err:
                errors.append({"node": peer.name, "error": err})
                continue
            for a in pdoc.get("accounts", []) or []:
                if isinstance(a, dict):
                    a["node"] = peer.name
                    doc.setdefault("accounts", []).append(a)
            if path == "/api/admin/withdrawals" and not doc.get("running") and pdoc.get("running"):
                doc["running"] = pdoc["running"]        # вывод идёт на воркере
        if "accounts" in doc:
            doc["accounts"].sort(key=lambda a: a.get("account") or 0 if isinstance(a, dict) else 0)
        if errors:
            doc["cluster_errors"] = errors
        await _respond(send, 200, json.dumps(doc, ensure_ascii=False, default=str).encode())
