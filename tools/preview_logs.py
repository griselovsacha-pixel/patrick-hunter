"""Generate a local layout preview using the same formatters as Telegram logs."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from log_layout import account_footer, digest, event_card


def build():
    account = dict(username='demo_account', tg_id=100000001, spam_status='limited', proxy_on=False)
    footer = account_footer(account, 'в воронке', number=101)
    manual = event_card('Dragon | hunter',
        '<b>Требуется ручная проверка</b>\n\n'
        'Откройте @SpamBot в этом аккаунте и пройдите проверку.\n\n'
        'Затем нажмите «Продолжить» в карточке аккаунта.\n'
        'Автопроверка: примерно раз в 25 минут.', '🚨', footer)
    account['spam_status'] = 'free'
    start = event_card('Demo | hunter', '<b>Запущен</b>\nАккаунт №104 подключён к боту.\nОбычный прогрев включён.',
                       '▶️', account_footer(account, 'в воронке', number=104))
    system = event_card('Центр аккаунтов', '<b>Запущен</b>\nАккаунтов: 5\nПроверка состояния: каждые 10 мин.', '✅')
    base = dict(state='в воронке', done=1, total=1, comments=0, failed=0, issues=[])
    entries = [dict(base, name='Dragon | hunter', done=0, issues=['спамблок']),
               dict(base, name='Demo | hunter'), dict(base, name='Аккаунт 1'), dict(base, name='Аккаунт 2'),
               dict(base, name='Alexander', state='сессия недействительна', done=0, issues=['сессия недействительна', 'спамблок'])]
    report = '📊 <b>Итоги дня</b>\n\n' + digest(entries)
    cards = [manual, system, start, report]
    bubbles = ''.join('<article>' + c.replace('\n', '<br>') + '<small>23:39</small></article>' for c in cards)
    page = '''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Предпросмотр логов</title><style>
:root{color-scheme:dark;--bg:#101d27;--card:#21313f;--text:#eef3f8;--muted:#91a2b2;--quote:#192b3a;--line:#7db9e6}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.45 system-ui,sans-serif}
header,main{max-width:420px;margin:auto;padding:20px 14px}header{padding-bottom:8px}
h1{font-size:20px;margin:0 0 6px}p{color:var(--muted);font-size:13px;margin:0}
article{background:var(--card);border-radius:15px 15px 15px 4px;padding:15px 14px 7px;margin:0 0 13px;overflow-wrap:anywhere}
blockquote{margin:0;background:var(--quote);padding:10px 12px;border-left:3px solid var(--line);border-radius:4px 9px 9px 4px}
blockquote b{font-weight:650}code{font:14px ui-monospace,monospace;color:var(--line)}
i{color:var(--muted);font-style:normal;font-size:14px}small{display:block;color:var(--muted);text-align:right;font-size:11px;margin-top:9px}
button{border:1px solid var(--line);color:var(--text);background:transparent;padding:7px 10px;border-radius:8px;margin-top:12px;cursor:pointer}
body.light{--bg:#e4edf3;--card:#fff;--text:#172735;--muted:#5c7183;--quote:#eff6fb;--line:#3686b7;color-scheme:light}
@media(min-width:700px){main{padding-top:15px}}
</style><header><h1>Логи аккаунтов</h1><p>Предпросмотр структуры на демонстрационных данных. Анимации и сворачивание цитат проверяются в Telegram.</p>
<button onclick="document.body.classList.toggle('light')">Сменить тему</button></header><main>'''+bubbles+'''</main></html>'''
    target = ROOT / 'docs' / 'log-preview.html'
    target.parent.mkdir(exist_ok=True)
    target.write_text(page, encoding='utf-8')
    print(target)


if __name__ == '__main__':
    build()
