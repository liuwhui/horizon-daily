"""Render the Chinese digest for Telegram without exposing bot credentials."""

import argparse
import html
import json
import os
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import markdown
from bs4 import BeautifulSoup, Comment, NavigableString


def render(node):
    if isinstance(node, Comment):
        return ""
    if isinstance(node, NavigableString):
        return html.escape(re.sub(r"\s+", " ", str(node)))
    name = node.name
    if name in {"script", "style", "iframe"}:
        return ""
    body = "".join(render(child) for child in node.children)
    if name == "a":
        url = node.get("href", "")
        if urlsplit(url).scheme in {"https", "http"}:
            return f'<a href="{html.escape(url, quote=True)}">{body}</a>'
        return body
    if name in {"strong", "b", "h1", "h2", "h3", "h4", "summary"}:
        body = f"<b>{body.strip()}</b>" if body.strip() else ""
    elif name in {"em", "i"}:
        body = f"<i>{body}</i>"
    elif name == "code":
        body = f"<code>{html.escape(node.get_text())}</code>"
    elif name == "img":
        body = html.escape(node.get("alt", ""))
    elif name == "li":
        prefix = "• "
        if node.parent.name == "ol":
            prefix = f"{list(node.parent.find_all('li', recursive=False)).index(node) + 1}. "
        return prefix + body.strip() + "\n"
    elif name == "br":
        return "\n"
    elif name == "hr":
        return "\n\n"
    if name in {"p", "h1", "h2", "h3", "h4", "ul", "ol", "details", "summary", "blockquote", "pre"}:
        return "\n" + body.strip() + "\n\n"
    return body


class HtmlChunks(HTMLParser):
    """Split rendered text while closing and reopening inline formatting."""

    def __init__(self, limit=3500):
        super().__init__(convert_charrefs=True)
        self.limit = limit
        self.stack = []
        self.buffer = []
        self.units = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        opening = "<" + tag + "".join(f' {k}="{html.escape(v, quote=True)}"' for k, v in attrs) + ">"
        self.buffer.append(opening)
        self.stack.append((tag, opening))

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1][0] == tag
        self.buffer.append(f"</{tag}>")
        self.stack.pop()

    def flush(self):
        if self.units:
            self.parts.append("".join(self.buffer) + "".join(f"</{tag}>" for tag, _ in reversed(self.stack)))
        self.buffer = [opening for _, opening in self.stack]
        self.units = 0

    def handle_data(self, data):
        while data:
            capacity = self.limit - self.units
            end = 0
            used = 0
            for char in data:
                size = 1 + (ord(char) > 65535)
                if used + size > capacity:
                    break
                used += size
                end += 1
            if not end:
                self.flush()
                continue
            if end < len(data):
                for sep in ("\n\n", "\n", "。", " "):
                    pos = data.rfind(sep, end // 2, end)
                    if pos >= 0:
                        end = pos + len(sep)
                        break
            piece = data[:end]
            self.buffer.append(html.escape(piece))
            self.units += len(piece.encode("utf-16-le")) // 2
            data = data[end:]
            if data:
                self.flush()


def format_messages(text):
    # Keep the overview and each news item together whenever they fit.
    text = re.sub(r"(?m)(\S[^\n]*)\n(?=\d+\. )", r"\1\n\n", text)
    sections = re.split(r"(?m)(?=^### )", text.strip())
    carry = ""
    messages = []
    for section in sections:
        section = carry + section
        trailing = re.search(r"(?m)^## [^\n]+(?:\s|<a\s+id=[^>]*></a>)*\Z", section)
        carry = trailing.group() + "\n\n" if trailing else ""
        if trailing:
            section = section[:trailing.start()]
        soup = BeautifulSoup(markdown.markdown(section, extensions=["tables", "fenced_code"]), "html.parser")
        rendered = "".join(render(child) for child in soup.children)
        rendered = re.sub(r"[ \t]*\n[ \t]*", "\n", rendered)
        rendered = re.sub(r"\n{3,}", "\n\n", rendered).strip()
        if not rendered:
            continue
        splitter = HtmlChunks()
        splitter.feed(rendered)
        splitter.close()
        splitter.flush()
        messages.extend(splitter.parts)
    if carry.strip():
        messages.append(html.escape(carry.strip().lstrip("# ")))
    return [f"<b>Horizon 中文日报 · {i}/{len(messages)}</b>\n\n{part}"
            for i, part in enumerate(messages, 1)]


def send_messages(messages, token, chat):
    for index, message in enumerate(messages, 1):
        payload = {"chat_id": chat, "text": message, "parse_mode": "HTML",
                   "link_preview_options": {"is_disabled": True}}
        for attempt in range(3):
            try:
                request = Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                  data=json.dumps(payload).encode(),
                                  headers={"Content-Type": "application/json"})
                with urlopen(request, timeout=30) as response:
                    if not json.load(response).get("ok"):
                        raise SystemExit(f"Telegram rejected message {index}.")
                break
            except HTTPError as error:
                if error.code == 429 and attempt < 2:
                    try:
                        delay = int(json.load(error)["parameters"]["retry_after"])
                    except Exception:
                        delay = 10
                    time.sleep(delay + 1)
                    continue
                raise SystemExit(f"Telegram HTTP {error.code} on message {index}.") from None
            except Exception:
                raise SystemExit(f"Telegram request failed on message {index}.") from None
        time.sleep(1.2)
    print(f"Sent {len(messages)} formatted Chinese digest messages.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", type=Path, help="Render a Markdown file without sending")
    parser.add_argument("--output", type=Path, help="Save preview HTML locally")
    args = parser.parse_args()
    if args.preview:
        messages = format_messages(args.preview.read_text(encoding="utf-8"))
        if args.output:
            body = "".join(f'<article>{message}</article>' for message in messages)
            args.output.write_text('<meta charset="utf-8"><title>Telegram 排版预览</title>'
                                  '<style>body{background:#e5edf2;font:16px/1.7 sans-serif;max-width:680px;margin:32px auto}'
                                  'article{white-space:pre-wrap;background:white;border-radius:14px;padding:24px;margin:20px}'
                                  'a{color:#1682b4;text-decoration:none}</style>' + body, encoding="utf-8")
        print(f"Preview only: {len(messages)} messages. Nothing sent.")
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("::warning::Telegram secrets incomplete. Skipping delivery.")
        return
    if not re.fullmatch(r"[1-9][0-9]*", chat):
        raise SystemExit("Expected a positive private chat ID.")
    marker = Path(os.environ["RUNNER_TEMP"]) / "digest-start"
    reports = [p for p in Path("data/summaries").glob("horizon-*-zh.md")
               if p.stat().st_mtime_ns >= marker.stat().st_mtime_ns]
    if len(reports) != 1:
        raise SystemExit("Expected one new Chinese digest. Nothing sent.")
    messages = format_messages(reports[0].read_text(encoding="utf-8"))
    if not messages:
        raise SystemExit("Empty digest. Nothing sent.")
    send_messages(messages, token, chat)


if __name__ == "__main__":
    main()
