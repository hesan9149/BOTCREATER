from __future__ import annotations

import html
import os
import re
import secrets
from typing import Any, Optional

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse

from . import db
from .telegram_api import TelegramAPIError, TelegramBot, inline_keyboard, reply_keyboard
from .templates import TEMPLATES, default_config, template_by_id, template_points, templates_page

load_dotenv()

db.init_db()
app = FastAPI(title="Telegram BotMaker for Railway")

MASTER_BOT_TOKEN = os.getenv("MASTER_BOT_TOKEN", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
ADMIN_SECRET = os.getenv("ADMIN_SECRET", "change-me").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
FORCE_CHANNELS = [c.strip() for c in [os.getenv("FORCE_CHANNEL_1", ""), os.getenv("FORCE_CHANNEL_2", "")] if c.strip()]
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()
REFERRAL_POINTS = max(1, int(os.getenv("REFERRAL_POINTS", "5") or 5))
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "").strip()

MASTER_SCOPE = "master"

URL_RE = re.compile(r"(https?://|t\.me/|telegram\.me/|www\.|@\w+)", re.IGNORECASE)


def h(text: Any) -> str:
    return html.escape(str(text or ""))


def master_bot() -> TelegramBot:
    if not MASTER_BOT_TOKEN:
        raise RuntimeError("MASTER_BOT_TOKEN is not configured")
    return TelegramBot(MASTER_BOT_TOKEN)


def user_from_update(update: dict[str, Any]) -> Optional[dict[str, Any]]:
    if "message" in update:
        return update["message"].get("from")
    if "callback_query" in update:
        return update["callback_query"].get("from")
    return None


def chat_id_from_update(update: dict[str, Any]) -> Optional[int]:
    if "message" in update:
        return update["message"].get("chat", {}).get("id")
    if "callback_query" in update:
        return update["callback_query"].get("message", {}).get("chat", {}).get("id")
    return None


def is_private_message(update: dict[str, Any]) -> bool:
    if "message" in update:
        return update["message"].get("chat", {}).get("type") == "private"
    if "callback_query" in update:
        return update["callback_query"].get("message", {}).get("chat", {}).get("type") == "private"
    return False


def check_forced_join(bot: TelegramBot, user_id: int) -> tuple[bool, list[str]]:
    missing: list[str] = []
    for channel in FORCE_CHANNELS[:2]:
        try:
            member = bot.get_chat_member(channel, user_id)
            if member.get("status") in ["left", "kicked"]:
                missing.append(channel)
        except TelegramAPIError:
            # If the bot is not admin in the channel, Telegram may reject the check.
            # Fail open for uptime, but keep setup instructions in README.
            continue
    return (len(missing) == 0, missing)


def forced_join_markup() -> dict[str, Any]:
    # دکمه معمولی پایین صفحه؛ دکمه URL شیشه‌ای استفاده نمی‌شود.
    return reply_keyboard([["✅ عضو شدم"]])


def force_join_text() -> str:
    lines = ["برای استفاده از ربات، اول داخل ۲ کانال عضو شو و بعد دکمه ✅ عضو شدم رو بزن."]
    for idx, ch in enumerate(FORCE_CHANNELS[:2], start=1):
        if ch.startswith("@"):
            lines.append(f"{idx}) https://t.me/{ch[1:]}")
        else:
            lines.append(f"{idx}) {ch}")
    return "\n".join(lines)



def start_referral_param(text: str) -> Optional[int]:
    parts = (text or "").split(maxsplit=1)
    if len(parts) < 2:
        return None
    raw = parts[1].strip()
    if raw.startswith("ref_"):
        raw = raw[4:]
    if raw.isdigit():
        return int(raw)
    return None


def process_referral_if_any(user_id: int, text: str) -> bool:
    inviter_id = start_referral_param(text)
    if not inviter_id:
        return False
    return db.register_referral(user_id, inviter_id, REFERRAL_POINTS)


def referral_link_for_user(bot: TelegramBot, user_id: int) -> str:
    try:
        username = bot.get_me().get("username")
        if username:
            return f"https://t.me/{username}?start=ref_{user_id}"
    except Exception:
        pass
    return f"/start ref_{user_id}"


def points_status_text(bot: TelegramBot, user_id: int) -> str:
    balance = db.get_user_balance(user_id)
    refs = db.count_referrals(user_id)
    link = referral_link_for_user(bot, user_id)
    return (
        f"💰 موجودی شما: <b>{balance}</b> امتیاز\n"
        f"🎁 زیرمجموعه‌های تاییدشده: <b>{refs}</b> نفر\n"
        f"➕ امتیاز هر زیرمجموعه: <b>{REFERRAL_POINTS}</b> امتیاز\n\n"
        f"لینک دعوت شما:\n{h(link)}\n\n"
        "برای ساخت هر قالب، امتیاز همان قالب از موجودی کم می‌شود."
    )


def buy_points_text(user_id: int) -> str:
    support_line = f"به پشتیبانی پیام بده: {h(SUPPORT_USERNAME)}" if SUPPORT_USERNAME else "به پشتیبانی پیام بده تا برایت امتیاز شارژ شود."
    return (
        "🛒 خرید امتیاز\n\n"
        f"آیدی عددی شما برای شارژ: <code>{user_id}</code>\n"
        f"{support_line}\n\n"
        "راه رایگان هم داری: از بخش 🎁 زیرمجموعه‌گیری لینک دعوتت را بگیر و امتیاز جمع کن."
    )


