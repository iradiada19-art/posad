#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import json
import logging
import html
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from pytz import timezone


# ================= CONFIG =================
SITE_URL = "https://kolomna-navigator.ru/"
DATA_DIR = "./data"

STATE_FILE = f"{DATA_DIR}/state.json"
SUBSCRIBERS_FILE = f"{DATA_DIR}/subscribers.json"

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
MSK_TZ = timezone("Europe/Moscow")
REQUEST_TIMEOUT = 20

os.makedirs(DATA_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s"
)
logger = logging.getLogger(__name__)


# ================= JSON HELPERS =================
def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.exception("Ошибка чтения %s: %s", path, e)
        return default


def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.exception("Ошибка записи %s: %s", path, e)


# ================= NETWORK =================
def fetch_html(url: str) -> BeautifulSoup:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/123.0.0.0 Safari/537.36"
        )
    }
    response = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return BeautifulSoup(response.text, "html.parser")


# ================= PARSER =================
def extract_preview_from_card(card) -> str:
    if not card:
        return ""

    selectors = [
        ".entry-content p",
        ".post-excerpt",
        ".excerpt",
        ".entry-summary p",
        "p",
    ]

    for sel in selectors:
        tag = card.select_one(sel)
        if tag:
            text = " ".join(tag.get_text(" ", strip=True).split())
            if text:
                return text

    return ""


def get_latest_post():
    """
    Берем только главную страницу.
    Ищем первую карточку новости/поста.
    """
    soup = fetch_html(SITE_URL)

    possible_cards = (
        soup.select("article") or
        soup.select(".post") or
        soup.select(".latest-posts article") or
        soup.select(".news-item")
    )

    if not possible_cards:
        logger.warning("На главной не найдены карточки новостей")
        return None

    card = possible_cards[0]

    title_link = None
    title_selectors = [
        "h2 a",
        "h3 a",
        ".entry-title a",
        ".post-title a",
        "a[href]",
    ]

    for sel in title_selectors:
        title_link = card.select_one(sel)
        if title_link and title_link.get("href"):
            break

    if not title_link:
        logger.warning("Не найдена ссылка на новость")
        return None

    title = " ".join(title_link.get_text(" ", strip=True).split()) or "Без названия"
    link = urljoin(SITE_URL, title_link.get("href"))

    preview = extract_preview_from_card(card)

    image = None
    img = card.select_one("img")
    if img:
        image_src = img.get("src") or img.get("data-src")
        if image_src:
            image = urljoin(SITE_URL, image_src)

    return {
        "title": title,
        "link": link,
        "preview": preview,
        "image": image,
    }


def find_buy_ticket_link(article_url: str):
    """
    Ищем в статье ссылку на покупку билета через YClients.
    Например:
    https://b527787.yclients.com/company/...
    """
    try:
        soup = fetch_html(article_url)
    except Exception as e:
        logger.exception("Не удалось открыть страницу новости %s: %s", article_url, e)
        return None

    # 1. Приоритет: ссылка YClients
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        href_lower = href.lower()

        if "yclients.com/company/" in href_lower:
            return href if href.startswith("http") else urljoin(article_url, href)

    # 2. Запасной вариант: текст кнопки
    for a in soup.find_all("a", href=True):
        text = " ".join(a.get_text(" ", strip=True).lower().split())
        if "купить билет" in text or text == "купить":
            return urljoin(article_url, a["href"])

    return None


def build_caption(post: dict) -> str:
    title = html.escape(post.get("title", "Без названия"))
    preview = html.escape(post.get("preview", "")).strip()

    if preview:
        return f"<b>{title}</b>\n\n{preview}"
    return f"<b>{title}</b>"


def build_keyboard(post_link: str, buy_link: str | None):
    rows = [[InlineKeyboardButton("Подробнее", url=post_link)]]

    if buy_link:
        rows.append([InlineKeyboardButton("Купить билет", url=buy_link)])

    return InlineKeyboardMarkup(rows)


