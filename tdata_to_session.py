"""
tdata_to_session.py — превращает папку tdata (Telegram Desktop) в строку сессии Telethon,
которую можно вставить в TELEGRAM_SESSION_N (Render -> Environment).

Запускать у себя на компьютере, НЕ на сервере. Нужен Python 3.11 или 3.12 (на 3.13 opentele не работает):
    pip install opentele telethon==1.40.0

Примеры:
    python tdata_to_session.py "C:\\accounts\\germany\\tdata"
    python tdata_to_session.py germany.zip --2fa МойОблачныйПароль
    python tdata_to_session.py ./tdata --proxy socks5://user:pass@1.2.3.4:1080

По умолчанию создаётся НОВАЯ авторизация (в «Устройствах» аккаунта появится ещё одна сессия), а исходная
tdata остаётся рабочей и не конфликтует с сервером. Ключ --use-current берёт ключ из tdata как есть —
тогда tdata и сервер делят один ключ, и после входа на сервере tdata использовать нельзя.

Результат — одна длинная строка. Никому её не показывайте: это полный доступ к аккаунту.
"""
import argparse
import asyncio
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlparse


def find_tdata(src: str, tmp: str) -> str:
    p = Path(src)
    if p.is_file() and p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as z:
            z.extractall(tmp)
        p = Path(tmp)
    if not p.exists():
        sys.exit(f"Не найдено: {src}")
    hit = next((k.parent for k in p.rglob("key_data*")), None)
    if hit:
        return str(hit)
    t = next(p.rglob("tdata"), None)
    if t:
        return str(t)
    sys.exit("В указанном пути нет tdata (ищу файл key_data*).")


def parse_proxy(url: str | None):
    if not url:
        return None
    u = urlparse(url)
    if not u.hostname or not u.port:
        sys.exit("Прокси в формате socks5://логин:пароль@хост:порт")
    scheme = {"socks5": "socks5", "socks4": "socks4", "http": "http", "https": "http"}.get(u.scheme, "socks5")
    return (scheme, u.hostname, u.port, True, u.username, u.password)


async def run(a):
    from opentele.td import TDesktop
    from opentele.api import CreateNewSession, UseCurrentSession
    from telethon.sessions import StringSession

    tmp = tempfile.mkdtemp()
    try:
        td = TDesktop(find_tdata(a.path, tmp), passcode=a.passcode)
        if not td.isLoaded():
            sys.exit("tdata не загрузилась: неверная папка или в Telegram Desktop стоит локальный код-пароль (--passcode).")
        flag = UseCurrentSession if a.use_current else CreateNewSession
        client = await td.ToTelethon(session=StringSession(), flag=flag, password=a.twofa, proxy=parse_proxy(a.proxy))
        await client.connect()
        if not await client.is_user_authorized():
            sys.exit("Сессия не авторизована: аккаунт разлогинен или заблокирован.")
        me = await client.get_me()
        session = client.session.save()
        await client.disconnect()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"\nАккаунт: {me.first_name or ''} {me.last_name or ''} @{me.username or '-'}  id={me.id}  тел.={me.phone or '-'}")
    print("\nСтрока сессии (вставьте в TELEGRAM_SESSION_N на воркере):\n")
    print(session)
    print()


def main():
    ap = argparse.ArgumentParser(description="tdata -> строка сессии Telethon")
    ap.add_argument("path", help="папка tdata (или папка выше неё, или .zip)")
    ap.add_argument("--2fa", dest="twofa", help="облачный пароль Telegram (если включён) — нужен для новой авторизации")
    ap.add_argument("--passcode", help="локальный код-пароль Telegram Desktop (если стоял)")
    ap.add_argument("--proxy", help="socks5://логин:пароль@хост:порт — если Telegram с вашего IP недоступен")
    ap.add_argument("--use-current", action="store_true", help="взять ключ из tdata без новой авторизации")
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
