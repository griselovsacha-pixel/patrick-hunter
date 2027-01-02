import asyncio
import ast
import html
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import log_layout
import premium_emoji
import center_notify


class LogLayoutTests(unittest.TestCase):
    def test_escaped_title_and_compact_identity(self):
        footer = log_layout.account_footer(dict(username='demo', tg_id=123,
            phone='SECRET_PHONE', has_2fa=True, spam_status='free'), 'в воронке', number=101)
        card = log_layout.event_card('A < B & C', '<b>Запущен</b>', '▶️', footer)
        self.assertIn('A &lt; B &amp; C', card)
        self.assertIn('\n\n<blockquote>', card)
        self.assertIn('бот №101', card)
        self.assertNotIn('SECRET_PHONE', card)
        self.assertNotIn('2FA', card)

    def test_long_event_collapses_details(self):
        self.assertIn('<blockquote expandable>', log_layout.event_card('Тест', 'x' * 651))

    def test_digest_prioritizes_problems(self):
        base = dict(state='в воронке', done=1, total=2, comments=0, failed=0)
        rows = [dict(base, name='Healthy < &', issues=[]),
                dict(base, name='Needs attention', issues=['спамблок'])]
        result = log_layout.digest(rows)
        self.assertLess(result.index('Needs attention'), result.index('Healthy'))
        self.assertIn('Healthy &lt; &amp;', result)
        self.assertIn('Сессии 1/2', result)
        self.assertIn('<blockquote expandable>', result)
        compact = log_layout.digest(rows, compact=True)
        self.assertNotIn('Healthy', compact)
        self.assertNotIn('Сессии', compact)

    def test_empty_and_healthy_digest(self):
        self.assertEqual(log_layout.digest([]), 'Аккаунтов пока нет.')
        self.assertIn('Проблем не обнаружено', log_layout.digest([
            dict(name='A', state='готов', issues=[])], compact=True))

    def test_chunk_preserves_nested_html_entities_and_astral_characters(self):
        text = '<blockquote expandable><b>Заголовок</b>\n' + ('😀 &lt; &amp; слова\n' * 900) + '</blockquote>'
        chunks = list(log_layout.html_chunks(text))
        self.assertGreater(len(chunks), 1)
        self.assertEqual(''.join(map(log_layout.plain_text, chunks)), log_layout.plain_text(text))
        for chunk in chunks:
            # Reparse each part independently; stack must balance on its own.
            self.assertEqual(list(log_layout.html_chunks(chunk)), [chunk])
            self.assertLessEqual(len(log_layout.plain_text(chunk).encode('utf-16-le')) // 2, 3900)

    def test_oversized_word_and_link(self):
        text = '<a href="https://example.com/?a=1&amp;b=2">' + '😀' * 5000 + '</a>'
        chunks = list(log_layout.html_chunks(text))
        self.assertEqual(len(chunks), 3)
        self.assertTrue(all(c.startswith('<a href=') and c.endswith('</a>') for c in chunks))
        self.assertEqual(''.join(map(log_layout.plain_text, chunks)), '😀' * 5000)

    def test_empty_and_invalid_markup(self):
        self.assertEqual(list(log_layout.html_chunks('')), [])
        with self.assertRaises(ValueError):
            list(log_layout.html_chunks('<b>unclosed'))

    def test_notifier_falls_back_for_malformed_markup(self):
        chunks = list(center_notify._chunks('<b>Незакрытый тег &amp; текст'))
        self.assertEqual(chunks, ['Незакрытый тег &amp; текст'])

    def test_premium_conversion_preserves_code_and_is_idempotent(self):
        text = 'ℹ️ ▶️ 💬 🎉 🔔 🔒 🔄 <code>▶️</code>'
        converted = premium_emoji.html(text)
        self.assertEqual(converted.count('<tg-emoji'), 7)
        self.assertIn('<code>▶️</code>', converted)
        self.assertEqual(premium_emoji.html(converted), converted)

    def test_premium_offsets_use_utf16(self):
        entities = premium_emoji.entities('😀 ℹ️ текст')
        self.assertEqual(len(entities), 1)
        self.assertEqual((entities[0].offset, entities[0].length), (3, 2))


class CenterIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_center_event_and_daily_report_without_live_services(self):
        # Load only presentation functions, avoiding application startup/imports.
        module = ast.parse(Path('accounts_center.py').read_text())
        wanted = {'event', 'summary_text', 'acc_card'}
        subset = ast.Module(body=[n for n in module.body if getattr(n, 'name', '') in wanted], type_ignores=[])
        row = dict(id=1, label='Demo < &', first_name='Demo', username='demo', tg_id=123,
                   status='working', proxy_on=False, proxy_status=None, spam_status='limited', wstate={})
        sent = []
        class Pool:
            async def fetchrow(self, *args): return row
            async def fetch(self, query):
                if 'center_accounts' in query: return [row]
                if 'center_tasks' in query: return [dict(account_id=1, kind='session', status='done')]
                return []
        async def cfg(): return dict(enabled=True)
        ns = dict(LITE='*', log_layout=log_layout, esc=log_layout.escape, pool=Pool(), notify_cfg=cfg,
                  notifier=SimpleNamespace(send=lambda text, **kwargs: sent.append((text, kwargs))),
                  LV={'ok': '✅'}, STATUS_RU={'working': 'в воронке'}, time=time,
                  bot_no=lambda a: 101, day_index=lambda a: 1,
                  logger=SimpleNamespace(info=lambda *a: None, warning=lambda *a: self.fail(str(a))))
        exec(compile(subset, 'accounts_center.py', 'exec'), ns)
        await ns['event'](1, 'Запущен.', 'ok', key='start', ttl=120)
        self.assertEqual(len(sent), 1)
        self.assertIn('✅ <b>Demo &lt; &amp;</b>\n\n<blockquote>Запущен.</blockquote>', sent[0][0])
        self.assertEqual(sent[0][1], dict(key='1:start', ttl=120, silent=True))
        report = await ns['summary_text']()
        self.assertIn('Сессии 1/1', report)
        self.assertIn('спамблок', report)
        self.assertEqual(list(log_layout.html_chunks(report)), [report])


if __name__ == '__main__':
    unittest.main()
