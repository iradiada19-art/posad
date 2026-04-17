#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import json
import requests
from bs4 import BeautifulSoup
from datetime import datetime
from urllib.parse import urljoin

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup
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

os.makedirs(DATA_DIR, exist_ok=True)


# ================= UTILS =================
def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ================= PARSER =================
def get_latest_post():
    r = requests.get(SITE_URL, timeout=10)
    soup = BeautifulSoup(r.text, "html.parser")

    post = soup.select_one("article") or soup.select_one(".post")
    if not post:
        return None

    title_tag = post.select_one("h2 a, h3 a, a")
    title = title_tag.get_text(strip=True) if title_tag else "Без названия"
    link = urljoin(SITE_URL, title_tag["href"]) if title_tag else SITE_URL

    preview_tag = post.select_one("p")
    preview = preview_tag.get_text(strip=True) if preview_tag else ""

    img_tag = post.select_one("img")
    image = urljoin(SITE_URL, img_tag["src"]) if img_tag else None

    return {
        "title": title,
        "link": link,
        "preview": preview,
        "image": image,
    }


def parse_full_article(url):
    """Ищем кнопку 'Купить билет'"""
    r = requests.get(url, timeout=10)
    soup = BeautifulSoup(r.text, "html.parser")

    buy_button = None

    # ищем любые ссылки с текстом "купить"
    for a in soup.find_all("a"):
        text = a.get_text(strip=True).lower()
        if "купить" in text:
            href = a.get("href")
            if href:
                buy_button = urljoin(url, href)
                break

    return buy_button


# ================= TELEGRAM =================
async def send_post(chat_id, context: ContextTypes.DEFAULT_TYPE, post):
    buy_link = parse_full_article(post["link"])

    # текст без слова "Превью"
    text = f"<b>{post['title']}</b>\n\n{post['preview']}"

    buttons = [
        [InlineKeyboardButton("Подробнее", url=post["link"])]
    ]

    if buy_link:
        buttons.append([InlineKeyboardButton("Купить билет", url=buy_link)])

    markup = InlineKeyboardMarkup(buttons)

    if post["image"]:
        await context.bot.send_photo(
            chat_id=chat_id,
            photo=post["image"],
            caption=text,
            parse_mode="HTML",
            reply_markup=markup
        )
    else:
        await context.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=markup
        )


# ================= COMMANDS =================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [["📰 Последняя новость", "🔔 Подписаться"]]
    await update.message.reply_text(
        "Выберите действие:",
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True)
    )


async def latest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    post = get_latest_post()
    if not post:
        await update.message.reply_text("Не удалось получить новость")
        return

    await send_post(update.effective_chat.id, context, post)


async def subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subs = load_json(SUBSCRIBERS_FILE, [])

    chat_id = update.effective_chat.id
    if chat_id not in subs:
        subs.append(chat_id)
        save_json(SUBSCRIBERS_FILE, subs)

    await update.message.reply_text("Вы подписаны ✅")


async def unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    subs = load_json(SUBSCRIBERS_FILE, [])

    chat_id = update.effective_chat.id
    if chat_id in subs:
        subs.remove(chat_id)
        save_json(SUBSCRIBERS_FILE, subs)

    await update.message.reply_text("Вы отписаны ❌")


async def handle_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text

    if "новость" in text.lower():
        await latest(update, context)
    elif "подпис" in text.lower():
        await subscribe(update, context)


# ================= AUTO =================
async def daily_check(context: ContextTypes.DEFAULT_TYPE):
    post = get_latest_post()
    if not post:
        return

    state = load_json(STATE_FILE, {"last_link": ""})

    if state["last_link"] == post["link"]:
        return

    subs = load_json(SUBSCRIBERS_FILE, [])

    for chat_id in subs:
        try:
            await send_post(chat_id, context, post)
        except:
            pass

    state["last_link"] = post["link"]
    save_json(STATE_FILE, state)


# ================= MAIN =================
def main():
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("latest", latest))
    app.add_handler(CommandHandler("subscribe", subscribe))
    app.add_handler(CommandHandler("unsubscribe", unsubscribe))
    app.add_handler(MessageHandler(filters.TEXT, handle_buttons))

    scheduler = AsyncIOScheduler(timezone=MSK_TZ)
    scheduler.add_job(
        daily_check,
        CronTrigger(hour=12, minute=0)
    )
    scheduler.start()

    app.run_polling()


if __name__ == "__main__":
    main()