# ================= SEND =================
async def send_post(bot, chat_id: int, post: dict):
    buy_link = find_buy_ticket_link(post["link"])
    caption = build_caption(post)
    keyboard = build_keyboard(post["link"], buy_link)

    try:
        if post.get("image"):
            await bot.send_photo(
                chat_id=chat_id,
                photo=post["image"],
                caption=caption,
                parse_mode="HTML",
                reply_markup=keyboard,
            )
        else:
            await bot.send_message(
                chat_id=chat_id,
                text=caption,
                parse_mode="HTML",
                reply_markup=keyboard,
                disable_web_page_preview=False,
            )
    except Exception as e:
        logger.exception("Ошибка отправки новости в chat_id=%s: %s", chat_id, e)


# ================= COMMANDS =================
def main_keyboard():
    return ReplyKeyboardMarkup(
        [
            ["📰 Последняя новость", "🔔 Подписаться"],
            ["🔕 Отписаться"],
        ],
        resize_keyboard=True
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Бот готов. Можно получить последнюю новость или подписаться на ежедневную проверку в 12:00.",
        reply_markup=main_keyboard(),
    )


async def latest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        post = get_latest_post()
        if not post:
            await update.message.reply_text("Не удалось получить последнюю новость.")
            return

        await send_post(context.bot, update.effective_chat.id, post)
    except Exception as e:
        logger.exception("Ошибка в /latest: %s", e)
        await update.message.reply_text("Произошла ошибка при получении новости.")


async def subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subs = load_json(SUBSCRIBERS_FILE, [])

    chat_id = update.effective_chat.id
    if chat_id not in subs:
        subs.append(chat_id)
        save_json(SUBSCRIBERS_FILE, subs)

    await update.message.reply_text("Подписка включена ✅", reply_markup=main_keyboard())


async def unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subs = load_json(SUBSCRIBERS_FILE, [])

    chat_id = update.effective_chat.id
    if chat_id in subs:
        subs.remove(chat_id)
        save_json(SUBSCRIBERS_FILE, subs)

    await update.message.reply_text("Подписка отключена ❌", reply_markup=main_keyboard())


async def handle_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip().lower()

    if "последняя новость" in text or text == "📰 последняя новость":
        await latest(update, context)
    elif "подписаться" in text or text == "🔔 подписаться":
        await subscribe(update, context)
    elif "отписаться" in text or text == "🔕 отписаться":
        await unsubscribe(update, context)
    else:
        await update.message.reply_text(
            "Используй кнопки ниже.",
            reply_markup=main_keyboard()
        )


# ================= AUTO CHECK =================
async def daily_check(application: Application):
    """
    APScheduler вызывает эту функцию без telegram context.
    Поэтому передаем сюда application и берем bot из него.
    """
    logger.info("Запущена ежедневная проверка новостей")

    try:
        post = get_latest_post()
        if not post:
            logger.warning("Не удалось получить новость при ежедневной проверке")
            return

        state = load_json(STATE_FILE, {"last_link": ""})
        last_link = state.get("last_link", "")

        if last_link == post["link"]:
            logger.info("Новой новости нет")
            return

        subs = load_json(SUBSCRIBERS_FILE, [])
        if not subs:
            logger.info("Нет подписчиков для рассылки")
        else:
            for chat_id in subs:
                await send_post(application.bot, chat_id, post)

        state["last_link"] = post["link"]
        save_json(STATE_FILE, state)

        logger.info("Новая новость отправлена подписчикам")
    except Exception as e:
        logger.exception("Ошибка в daily_check: %s", e)


async def post_init(application: Application):
    """
    Планировщик запускаем после инициализации приложения.
    """
    scheduler = AsyncIOScheduler(timezone=MSK_TZ)

    scheduler.add_job(
        daily_check,
        trigger=CronTrigger(hour=12, minute=0),
        args=[application],
        id="daily_news_check",
        replace_existing=True,
    )

    scheduler.start()
    application.bot_data["scheduler"] = scheduler
    logger.info("Планировщик запущен. Ежедневная проверка в 12:00")


async def post_shutdown(application: Application):
    scheduler = application.bot_data.get("scheduler")
    if scheduler:
        scheduler.shutdown(wait=False)
        logger.info("Планировщик остановлен")


# ================= MAIN =================
def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан TELEGRAM_BOT_TOKEN")

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("latest", latest))
    app.add_handler(CommandHandler("subscribe", subscribe))
    app.add_handler(CommandHandler("unsubscribe", unsubscribe))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_buttons))

    app.run_polling()


if __name__ == "__main__":
    main()