def insufficient_points_text(bot: TelegramBot, user_id: int, template_id: int) -> str:
    tpl = template_by_id(template_id)
    cost = template_points(template_id)
    balance = db.get_user_balance(user_id)
    needed = max(0, cost - balance)
    return (
        f"امتیازت کافی نیست ❌\n\n"
        f"قالب: <b>{h(tpl.get('name') if tpl else template_id)}</b>\n"
        f"هزینه قالب: <b>{cost}</b> امتیاز\n"
        f"موجودی شما: <b>{balance}</b> امتیاز\n"
        f"کمبود: <b>{needed}</b> امتیاز\n\n"
        "برای ادامه یا امتیاز بخر/از پشتیبانی شارژ کن، یا زیرمجموعه‌گیری کن.\n\n"
        f"لینک دعوت شما:\n{h(referral_link_for_user(bot, user_id))}"
    )


def template_charged_text(username: str, tpl: dict[str, Any], cost: int, new_balance: int, status: str) -> str:
    return (
        f"ربات @{h(username)} با قالب <b>{h(tpl['name'])}</b> ساخته شد ✅\n"
        f"هزینه قالب: <b>{cost}</b> امتیاز\n"
        f"موجودی جدید: <b>{new_balance}</b> امتیاز\n"
        f"{status}\n"
        "از دکمه‌های معمولی مدیریت برای شخصی‌سازی استفاده کن."
    )

def require_join_or_notify(bot: TelegramBot, update: dict[str, Any]) -> bool:
    user = user_from_update(update)
    chat_id = chat_id_from_update(update)
    if not user or not chat_id or not is_private_message(update):
        return True
    ok, missing = check_forced_join(bot, int(user["id"]))
    if ok:
        return True
    bot.send_message(
        chat_id,
        force_join_text(),
        reply_markup=forced_join_markup(),
    )
    return False


def main_menu() -> dict[str, Any]:
    return reply_keyboard(
        [
            ["🤖 ساخت ربات جدید"],
            ["🧩 قالب‌ها", "📦 ربات‌های من"],
            ["💰 امتیاز من", "🎁 زیرمجموعه‌گیری"],
            ["🛒 خرید امتیاز", "📘 راهنما"],
        ]
    )


def template_keyboard(page: int = 0, prefix: str = "tpl") -> dict[str, Any]:
    items, pages = templates_page(page, 10)
    rows: list[list[str]] = []
    for item in items:
        rows.append([f"{item['id']}. {item['name']} | {template_points(int(item['id']))} امتیاز"])
    nav: list[str] = []
    if page > 0:
        nav.append("⬅️ قبلی")
    if page < pages - 1:
        nav.append("بعدی ➡️")
    if nav:
        rows.append(nav)
    rows.append(["🔙 برگشت"])
    return reply_keyboard(rows)


def manage_keyboard(bot_id: int) -> dict[str, Any]:
    return reply_keyboard(
        [
            ["✏️ تغییر نام", "📝 تغییر متن شروع"],
            ["➕ افزودن محصول/خدمت", "📦 لیست محصولات"],
            ["📣 ارسال پیام به کانال مالک"],
            ["🔗 تنظیم کانال مالک", "📋 سفارش‌ها"],
            ["🔄 تنظیم دوباره وبهوک"],
            ["🔙 ربات‌های من", "🏠 منوی اصلی"],
        ]
    )


def child_main_menu(config: dict[str, Any]) -> dict[str, Any]:
    rows: list[list[str]] = []
    products = config.get("products") or []
    if products:
        rows.append(["🛒 محصولات / خدمات"])
    rows.append(["📩 پشتیبانی"])
    if config.get("kind") in ["ai", "copywriter"]:
        rows.append(["🤖 سوال از هوش مصنوعی"])
    if config.get("kind") in ["referral", "wallet", "loyalty"]:
        rows.append(["💰 امتیاز من"])
    rows.append(["🏠 منوی اصلی"])
    return reply_keyboard(rows)


def child_products_keyboard(config: dict[str, Any]) -> dict[str, Any]:
    rows: list[list[str]] = []
    for p in config.get("products", [])[:40]:
        rows.append([f"🛒 {p.get('name')} | {p.get('price')}"])
    rows.append(["🔙 برگشت", "🏠 منوی اصلی"])
    return reply_keyboard(rows)


def parse_template_id_from_text(text: str) -> Optional[int]:
    match = re.match(r"^\s*(\d{1,2})\.", text or "")
    if not match:
        return None
    template_id = int(match.group(1))
    return template_id if template_by_id(template_id) else None


def my_bots_keyboard(owner_id: int) -> tuple[str, dict[str, Any]]:
    bots = db.list_owner_bots(owner_id)
    if not bots:
        return "هنوز رباتی ثبت نکردی.", main_menu()
    rows = [[f"@{b['username']} | قالب {b['template_id']}"] for b in bots[:20]]
    rows.append(["🔙 برگشت", "🏠 منوی اصلی"])
    return "ربات‌های شما:", reply_keyboard(rows)


def find_owner_bot_by_button(owner_id: int, text: str) -> Optional[dict[str, Any]]:
    username = (text.split("|", 1)[0] or "").strip().lstrip("@")
    if not username:
        return None
    for child in db.list_owner_bots(owner_id):
        if child.get("username", "").lower() == username.lower():
            return child
    return None

def get_message_text(update: dict[str, Any]) -> str:
    return (update.get("message", {}).get("text") or "").strip()


