#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import asyncio
import html
import json
import logging
import os
import re
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from bs4 import BeautifulSoup
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =========================
# CONFIG
# =========================
SITE_URL = "https://kolomna-navigator.ru/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
REQUEST_TIMEOUT = 25
CHECK_HOUR = int(os.getenv("CHECK_HOUR", "12"))
CHECK_MINUTE = int(os.getenv("CHECK_MINUTE", "0"))
TZ_NAME = os.getenv("TZ", "Europe/Moscow")
DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/kolomna_news_bot"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STATE_FILE = DATA_DIR / "state.json"
SUBSCRIBERS_FILE = DATA_DIR / "subscribers.json"

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("kolomna_news_bot")

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [["📰 Последняя новость"], ["✅ Подписаться", "🚫 Отписаться"]],
    resize_keyboard=True,
)


# =========================
# MODELS
# =========================
@dataclass
class NewsPreview:
    title: str
    url: str
    preview_text: str
    image_url: Optional[str] = None


@dataclass
class NewsItem:
    title: str
    url: str
    preview_text: str
    full_text: str
    image_url: Optional[str] = None


# =========================
# STORAGE
# =========================
def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("Не удалось прочитать %s", path)
        return default



def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")



def load_state() -> dict:
    return load_json(STATE_FILE, {"last_seen_url": None, "last_sent_url": None})



def save_state(state: dict) -> None:
    save_json(STATE_FILE, state)



def load_subscribers() -> set[int]:
    raw = load_json(SUBSCRIBERS_FILE, [])
    return {int(x) for x in raw}



def save_subscribers(subscribers: set[int]) -> None:
    save_json(SUBSCRIBERS_FILE, sorted(subscribers))


# =========================
# HTTP / PARSING
# =========================
def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.9"})
    return session



def clean_text(text: str) -> str:
    text = html.unescape(text or "")
    text = text.replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text



