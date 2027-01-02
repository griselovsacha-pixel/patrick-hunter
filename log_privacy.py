"""Шифрование журнала app_logs «на диске»: в Supabase лежит шифротекст, а панель и сервер читают его как раньше.

Ничего не скрывается и не маскируется: полный текст message/error/metadata сохраняется и показывается в админке
без изменений. Защита — от тех, у кого есть доступ только к самой БД (дамп, бэкап, чужой доступ в Supabase Studio,
утечка строки подключения без ключей сервиса): они видят лишь служебные поля (id, account_id, level, event_type,
время) и зашифрованный блок.

Шифр: AES-256-GCM, случайный nonce на запись, данные перед шифрованием сжимаются (журнал не «пухнет»).
В контекст (AAD) входят версия, таблица, id ключа, account_id, level, event_type — подмена полей ломает расшифровку.

Ключи (по приоритету):
  1. PH_LOG_KEYS — JSON {"v1": "<base64 32 байта>", ...}, PH_LOG_ACTIVE — какой ключ пишет (по умолчанию v1).
     Сгенерировать: python tools/new_log_key.py. Один набор на ВСЕХ сервисах кластера.
  2. Без PH_LOG_KEYS ключ выводится из SUPABASE_SERVICE_ROLE_KEY (он и так одинаковый на всех сервисах) —
     работает сразу, без настройки. Защищает от утечки одной БД, но не от утечки самого сервисного ключа.
  3. Нет ни того ни другого — запись открытым текстом и предупреждение в лог (сервис при этом запускается).
Старые записи (открытым текстом) читаются как есть. Ключ из п.2 всегда остаётся в связке для чтения, поэтому
переход на PH_LOG_KEYS позже не ломает уже записанное.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import zlib
from functools import lru_cache
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

MARK = "[PH sealed v2]"
FIELDS = ("message", "error", "metadata")
DERIVED = "dk"


def https_base(url):
    """SUPABASE_URL обязан быть чистым HTTPS-адресом (без логина, параметров и перенаправлений)."""
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or "\\" in url or any(c.isspace() for c in url)):
        raise ValueError("SUPABASE_URL должен быть HTTPS-адресом проекта без параметров")
    return url.rstrip("/")


@lru_cache(maxsize=1)
def keys():
    """-> (активный id ключа или None, {id: AESGCM}). None — шифрование недоступно, пишем как есть."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except Exception:
        logger.warning("Шифрование журнала выключено: не установлен пакет cryptography")
        return None, {}
    ring, active = {}, None
    raw_env = (os.environ.get("PH_LOG_KEYS") or "").strip()
    if raw_env:
        try:
            raw = json.loads(raw_env)
            if not isinstance(raw, dict) or not raw:
                raise ValueError
            for name, enc in raw.items():
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", str(name)):
                    raise ValueError
                key = base64.b64decode(enc, validate=True)
                if len(key) != 32:
                    raise ValueError
                ring[name] = AESGCM(key)
            active = os.environ.get("PH_LOG_ACTIVE", "v1" if "v1" in ring else next(iter(ring)))
            if active not in ring:
                raise ValueError
        except (TypeError, ValueError):
            logger.error("PH_LOG_KEYS/PH_LOG_ACTIVE заданы неверно (ожидается JSON {имя: base64 на 32 байта}) — "
                         "использую ключ, выведенный из SUPABASE_SERVICE_ROLE_KEY")
            ring, active = {}, None
    seed = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    if seed:
        derived = hmac.new(seed.encode(), b"ph-app-logs-v2", hashlib.sha256).digest()
        ring.setdefault(DERIVED, AESGCM(derived))
        if active is None:
            active = DERIVED
            logger.info("Журнал шифруется ключом из SUPABASE_SERVICE_ROLE_KEY. Для отдельного ключа задайте PH_LOG_KEYS "
                        "(python tools/new_log_key.py).")
    if active is None:
        logger.warning("Шифрование журнала выключено: нет ни PH_LOG_KEYS, ни SUPABASE_SERVICE_ROLE_KEY — логи пишутся открытым текстом")
    return active, ring


def _context(row, kid):
    return json.dumps(["app_logs", 2, kid, str(row.get("account_id")), row.get("level"), row.get("event_type")],
                      separators=(",", ":")).encode()


def seal(row):
    """Строка app_logs для записи: message/error/metadata уходят в зашифрованный блок. Нет ключа — строка как есть."""
    kid, ring = keys()
    if not kid:
        return row
    data = json.dumps({k: row.get(k) for k in FIELDS}, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"), default=str).encode()
    nonce = os.urandom(12)
    blob = nonce + ring[kid].encrypt(nonce, zlib.compress(data, 6), _context(row, kid))
    return dict(row, message=MARK, error=None,
                metadata={"ph_sealed": 2, "kid": kid, "blob": base64.b64encode(blob).decode("ascii")})


def is_sealed(row):
    meta = row.get("metadata")
    return row.get("message") == MARK and isinstance(meta, dict) and meta.get("ph_sealed") == 2


def display(row):
    """Строка app_logs для показа: шифротекст расшифровывается, старые открытые записи остаются как есть."""
    if not is_sealed(row):
        return row
    meta = row["metadata"]
    try:
        kid = meta["kid"]
        blob = base64.b64decode(meta["blob"], validate=True)
        if len(blob) < 28:
            raise ValueError
        raw = zlib.decompress(keys()[1][kid].decrypt(blob[:12], blob[12:], _context(row, kid)))
        data = json.loads(raw)
        return dict(row, message=data.get("message"), error=data.get("error"), metadata=data.get("metadata") or {})
    except Exception:
        return dict(row, message="[запись зашифрована, ключ не подходит — проверьте PH_LOG_KEYS / SUPABASE_SERVICE_ROLE_KEY]",
                    error=None, metadata={})