def set_child_webhook(child: dict[str, Any]) -> None:
    if not PUBLIC_BASE_URL:
        raise RuntimeError("PUBLIC_BASE_URL is not configured")
    url = f"{PUBLIC_BASE_URL}/webhook/child/{child['id']}/{child['secret']}"
    TelegramBot(child["token"]).set_webhook(url, drop_pending_updates=True)


def ai_answer(prompt: str) -> str:
    if not OPENAI_API_KEY:
        return "هوش مصنوعی هنوز تنظیم نشده. مدیر باید OPENAI_API_KEY را در Railway Variables اضافه کند."
    try:
        resp = requests.post(
            "https://api.openai.com/v1/responses",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}", "Content-Type": "application/json"},
            json={"model": OPENAI_MODEL, "input": prompt},
            timeout=30,
        )
        data = resp.json()
        if resp.status_code >= 400:
            return "خطا در اتصال به سرویس هوش مصنوعی. تنظیمات API را بررسی کنید."
        text = data.get("output_text")
        if text:
            return text[:3900]
        # Fallback for structured response format
        chunks = []
        for item in data.get("output", []):
            for content in item.get("content", []):
                if content.get("text"):
                    chunks.append(content["text"])
        return ("\n".join(chunks) or "پاسخی دریافت نشد.")[:3900]
    except Exception:
        return "اتصال هوش مصنوعی ناموفق بود. بعداً دوباره امتحان کنید."


@app.get("/", response_class=PlainTextResponse)
def home() -> str:
    return "BotMaker is running. Use /setup-webhooks/<ADMIN_SECRET> after setting Railway Variables."


@app.get("/setup-webhooks/{secret}", response_class=PlainTextResponse)
def setup_webhooks(secret: str) -> str:
    if secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not PUBLIC_BASE_URL:
        raise HTTPException(status_code=500, detail="PUBLIC_BASE_URL is missing")
    if MASTER_BOT_TOKEN:
        master_bot().set_webhook(f"{PUBLIC_BASE_URL}/webhook/master/{ADMIN_SECRET}", drop_pending_updates=True)
    count = 0
    for child in db.list_all_child_bots():
        try:
            set_child_webhook(child)
            count += 1
        except Exception:
            pass
    return f"OK. Master webhook set. Child webhooks refreshed: {count}"


@app.post("/webhook/master/{secret}")
async def master_webhook(secret: str, request: Request) -> dict[str, bool]:
    if secret != ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")
    update = await request.json()
    bot = master_bot()
    try:
        handle_master_update(bot, update)
    except Exception as exc:
        print("MASTER ERROR", exc)
    return {"ok": True}


