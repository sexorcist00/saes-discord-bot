"""
Общие кирпичики Components V2 (LayoutView) для запросника.

В сообщении с Components V2 нельзя использовать content/embeds — весь текст
живёт в TextDisplay внутри Container. Поэтому для простых ответов есть notice(),
а для экранов — panel().
"""

from __future__ import annotations

from typing import Iterable, Optional, Union

import discord

# Цвета полосы контейнера
COLOR_INFO = discord.Colour.blurple()
COLOR_PENDING = discord.Colour.gold()
COLOR_OK = discord.Colour.green()
COLOR_ERROR = discord.Colour.red()
COLOR_SETTINGS = discord.Colour.dark_teal()

# Лимит Discord на суммарный текст всех TextDisplay в сообщении
MAX_TEXT_TOTAL = 4000
NO_MENTIONS = discord.AllowedMentions.none()

Block = Union[str, discord.ui.Item]


def clip(text: Optional[str], limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def esc(text: Optional[str]) -> str:
    """Экранировать markdown во вводе игрока (ник, текст заявки)."""
    return discord.utils.escape_markdown(text or "", as_needed=False)


def text(content: str) -> discord.ui.TextDisplay:
    return discord.ui.TextDisplay(clip(content, MAX_TEXT_TOTAL))


def sep(large: bool = False, visible: bool = True) -> discord.ui.Separator:
    spacing = discord.SeparatorSpacing.large if large else discord.SeparatorSpacing.small
    return discord.ui.Separator(visible=visible, spacing=spacing)


def row(*items: discord.ui.Item) -> discord.ui.ActionRow:
    return discord.ui.ActionRow(*items)


def container(*blocks: Block, color: Optional[discord.Colour] = None) -> discord.ui.Container:
    """Контейнер из блоков: строки превращаются в TextDisplay."""
    items = [text(b) if isinstance(b, str) else b for b in blocks if b is not None and b != ""]
    return discord.ui.Container(*items, accent_colour=color)


def panel(*blocks: Block, color: Optional[discord.Colour] = None,
          timeout: Optional[float] = None) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=timeout)
    view.add_item(container(*blocks, color=color))
    return view


def notice(body: str, *, title: Optional[str] = None,
           color: Optional[discord.Colour] = None) -> discord.ui.LayoutView:
    """Простое сообщение-результат (для эфемерных ответов и правки V2-сообщений)."""
    content = f"### {title}\n{body}" if title else body
    return panel(content, color=color)


def ok(body: str, title: Optional[str] = None) -> discord.ui.LayoutView:
    return notice(body, title=title, color=COLOR_OK)


def fail(body: str, title: Optional[str] = None) -> discord.ui.LayoutView:
    return notice(body, title=title, color=COLOR_ERROR)


def bullet_list(lines: Iterable[str], empty: str = "—") -> str:
    lines = list(lines)
    return "\n".join(f"- {line}" for line in lines) if lines else empty
