# Кластер: несколько Render-сервисов + одна админка

Панель (`NODE_ROLE` не задан) — основной сервис, отдаёт /admin. Воркер (`NODE_ROLE=worker`) — доп. сервис со своими аккаунтами.

## Переменные воркера
Все те же, что у панели (SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, TELEGRAM_API_ID/HASH, ...), плюс:
- NODE_ROLE=worker
- NODE_NAME=eu2 (любое короткое имя)
- NODE_REGION=frankfurt (только подпись)
- CLUSTER_TOKEN=<длинная случайная строка, одинаковая на всех сервисах>
- MAX_ACCOUNTS=10
- TELEGRAM_SESSION_6, TELEGRAM_SESSION_7, ... (номера НЕ должны совпадать с панелью)
- ACCOUNT_6_PROXY и т.д. — по номеру слота (по желанию)

## Переменные панели (добавить)
- CLUSTER_TOKEN=<та же строка>
- CLUSTER_PEERS=eu2=https://адрес-воркера.onrender.com   (несколько через запятую)
- NODE_NAME=main (по умолчанию уже main)

## Один раз в Supabase (если нет DATABASE_URL)
alter table resource_samples add column if not exists node text;

Без CLUSTER_TOKEN / CLUSTER_PEERS проект работает как раньше.
ВАЖНО: если в репозитории лежит updates/*.zip — удалите его, иначе GitHub Action распакует старый код поверх.

## Логи через бота (вместо группы)
Аккаунты больше не вступают в группу. Добавьте на ОБА сервиса:
- LOG_BOT_TOKEN=<токен бота логов из @BotFather>  (у бота нажать /start)
- LOG_BOT_CHAT_ID=<ваш Telegram ID>
Ошибки приходят сразу, остальное — сводкой раз в LOG_DIGEST_HOURS (по умолчанию 5) часов.

## Сессия из tdata
/admin (того сервиса, где аккаунт будет жить) -> «Сессия» -> «Из tdata»: загрузить zip с папкой tdata, получить строку для TELEGRAM_SESSION_N.

## Проверка, что воркер запущен новой версией
https://<воркер>/health должен содержать "node":"eu2","role":"worker". Без этих полей работает старый код.