def handle_master_update(bot: TelegramBot, update: dict[str, Any]) -> None:
    user = user_from_update(update)
    if user:
        db.upsert_user(user)

    if "callback_query" in update:
        cq = update["callback_query"]
        data = cq.get("data", "")
        chat_id = cq.get("message", {}).get("chat", {}).get("id")
        message_id = cq.get("message", {}).get("message_id")
        user_id = int(cq.get("from", {}).get("id"))
        bot.answer_callback_query(cq["id"])

        if data == "check_join":
            if require_join_or_notify(bot, update):
                bot.send_message(chat_id, "عضویت تایید شد ✅\nاز منو استفاده کن:", reply_markup=main_menu())
            return

        if not require_join_or_notify(bot, update):
            return

        if data == "home":
            db.clear_state(MASTER_SCOPE, user_id)
            bot.send_message(chat_id, "پنل ربات‌ساز:", reply_markup=main_menu())
            return
        if data == "help":
            bot.send_message(chat_id, "توکن رباتت را از @BotFather می‌گیری، اینجا ثبت می‌کنی، قالب را انتخاب می‌کنی و اگر امتیازت کافی باشد ربات ساخته می‌شود. برای امتیاز می‌توانی از پشتیبانی شارژ بگیری یا زیرمجموعه‌گیری کنی. توکن‌ها داخل گیت‌هاب قرار نمی‌گیرند.", reply_markup=main_menu())
            return
        if data == "create_bot":
            db.set_state(MASTER_SCOPE, user_id, "WAIT_TOKEN", {})
            bot.send_message(chat_id, "توکن رباتی که از @BotFather گرفتی را ارسال کن.\nنمونه: <code>123456:ABC...</code>")
            return
        if data.startswith("templates:"):
            page = int(data.split(":", 1)[1])
            bot.send_message(chat_id, "یکی از ۶۰ قالب را انتخاب کن:", reply_markup=template_keyboard(page))
            return
        if data.startswith("tpl:"):
            state = db.get_state(MASTER_SCOPE, user_id)
            if not state or state["state"] != "WAIT_TEMPLATE":
                bot.send_message(chat_id, "اول از دکمه ساخت ربات جدید شروع کن.", reply_markup=main_menu())
                return
            template_id = int(data.split(":", 1)[1])
            temp_token = state["data"].get("token")
            username = state["data"].get("username")
            tpl = template_by_id(template_id)
            if not temp_token or not username or not tpl:
                bot.send_message(chat_id, "اطلاعات ناقص است. دوباره شروع کن.", reply_markup=main_menu())
                db.clear_state(MASTER_SCOPE, user_id)
                return
            cost = template_points(template_id)
            if db.get_user_balance(user_id) < cost:
                bot.send_message(chat_id, insufficient_points_text(bot, user_id, template_id), reply_markup=main_menu())
                return
            if not db.spend_user_points(user_id, cost):
                bot.send_message(chat_id, insufficient_points_text(bot, user_id, template_id), reply_markup=main_menu())
                return
            secret = secrets.token_urlsafe(24)
            config = default_config(template_id)
            bot_id = db.create_child_bot(user_id, temp_token, username, template_id, tpl["title"], secret, config)
            child = db.get_child_bot(bot_id)
            try:
                set_child_webhook(child)
                status = "وبهوک هم تنظیم شد ✅"
            except Exception as exc:
                status = f"ربات ساخته شد ولی وبهوک تنظیم نشد: {h(exc)}"
            new_balance = db.get_user_balance(user_id)
            db.clear_state(MASTER_SCOPE, user_id)
            bot.send_message(chat_id, template_charged_text(username, tpl, cost, new_balance, status), reply_markup=manage_keyboard(bot_id))
            return
        if data == "my_bots":
            bots = db.list_owner_bots(user_id)
            if not bots:
                bot.send_message(chat_id, "هنوز رباتی ثبت نکردی.", reply_markup=main_menu())
                return
            rows = [[(f"@{b['username']} | قالب {b['template_id']}", f"manage:{b['id']}")] for b in bots[:20]]
            rows.append([("🔙 برگشت", "home")])
            bot.send_message(chat_id, "ربات‌های شما:", reply_markup=inline_keyboard(rows))
            return
        if data.startswith("manage:"):
            bot_id = int(data.split(":", 1)[1])
            child = db.get_child_bot(bot_id)
            if not child or child["owner_id"] != user_id:
                return
            cfg = db.get_config(bot_id)
            bot.send_message(chat_id, f"مدیریت @{h(child['username'])}\nقالب: {h(cfg.get('template_name'))}", reply_markup=manage_keyboard(bot_id))
            return
        # Management actions
        for prefix, state_name, prompt in [
            ("set_title:", "WAIT_SET_TITLE", "نام جدید ربات را بفرست."),
            ("set_welcome:", "WAIT_SET_WELCOME", "متن شروع /start را بفرست."),
            ("add_product:", "WAIT_ADD_PRODUCT", "محصول/خدمت را با این فرمت بفرست:\n<code>نام | قیمت | توضیحات</code>"),
            ("set_owner_channel:", "WAIT_OWNER_CHANNEL", "آیدی کانال مالک را بفرست. نمونه: <code>@MyChannel</code>\nربات باید ادمین کانال باشد."),
            ("post_channel:", "WAIT_POST_CHANNEL", "متنی که می‌خواهی به کانال مالک ارسال شود را بفرست."),
        ]:
            if data.startswith(prefix):
                bot_id = int(data.split(":", 1)[1])
                child = db.get_child_bot(bot_id)
                if child and child["owner_id"] == user_id:
                    db.set_state(MASTER_SCOPE, user_id, state_name, {"bot_id": bot_id})
                    bot.send_message(chat_id, prompt)
                return
        if data.startswith("list_products:"):
            bot_id = int(data.split(":", 1)[1])
            child = db.get_child_bot(bot_id)
            if child and child["owner_id"] == user_id:
                cfg = db.get_config(bot_id)
                products = cfg.get("products", [])
                text = "محصولی ثبت نشده." if not products else "\n".join([f"{p.get('id')}. {h(p.get('name'))} | {h(p.get('price'))}" for p in products[:50]])
                bot.send_message(chat_id, text, reply_markup=manage_keyboard(bot_id))
            return
        if data.startswith("orders:"):
            bot_id = int(data.split(":", 1)[1])
            child = db.get_child_bot(bot_id)
            if child and child["owner_id"] == user_id:
                orders = db.list_orders(bot_id)
                text = "سفارشی ثبت نشده." if not orders else "\n".join([f"#{o['id']} | user:{o['user_id']} | {h(o['item'])} | {h(o['status'])}" for o in orders])
                bot.send_message(chat_id, text, reply_markup=manage_keyboard(bot_id))
            return
        if data.startswith("reset_webhook:"):
            bot_id = int(data.split(":", 1)[1])
            child = db.get_child_bot(bot_id)
            if child and child["owner_id"] == user_id:
                try:
                    set_child_webhook(child)
                    bot.send_message(chat_id, "وبهوک دوباره تنظیم شد ✅", reply_markup=manage_keyboard(bot_id))
                except Exception as exc:
                    bot.send_message(chat_id, f"خطا: {h(exc)}", reply_markup=manage_keyboard(bot_id))
            return
        return

    if "message" not in update:
        return
    msg = update["message"]
    chat_id = msg.get("chat", {}).get("id")
    user_id = int(msg.get("from", {}).get("id"))
    text = get_message_text(update)

    if text.startswith("/addpoints") and user_id == ADMIN_ID:
        parts = text.split()
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].lstrip("+-").isdigit():
            bot.send_message(chat_id, "فرمت درست:\n<code>/addpoints USER_ID AMOUNT</code>")
            return
        target_id = int(parts[1])
        amount = int(parts[2])
        new_balance = db.add_user_points(target_id, amount)
        bot.send_message(chat_id, f"انجام شد ✅\nکاربر: <code>{target_id}</code>\nتغییر امتیاز: <b>{amount}</b>\nموجودی جدید: <b>{new_balance}</b>")
        try:
            bot.send_message(target_id, f"حساب شما شارژ شد ✅\nامتیاز جدید: <b>{new_balance}</b>")
        except Exception:
            pass
        return

    if text.startswith("/start"):
        referral_added = process_referral_if_any(user_id, text)
        if not require_join_or_notify(bot, update):
            return
        extra = "\nزیرمجموعه‌گیری ثبت شد ✅" if referral_added else ""
        bot.send_message(chat_id, "سلام 👋\nبه ربات‌ساز خوش آمدی. از اینجا می‌تونی ربات خودت رو ثبت و از پنل مدیریت شخصی‌سازی کنی." + extra, reply_markup=main_menu())
        return


    if not require_join_or_notify(bot, update):
        return

    # دکمه‌های معمولی Reply Keyboard: هر دکمه به صورت متن وارد این بخش می‌شود.
    if text == "✅ عضو شدم":
        bot.send_message(chat_id, "عضویت تایید شد ✅\nاز منو استفاده کن:", reply_markup=main_menu())
        return
    if text == "🏠 منوی اصلی":
        db.clear_state(MASTER_SCOPE, user_id)
        bot.send_message(chat_id, "منوی اصلی:", reply_markup=main_menu())
        return
    if text in ["🔙 برگشت", "🔙 ربات‌های من"]:
        label, markup = my_bots_keyboard(user_id)
        bot.send_message(chat_id, label, reply_markup=markup)
        return
    if text == "🤖 ساخت ربات جدید":
        db.set_state(MASTER_SCOPE, user_id, "WAIT_TOKEN", {})
        bot.send_message(chat_id, "توکن رباتی که از @BotFather گرفتی را ارسال کن.\nنمونه: <code>123456:ABC...</code>")
        return
    if text == "📘 راهنما":
        bot.send_message(chat_id, "توکن رباتت را از @BotFather می‌گیری، اینجا ثبت می‌کنی، قالب را انتخاب می‌کنی و اگر امتیازت کافی باشد ربات ساخته می‌شود. برای امتیاز می‌توانی از پشتیبانی شارژ بگیری یا زیرمجموعه‌گیری کنی. توکن‌ها داخل گیت‌هاب قرار نمی‌گیرند.", reply_markup=main_menu())
        return
    if text in ["💰 امتیاز من", "🎁 زیرمجموعه‌گیری"]:
        bot.send_message(chat_id, points_status_text(bot, user_id), reply_markup=main_menu())
        return
    if text == "🛒 خرید امتیاز":
        try:
            if ADMIN_ID:
                bot.send_message(ADMIN_ID, f"درخواست خرید امتیاز\nکاربر: <code>{user_id}</code>\nنام: {h(msg.get('from', {}).get('first_name', ''))}\nیوزرنیم: @{h(msg.get('from', {}).get('username', ''))}")
        except Exception:
            pass
        bot.send_message(chat_id, buy_points_text(user_id), reply_markup=main_menu())
        return
    if text == "📦 ربات‌های من":
        label, markup = my_bots_keyboard(user_id)
        bot.send_message(chat_id, label, reply_markup=markup)
        return
    if text == "🧩 قالب‌ها":
        db.set_state(MASTER_SCOPE, user_id, "BROWSE_TEMPLATES", {"page": 0})
        bot.send_message(chat_id, "لیست قالب‌ها؛ برای ساخت واقعی اول دکمه 🤖 ساخت ربات جدید را بزن:", reply_markup=template_keyboard(0))
        return
    selected_child = find_owner_bot_by_button(user_id, text) if text.startswith("@") else None
    if selected_child:
        cfg = db.get_config(selected_child["id"])
        db.set_state(MASTER_SCOPE, user_id, "MANAGE_BOT", {"bot_id": selected_child["id"]})
        bot.send_message(chat_id, f"مدیریت @{h(selected_child['username'])}\nقالب: {h(cfg.get('template_name'))}", reply_markup=manage_keyboard(selected_child["id"]))
        return

    state = db.get_state(MASTER_SCOPE, user_id)
    if not state:
        bot.send_message(chat_id, "از منو انتخاب کن:", reply_markup=main_menu())
        return

    st = state["state"]
    data = state["data"]
    if st == "WAIT_TOKEN":
        token = text.strip()
        try:
            child_api = TelegramBot(token)
            me = child_api.get_me()
            if not me.get("is_bot"):
                raise ValueError("Not a bot token")
            db.set_state(MASTER_SCOPE, user_id, "WAIT_TEMPLATE", {"token": token, "username": me.get("username")})
            bot.send_message(chat_id, f"توکن تایید شد ✅\nربات: @{h(me.get('username'))}\nحالا قالب را انتخاب کن:", reply_markup=template_keyboard(0))
        except Exception:
            bot.send_message(chat_id, "توکن معتبر نیست. دوباره توکن ربات BotFather را بفرست یا /start بزن.")
        return

    if st in ["WAIT_TEMPLATE", "BROWSE_TEMPLATES"]:
        page = int(data.get("page", 0) or 0)
        if text == "بعدی ➡️":
            page += 1
            data["page"] = page
            db.set_state(MASTER_SCOPE, user_id, st, data)
            bot.send_message(chat_id, "قالب موردنظر را انتخاب کن:", reply_markup=template_keyboard(page))
            return
        if text == "⬅️ قبلی":
            page = max(0, page - 1)
            data["page"] = page
            db.set_state(MASTER_SCOPE, user_id, st, data)
            bot.send_message(chat_id, "قالب موردنظر را انتخاب کن:", reply_markup=template_keyboard(page))
            return

        template_id = parse_template_id_from_text(text)
        if not template_id:
            bot.send_message(chat_id, "از دکمه‌های قالب استفاده کن یا دکمه 🏠 منوی اصلی را بزن.", reply_markup=template_keyboard(page))
            return

        tpl = template_by_id(template_id)
        if st == "BROWSE_TEMPLATES":
            cost = template_points(template_id)
            bot.send_message(chat_id, f"قالب انتخابی: <b>{h(tpl['name'])}</b>\nهزینه ساخت: <b>{cost}</b> امتیاز\nبرای ساخت ربات با این قالب، اول دکمه 🤖 ساخت ربات جدید را بزن.", reply_markup=main_menu())
            return

        temp_token = data.get("token")
        username = data.get("username")
        if not temp_token or not username or not tpl:
            bot.send_message(chat_id, "اطلاعات ناقص است. دوباره شروع کن.", reply_markup=main_menu())
            db.clear_state(MASTER_SCOPE, user_id)
            return
        cost = template_points(template_id)
        if db.get_user_balance(user_id) < cost:
            bot.send_message(chat_id, insufficient_points_text(bot, user_id, template_id), reply_markup=main_menu())
            return
        if not db.spend_user_points(user_id, cost):
            bot.send_message(chat_id, insufficient_points_text(bot, user_id, template_id), reply_markup=main_menu())
            return
        secret = secrets.token_urlsafe(24)
        config = default_config(template_id)
        bot_id = db.create_child_bot(user_id, temp_token, username, template_id, tpl["title"], secret, config)
        child = db.get_child_bot(bot_id)
        try:
            set_child_webhook(child)
            status = "وبهوک هم تنظیم شد ✅"
        except Exception as exc:
            status = f"ربات ساخته شد ولی وبهوک تنظیم نشد: {h(exc)}"
        new_balance = db.get_user_balance(user_id)
        db.set_state(MASTER_SCOPE, user_id, "MANAGE_BOT", {"bot_id": bot_id})
        bot.send_message(chat_id, template_charged_text(username, tpl, cost, new_balance, status), reply_markup=manage_keyboard(bot_id))
        return

    if st == "MANAGE_BOT":
        bot_id = int(data.get("bot_id", 0) or 0)
        child = db.get_child_bot(bot_id) if bot_id else None
        if not child or child["owner_id"] != user_id:
            db.clear_state(MASTER_SCOPE, user_id)
            bot.send_message(chat_id, "دسترسی نامعتبر بود. دوباره از منو شروع کن.", reply_markup=main_menu())
            return
        cfg = db.get_config(bot_id)

        action_states = {
            "✏️ تغییر نام": ("WAIT_SET_TITLE", "نام جدید ربات را بفرست."),
            "📝 تغییر متن شروع": ("WAIT_SET_WELCOME", "متن شروع /start را بفرست."),
            "➕ افزودن محصول/خدمت": ("WAIT_ADD_PRODUCT", "محصول/خدمت را با این فرمت بفرست:\n<code>نام | قیمت | توضیحات</code>"),
            "🔗 تنظیم کانال مالک": ("WAIT_OWNER_CHANNEL", "آیدی کانال مالک را بفرست. نمونه: <code>@MyChannel</code>\nربات باید ادمین کانال باشد."),
            "📣 ارسال پیام به کانال مالک": ("WAIT_POST_CHANNEL", "متنی که می‌خواهی به کانال مالک ارسال شود را بفرست."),
        }
        if text in action_states:
            state_name, prompt = action_states[text]
            db.set_state(MASTER_SCOPE, user_id, state_name, {"bot_id": bot_id})
            bot.send_message(chat_id, prompt)
            return
        if text == "📦 لیست محصولات":
            products = cfg.get("products", [])
            result = "محصولی ثبت نشده." if not products else "\n".join([f"{p.get('id')}. {h(p.get('name'))} | {h(p.get('price'))}" for p in products[:50]])
            bot.send_message(chat_id, result, reply_markup=manage_keyboard(bot_id))
            return
        if text == "📋 سفارش‌ها":
            orders = db.list_orders(bot_id)
            result = "سفارشی ثبت نشده." if not orders else "\n".join([f"#{o['id']} | user:{o['user_id']} | {h(o['item'])} | {h(o['status'])}" for o in orders])
            bot.send_message(chat_id, result, reply_markup=manage_keyboard(bot_id))
            return
        if text == "🔄 تنظیم دوباره وبهوک":
            try:
                set_child_webhook(child)
                bot.send_message(chat_id, "وبهوک دوباره تنظیم شد ✅", reply_markup=manage_keyboard(bot_id))
            except Exception as exc:
                bot.send_message(chat_id, f"خطا: {h(exc)}", reply_markup=manage_keyboard(bot_id))
            return
        bot.send_message(chat_id, "از دکمه‌های مدیریت استفاده کن:", reply_markup=manage_keyboard(bot_id))
        return

    bot_id = int(data.get("bot_id", 0) or 0)
    child = db.get_child_bot(bot_id) if bot_id else None
    if not child or child["owner_id"] != user_id:
        db.clear_state(MASTER_SCOPE, user_id)
        bot.send_message(chat_id, "دسترسی نامعتبر بود. دوباره از منو شروع کن.", reply_markup=main_menu())
        return
    cfg = db.get_config(bot_id)

    if st == "WAIT_SET_TITLE":
        cfg["title"] = text[:80]
        db.save_config(bot_id, cfg)
        db.set_state(MASTER_SCOPE, user_id, "MANAGE_BOT", {"bot_id": bot_id})
        bot.send_message(chat_id, "نام تغییر کرد ✅", reply_markup=manage_keyboard(bot_id))
        return
    if st == "WAIT_SET_WELCOME":
        cfg["welcome"] = text[:1000]
        db.save_config(bot_id, cfg)
        db.set_state(MASTER_SCOPE, user_id, "MANAGE_BOT", {"bot_id": bot_id})
        bot.send_message(chat_id, "متن شروع تغییر کرد ✅", reply_markup=manage_keyboard(bot_id))
        return
    if st == "WAIT_ADD_PRODUCT":
        parts = [p.strip() for p in text.split("|", 2)]
        name = parts[0] if parts else "محصول"
        price = parts[1] if len(parts) > 1 else "قابل تنظیم"
        desc = parts[2] if len(parts) > 2 else ""
        products = cfg.setdefault("products", [])
        next_id = max([int(p.get("id", 0)) for p in products] + [0]) + 1
        products.append({"id": next_id, "name": name[:80], "price": price[:80], "description": desc[:500]})
        db.save_config(bot_id, cfg)
        db.set_state(MASTER_SCOPE, user_id, "MANAGE_BOT", {"bot_id": bot_id})
        bot.send_message(chat_id, "محصول اضافه شد ✅", reply_markup=manage_keyboard(bot_id))
        return
    if st == "WAIT_OWNER_CHANNEL":
        cfg["owner_channel"] = text.strip()
        db.save_config(bot_id, cfg)
        db.set_state(MASTER_SCOPE, user_id, "MANAGE_BOT", {"bot_id": bot_id})
        bot.send_message(chat_id, "کانال مالک ذخیره شد ✅", reply_markup=manage_keyboard(bot_id))
        return
    if st == "WAIT_POST_CHANNEL":
        channel = cfg.get("owner_channel")
        db.set_state(MASTER_SCOPE, user_id, "MANAGE_BOT", {"bot_id": bot_id})
        if not channel:
            bot.send_message(chat_id, "اول کانال مالک را تنظیم کن.", reply_markup=manage_keyboard(bot_id))
            return
        try:
            TelegramBot(child["token"]).send_message(channel, text)
            bot.send_message(chat_id, "پیام به کانال ارسال شد ✅", reply_markup=manage_keyboard(bot_id))
        except Exception as exc:
            bot.send_message(chat_id, f"ارسال نشد: {h(exc)}", reply_markup=manage_keyboard(bot_id))
        return