def clean_multiline_text(text: str) -> str:
    text = html.unescape(text or "")
    text = text.replace("\xa0", " ")
    text = re.sub(r"\r", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    lines = [line for line in lines if line]
    return "\n\n".join(lines).strip()



def truncate(text: str, limit: int = 900) -> str:
    text = clean_text(text)
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "…"



def first_nonempty(*values: Optional[str]) -> Optional[str]:
    for value in values:
        if value:
            value = clean_text(value)
            if value:
                return value
    return None



def extract_image_from_container(container, fallback_base: str) -> Optional[str]:
    if not container:
        return None

    # Обычное изображение
    img = container.find("img")
    if img:
        for attr in ("src", "data-src", "data-lazy-src", "srcset", "data-srcset"):
            value = img.get(attr)
            if not value:
                continue
            if attr.endswith("srcset"):
                value = value.split(",")[0].strip().split(" ")[0]
            return urljoin(fallback_base, value)

    # Фоновые изображения
    for node in container.find_all(True):
        style = node.get("style", "")
        match = re.search(r"background-image\s*:\s*url\((['\"]?)(.*?)\1\)", style, re.I)
        if match:
            return urljoin(fallback_base, match.group(2))

    return None



def parse_latest_preview(session: requests.Session) -> NewsPreview:
    response = session.get(SITE_URL, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")

    # Основной вариант под WordPress / текущую структуру сайта.
    candidate_containers = []
    for tag in soup.select("article, .post, .blog-post, .latest-posts article, .type-post"):
        if tag not in candidate_containers:
            candidate_containers.append(tag)

    # Fallback: ищем ссылку "Читать далее" и поднимаемся к контейнеру.
    for link in soup.find_all("a"):
        if "читать далее" in clean_text(link.get_text(" ")).lower():
            parent = link
            for _ in range(5):
                parent = parent.parent
                if not parent:
                    break
                if getattr(parent, "name", None) in {"article", "div", "section"}:
                    if parent not in candidate_containers:
                        candidate_containers.append(parent)
                    break

    best = None
    for container in candidate_containers:
        title_link = None
        for selector in (
            "h1 a", "h2 a", "h3 a", ".entry-title a", ".post-title a", "a[rel='bookmark']"
        ):
            title_link = container.select_one(selector)
            if title_link:
                break

        if not title_link:
            continue

        title = clean_text(title_link.get_text(" "))
        href = title_link.get("href")
        if not title or not href:
            continue

        url = urljoin(SITE_URL, href)

        preview_text = None
        for selector in (
            ".entry-summary", ".entry-content p", ".post-excerpt", "p"
        ):
            node = container.select_one(selector)
            if node:
                preview_text = clean_text(node.get_text(" "))
                if preview_text and preview_text.lower() != "читать далее":
                    break

        image_url = extract_image_from_container(container, SITE_URL)

        score = 0
        if container.find(text=re.compile("Читать далее", re.I)):
            score += 20
        if container.find(text=re.compile("Новости", re.I)):
            score += 5
        if image_url:
            score += 3
        if preview_text:
            score += 2
        if len(title) > 8:
            score += 1

        item = {
            "score": score,
            "title": title,
            "url": url,
            "preview_text": preview_text or "",
            "image_url": image_url,
        }
        if best is None or item["score"] > best["score"]:
            best = item

    if not best:
        raise RuntimeError("Не удалось найти последнюю новость на главной странице")

    # На случай если картинка не была найдена в контейнере, попробуем OpenGraph.
    if not best["image_url"]:
        og = soup.find("meta", property="og:image") or soup.find("meta", attrs={"name": "og:image"})
        if og and og.get("content"):
            best["image_url"] = urljoin(SITE_URL, og["content"])

    return NewsPreview(
        title=best["title"],
        url=best["url"],
        preview_text=best["preview_text"],
        image_url=best["image_url"],
    )



def parse_full_article(session: requests.Session, preview: NewsPreview) -> NewsItem:
    response = session.get(preview.url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")

    title = first_nonempty(
        clean_text((soup.select_one("h1") or {}).get_text(" ") if soup.select_one("h1") else ""),
        preview.title,
    ) or preview.title

    content_container = None
    for selector in (
        "article", ".single-post", ".post", ".entry-content", ".td-post-content", "main"
    ):
        content_container = soup.select_one(selector)
        if content_container:
            break
    if not content_container:
        content_container = soup

    # Пытаемся взять картинку статьи.
    image_url = preview.image_url
    if not image_url:
        image_url = extract_image_from_container(content_container, preview.url)
    if not image_url:
        og = soup.find("meta", property="og:image") or soup.find("meta", attrs={"name": "og:image"})
        if og and og.get("content"):
            image_url = urljoin(preview.url, og["content"])

    paragraphs = []
    for node in content_container.select("p"):
        text = clean_text(node.get_text(" "))
        if not text:
            continue
        lower = text.lower()
        if lower in {"распечатать", "читать далее"}:
            continue
        if lower == "admin" or lower.startswith("by admin"):
            continue
        paragraphs.append(text)

    full_text = clean_multiline_text("\n\n".join(paragraphs))
    if not full_text:
        full_text = preview.preview_text

    return NewsItem(
        title=title,
        url=preview.url,
        preview_text=preview.preview_text,
        full_text=full_text,
        image_url=image_url,
    )



def get_latest_news() -> NewsItem:
    session = make_session()
    preview = parse_latest_preview(session)
    article = parse_full_article(session, preview)
    return article


# =========================
# TELEGRAM OUTPUT
# =========================
def build_more_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Подробнее", url=url)]]
    )



def split_long_text(text: str, chunk_size: int = 3800) -> list[str]:
    text = text.strip()
    if len(text) <= chunk_size:
        return [text]

    chunks = []
    while text:
        if len(text) <= chunk_size:
            chunks.append(text)
            break
        piece = text[:chunk_size]
        split_pos = max(piece.rfind("\n\n"), piece.rfind(". "), piece.rfind(" "))
        if split_pos < 500:
            split_pos = chunk_size
        chunk = text[:split_pos].strip()
        chunks.append(chunk)
        text = text[split_pos:].strip()
    return chunks



def build_preview_caption(news: NewsItem) -> str:
    preview = truncate(news.preview_text or news.full_text, 900)
    return (
        f"<b>📰 {html.escape(news.title)}</b>\n\n"
        f"<b>Превью:</b> {html.escape(preview)}"
    )



def build_full_text_header(news: NewsItem) -> str:
    return f"<b>Полный текст новости</b>\n\n{html.escape(news.full_text)}"


async def send_news(chat_id: int, bot, news: NewsItem, prefix: Optional[str] = None) -> None:
    keyboard = build_more_keyboard(news.url)
    caption = build_preview_caption(news)
    if prefix:
        caption = f"{html.escape(prefix)}\n\n{caption}"

    if news.image_url:
        try:
            await bot.send_photo(
                chat_id=chat_id,
                photo=news.image_url,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
        except Exception:
            logger.exception("Не удалось отправить фото, отправляю текстом")
            await bot.send_message(
                chat_id=chat_id,
                text=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=False,
            )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
            disable_web_page_preview=False,
        )

    full_text_message = build_full_text_header(news)
    parts = split_long_text(full_text_message, chunk_size=3800)
    for index, part in enumerate(parts, start=1):
        suffix = ""
        if len(parts) > 1:
            suffix = f"\n\n<i>Часть {index}/{len(parts)}</i>"
        await bot.send_message(
            chat_id=chat_id,
            text=part + suffix,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard if index == len(parts) else None,
            disable_web_page_preview=True,
        )


# =========================
# BOT HANDLERS
# =========================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    subscribers = load_subscribers()
    subscribers.add(chat_id)
    save_subscribers(subscribers)

    text = (
        "Привет! Я слежу за новостями с сайта Коломенского навигатора.\n\n"
        "Что умею:\n"
        "• прислать последнюю новость прямо сейчас\n"
        "• каждый день в 12:00 присылать новую новость, если она появилась\n\n"
        "Ты уже подписан(а) на ежедневную рассылку."
    )
    await update.message.reply_text(text, reply_markup=MAIN_KEYBOARD)


async def cmd_latest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("Проверяю последнюю новость...")
    try:
        news = await asyncio.to_thread(get_latest_news)
        await send_news(update.effective_chat.id, context.bot, news)
    except Exception as exc:
        logger.exception("Ошибка в /latest")
        await update.message.reply_text(f"Не удалось получить новость: {exc}")


async def cmd_subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    subscribers = load_subscribers()
    subscribers.add(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text(
        "Готово ✅\nТеперь я буду присылать новые новости каждый день в 12:00.",
        reply_markup=MAIN_KEYBOARD,
    )


async def cmd_unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    subscribers = load_subscribers()
    subscribers.discard(update.effective_chat.id)
    save_subscribers(subscribers)
    await update.message.reply_text(
        "Готово 🚫\nЕжедневная рассылка отключена.",
        reply_markup=MAIN_KEYBOARD,
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = clean_text(update.message.text)
    if text == "📰 Последняя новость":
        await cmd_latest(update, context)
    elif text == "✅ Подписаться":
        await cmd_subscribe(update, context)
    elif text == "🚫 Отписаться":
        await cmd_unsubscribe(update, context)
    else:
        await update.message.reply_text(
            "Используй кнопки ниже или команды: /latest, /subscribe, /unsubscribe",
            reply_markup=MAIN_KEYBOARD,
        )


# =========================
# SCHEDULED JOB
# =========================
async def daily_check_job(app: Application) -> None:
    subscribers = load_subscribers()
    if not subscribers:
        logger.info("Подписчиков нет, ежедневная проверка пропущена")
        return

    logger.info("Запущена ежедневная проверка новостей")
    try:
        news = await asyncio.to_thread(get_latest_news)
    except Exception:
        logger.exception("Не удалось получить последнюю новость при ежедневной проверке")
        return

    state = load_state()
    state["last_seen_url"] = news.url

    if state.get("last_sent_url") == news.url:
        logger.info("Новых новостей нет: %s", news.url)
        save_state(state)
        return

    for chat_id in subscribers:
        try:
            await send_news(
                chat_id,
                app.bot,
                news,
                prefix="🔔 На сайте появилась новая новость",
            )
        except Exception:
            logger.exception("Не удалось отправить новость в чат %s", chat_id)

    state["last_sent_url"] = news.url
    save_state(state)
    logger.info("Новая новость отправлена подписчикам: %s", news.url)


async def post_init(app: Application) -> None:
    scheduler = AsyncIOScheduler(timezone=TZ_NAME)
    scheduler.add_job(
        daily_check_job,
        CronTrigger(hour=CHECK_HOUR, minute=CHECK_MINUTE, timezone=TZ_NAME),
        kwargs={"app": app},
        id="daily_news_check",
        replace_existing=True,
    )
    scheduler.start()
    app.bot_data["scheduler"] = scheduler
    logger.info("Планировщик запущен: ежедневно в %02d:%02d (%s)", CHECK_HOUR, CHECK_MINUTE, TZ_NAME)


async def post_shutdown(app: Application) -> None:
    scheduler = app.bot_data.get("scheduler")
    if scheduler:
        scheduler.shutdown(wait=False)


# =========================
# MAIN
# =========================
def main() -> None:
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("latest", cmd_latest))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    logger.info("Бот запущен")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
