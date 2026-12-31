"""Presentation-only helpers for Telegram log cards (no network or database)."""
import html
import re
from html.parser import HTMLParser


def escape(value):
    return html.escape(str(value if value is not None else ""), quote=False)


def event_card(title, body, icon="ℹ️", footer=""):
    """title/footer are escaped here; body is trusted, already-escaped project HTML."""
    parts = [f"{icon} <b>{escape(title)}</b>"]
    if body.strip():
        tag = "blockquote expandable" if len(plain_text(body)) > 650 else "blockquote"
        parts.append(f"<{tag}>{body.strip()}</blockquote>")
    if footer:
        parts.append(footer)
    return "\n\n".join(parts)


def account_footer(a, state, number=None, day=None):
    """Small identity footer; phone and 2FA remain on the account page."""
    identity = []
    if a.get("username"):
        identity.append("@" + escape(a["username"]))
    identity.append(f"ID <code>{escape(a.get('tg_id') or '—')}</code>")
    if number is not None:
        state += f" · бот №{number}"
    elif day:
        state += f" · день {day}"
    issues = []
    if a.get("spam_status") == "limited":
        issues.append("спамблок")
    if a.get("proxy_on") and a.get("proxy_status") == "dead":
        issues.append("прокси недоступен")
    lines = [" · ".join(identity), f"<i>{escape(state)}</i>"]
    if issues:
        lines.append("⚠️ " + escape(" · ".join(issues)))
    return "\n".join(lines)


def digest(entries, compact=False):
    """entries contain presentation data, never session credentials."""
    if not entries:
        return "Аккаунтов пока нет."
    bad = [e for e in entries if e["issues"]]
    good = [e for e in entries if not e["issues"]]
    head = f"Всего <b>{len(entries)}</b> · требуют внимания <b>{len(bad)}</b>"
    sections = [head]

    def row(e, metrics=True):
        lines = [f"<b>{escape(e['name'])}</b> · {escape(e['state'])}"]
        if e["issues"]:
            lines.append(escape(" · ".join(e["issues"])))
        if metrics:
            lines.append(f"Сессии {e['done']}/{e['total']} · комментарии {e['comments']} · ошибки {e['failed']}")
        return "\n".join(lines)

    if bad:
        sections.append("⚠️ <b>Требуют внимания</b>\n<blockquote>" +
                        "\n\n".join(row(e, not compact) for e in bad) + "</blockquote>")
    elif compact:
        sections.append("✅ Проблем не обнаружено.")
    if good and not compact:
        sections.append("📋 <b>Остальные аккаунты</b>\n<blockquote expandable>" +
                        "\n\n".join(row(e) for e in good) + "</blockquote>")
    return "\n\n".join(sections)


class _HTMLTokens(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.tokens = []

    def handle_starttag(self, tag, attrs):
        self.tokens.append(("open", tag, self.get_starttag_text()))

    def handle_endtag(self, tag):
        self.tokens.append(("close", tag, f"</{tag}>"))

    def handle_data(self, data):
        self.tokens.append(("text", "", data))

    def handle_entityref(self, name):
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(html.unescape(f"&#{name};"))


def plain_text(markup):
    parser = _HTMLTokens()
    parser.feed(markup)
    parser.close()
    return "".join(value for kind, _, value in parser.tokens if kind == "text")


def html_chunks(markup, limit=3900):
    """Split on text boundaries, close/reopen markup and count UTF-16 units.

    Telegram limits text after parsing entities. Counting raw markup or cutting
    raw lines can break block quotes, escaped characters and emoji entities.
    """
    if limit < 2:
        raise ValueError("limit must allow a UTF-16 surrogate pair")
    parser = _HTMLTokens()
    parser.feed(markup or "")
    parser.close()
    stack, parts = [], []
    size = 0
    for kind, tag, value in parser.tokens:
        if kind == "open":
            stack.append((tag, value))
            parts.append(value)
        elif kind == "close":
            if not stack or stack[-1][0] != tag:
                raise ValueError(f"Unbalanced Telegram HTML: {tag}")
            stack.pop()
            parts.append(value)
        else:
            # Prefer a line/word boundary; hard-wrap only an oversized word.
            for word in re.findall(r"\s+|\S+", value):
                units = len(word.encode("utf-16-le")) // 2
                if size and size + units > limit:
                    yield "".join(parts) + "".join(f"</{t}>" for t, _ in reversed(stack))
                    parts = [opening for _, opening in stack]
                    size = 0
                for char in word:
                    units = len(char.encode("utf-16-le")) // 2
                    if size + units > limit:
                        yield "".join(parts) + "".join(f"</{t}>" for t, _ in reversed(stack))
                        parts = [opening for _, opening in stack]
                        size = 0
                    parts.append(escape(char))
                    size += units
    if stack:
        raise ValueError("Unclosed Telegram HTML")
    if size:
        yield "".join(parts)