@app.post("/webhook/child/{bot_id}/{secret}")
async def child_webhook(bot_id: int, secret: str, request: Request) -> dict[str, bool]:
    child = db.get_child_bot_by_secret(bot_id, secret)
    if not child:
        raise HTTPException(status_code=404, detail="Bot not found")
    update = await request.json()
    try:
        handle_child_update(child, update)
    except Exception as exc:
        print("CHILD ERROR", child.get("id"), exc)
    return {"ok": True}


def handle_child_update(child: dict[str, Any], update: dict[str, Any]) -> None:
    bot = TelegramBot(child["token"])
    cfg = db.get_config(child["id"])
    user = user_from_update(update)
    if user:
        db.upsert_user(user)

    if "callback_query" in update:
        cq = update["callback_query"]
        data = cq.get("data", "")
        chat_id = cq.get("message", {}).get("chat", {}).get("id")
        msg_id = cq.get("message", {}).get("message_id")
        user_id = int(cq.get("from", {}).get("id"))
        bot.answer_callback_query(cq["id"])

        if data == "check_join":
            if require_join_or_notify(bot, update):
                bot.send_message(chat_id, cfg.get("welcome", "خوش آمدید"), reply_markup=child_main_menu(cfg))
            return
        if cfg.get("force_join_enabled", True) and not require_join_or_notify(bot, update):
            return

        if data == "child_home":
            bot.send_message(chat_id, cfg.get("welcome", "خوش آمدید"), reply_markup=child_main_menu(cfg))
            return
        if data == "child_products":
            bot.send_message(chat_id, "محصولات / خدمات:", reply_markup=child_products_keyboard(cfg))
            return
        if data == "child_support":
            bot.send_message(chat_id, cfg.get("support_text", "پیام پشتیبانی خود را بفرستید."))
            return
        if data == "child_ai":
            bot.send_message(chat_id, "سوالت را در پیام بعدی بفرست.")
            return
        if data == "child_balance":
            bot.send_message(chat_id, "موجودی نمایشی شما: ۰ امتیاز\nمدیر می‌تواند سیستم امتیاز را توسعه بدهد.")
            return
        if data.startswith("order:"):
            product_id = int(data.split(":", 1)[1])
            product = next((p for p in cfg.get("products", []) if int(p.get("id")) == product_id), None)
            if not product:
                bot.send_message(chat_id, "محصول پیدا نشد.")
                return
            order_id = db.add_order(child["id"], user_id, product.get("name", "محصول"), product.get("price", ""), product.get("description", ""))
            bot.send_message(chat_id, f"سفارش ثبت شد ✅\nکد سفارش: <b>{order_id}</b>\nمحصول: {h(product.get('name'))}\nقیمت: {h(product.get('price'))}")
            try:
                bot.send_message(child["owner_id"], f"سفارش جدید در @{h(child['username'])}\nکد: {order_id}\nکاربر: {user_id}\nمحصول: {h(product.get('name'))}")
            except Exception:
                pass
            return
        return

    if "message" not in update:
        return
    msg = update["message"]
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    user_id = int(msg.get("from", {}).get("id")) if msg.get("from") else 0
    text = get_message_text(update)

    # Group anti-link behavior for group manager template.
    if chat.get("type") in ["group", "supergroup"]:
        if cfg.get("kind") == "group_manager" and cfg.get("anti_link") and text and URL_RE.search(text):
            try:
                member = bot.get_chat_member(chat_id, user_id)
                if member.get("status") not in ["creator", "administrator"]:
                    bot.delete_message(chat_id, msg.get("message_id"))
                    bot.send_message(chat_id, "لینک غیرمجاز حذف شد.")
            except Exception:
                pass
        return

    if cfg.get("force_join_enabled", True) and not require_join_or_notify(bot, update):
        return

    # دکمه‌های معمولی ربات ساخته‌شده
    if text in ["✅ عضو شدم", "🏠 منوی اصلی", "🔙 برگشت"]:
        bot.send_message(chat_id, cfg.get("welcome", "خوش آمدید"), reply_markup=child_main_menu(cfg))
        return
    if text == "🛒 محصولات / خدمات":
        bot.send_message(chat_id, "محصولات / خدمات:", reply_markup=child_products_keyboard(cfg))
        return
    if text == "📩 پشتیبانی":
        bot.send_message(chat_id, cfg.get("support_text", "پیام پشتیبانی خود را بفرستید."), reply_markup=child_main_menu(cfg))
        return
    if text == "🤖 سوال از هوش مصنوعی":
        bot.send_message(chat_id, "سوالت را در پیام بعدی بفرست.", reply_markup=child_main_menu(cfg))
        return
    if text == "💰 امتیاز من":
        bot.send_message(chat_id, "موجودی نمایشی شما: ۰ امتیاز\nمدیر می‌تواند سیستم امتیاز را توسعه بدهد.", reply_markup=child_main_menu(cfg))
        return
    if text.startswith("🛒 "):
        selected_name = text[2:].split("|", 1)[0].strip()
        product = next((p for p in cfg.get("products", []) if str(p.get("name", "")).strip() == selected_name), None)
        if product:
            order_id = db.add_order(child["id"], user_id, product.get("name", "محصول"), product.get("price", ""), product.get("description", ""))
            bot.send_message(chat_id, f"سفارش ثبت شد ✅\nکد سفارش: <b>{order_id}</b>\nمحصول: {h(product.get('name'))}\nقیمت: {h(product.get('price'))}", reply_markup=child_main_menu(cfg))
            try:
                bot.send_message(child["owner_id"], f"سفارش جدید در @{h(child['username'])}\nکد: {order_id}\nکاربر: {user_id}\nمحصول: {h(product.get('name'))}")
            except Exception:
                pass
            return

    if text.startswith("/addpoints") and user_id == ADMIN_ID:
        parts = text.split()
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].lstrip("+-").isdigit():
            bot.send_message(chat_id, "فرمت درست:\n<code>/addpoints USER_ID AMOUNT</code>")
            return
        target_id = int(parts[1])
        amount = int(parts[2])
        new_balance = db.add_user_points(target_id, amount)
        bot.send_message(chat_id, f"انجام شد ✅\nکاربر: <code>{target_id}</code>\nتغییر امتیاز: <b>{amount}</b>\nموجودی جدید: <b>{new_balance}</b>")
        try:
            bot.send_message(target_id, f"حساب شما شارژ شد ✅\nامتیاز جدید: <b>{new_balance}</b>")
        except Exception:
            pass
        return

    if text.startswith("/start"):
        bot.send_message(chat_id, cfg.get("welcome", "خوش آمدید"), reply_markup=child_main_menu(cfg))
        return

    if text.startswith("/admin"):
        if user_id == int(child["owner_id"]):
            bot.send_message(chat_id, "مدیریت این ربات از داخل ربات‌ساز مادر انجام می‌شود. وارد ربات مادر شو و بخش ربات‌های من را بزن.")
        else:
            bot.send_message(chat_id, "دسترسی مدیریت نداری.")
        return

    kind = cfg.get("kind")
    if kind == "ai":
        bot.send_message(chat_id, ai_answer(text))
        return
    if kind in ["support", "custom_order", "booking", "hr", "classified", "form", "payment_receipt"]:
        order_id = db.add_order(child["id"], user_id, kind, "", text[:1000])
        bot.send_message(chat_id, f"درخواستت ثبت شد ✅\nکد پیگیری: <b>{order_id}</b>")
        try:
            bot.send_message(child["owner_id"], f"پیام/درخواست جدید در @{h(child['username'])}\nکد: {order_id}\nکاربر: {user_id}\nمتن:\n{h(text[:1500])}")
        except Exception:
            pass
        return
    if kind in ["copywriter", "caption_bank"]:
        bot.send_message(chat_id, "متن پیشنهادی نمونه:\n\n✨ همین امروز شروع کن! کیفیت بهتر، نتیجه بهتر، تجربه راحت‌تر. برای ثبت سفارش از منو اقدام کن.")
        return
    if kind in ["todo", "reminder", "accounting", "crm", "tracking", "invoice"]:
        order_id = db.add_order(child["id"], user_id, kind, "", text[:1000])
        bot.send_message(chat_id, f"ثبت شد ✅\nکد: <b>{order_id}</b>")
        return

    bot.send_message(chat_id, "از منو استفاده کن:", reply_markup=child_main_menu(cfg))
