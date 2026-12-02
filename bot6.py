import copy
import hashlib
import html
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import telebot
from flask import Flask, jsonify, request, send_file
from telebot.types import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    WebAppInfo,
)

# ====================================================
# 1. ENVIRONMENT CONFIG
# ====================================================
BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is required.")


def parse_int_env(name: str):
    val = (os.environ.get(name) or "").strip()
    if not val:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def parse_admin_ids():
    raw = (os.environ.get("ADMIN_IDS") or os.environ.get("ADMIN_ID") or "").strip()
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


ADMIN_IDS = parse_admin_ids()
DB_CHANNEL_ID = parse_int_env("DB_CHANNEL_ID") or parse_int_env("ARCHIVE_CHANNEL_ID")
SLIP_ARCHIVE_CHANNEL_ID = parse_int_env("SLIP_ARCHIVE_CHANNEL_ID")
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
KEEP_AWAKE_SECONDS = int(os.environ.get("KEEP_AWAKE_SECONDS", "240"))  # 4 minutes

MM_TZ = timezone(timedelta(hours=6, minutes=30))
BASE_DIR = Path(__file__).resolve().parent
LOCAL_DB_FILE = BASE_DIR / "kenbs1_db.json"
DB_BIO_PREFIX = "DB:"

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024  # 15 MB max slip image

BOT_USERNAME = ""
daily_members_log = {}
admin_states = {}
db_message_id = None
db_file_id = None
db_lock = threading.Lock()

keep_awake_info = {
    "status": "⏳ စတင်နေသည်...",
    "last_ping": "-",
    "count": 0,
}


def now_mm() -> datetime:
    return datetime.now(MM_TZ)


def today_mm_str() -> str:
    return now_mm().strftime("%Y-%m-%d")


def month_mm_str() -> str:
    return now_mm().strftime("%Y-%m")


def now_mm_str() -> str:
    return now_mm().strftime("%Y-%m-%d %I:%M %p")


def parse_ks(price_text) -> int:
    if isinstance(price_text, int):
        return price_text
    digits = re.sub(r"[^\d]", "", str(price_text or ""))
    return int(digits) if digits else 0


def fmt_ks(amount: int) -> str:
    return f"{int(amount):,} Ks"


# ====================================================
# 2. COLORED BUTTON HELPER
# ====================================================
class StyledButton(InlineKeyboardButton):
    def __init__(self, text, style=None, **kwargs):
        super().__init__(text, **kwargs)
        self._custom_style = style

    def to_dict(self):
        d = super().to_dict()
        if self._custom_style in ("primary", "success", "danger"):
            d["style"] = self._custom_style
        return d


# ====================================================
# 3. DATABASE SCHEMA & NO-PIN JSON CHANNEL STORAGE
# ====================================================
DEFAULT_POSTER_LINK = "https://t.me/+f6ZEADkKaZQwNmRl"

DEFAULT_DB = {
    "bot_open": True,
    "poster_link": DEFAULT_POSTER_LINK,
    "special_price": "2,000 Ks",
    "contacts": ["@moon_translate25", "@beststoryken"],
    "payments": [
        {"type": "KPay", "number": "09764199664", "name": "Min Zayar Oo"}
    ],
    "packages": {
        "1": {"label": "1 Movie", "price": "1,000 Ks", "links": [], "open": True},
        "10": {"label": "10 Movies", "price": "5,000 Ks", "links": [], "open": True},
        "20": {"label": "20 Movies", "price": "6,000 Ks", "links": [], "open": True},
        "30": {"label": "30 Movies", "price": "8,000 Ks", "links": [], "open": True},
    },
    "orders": [],
    "used_slips": {},
}

db_data = copy.deepcopy(DEFAULT_DB)


def normalize_packages(pkgs: dict) -> dict:
    fixed_pkgs = {}
    for k, v in pkgs.items():
        if not isinstance(v, dict):
            continue
        item = dict(v)
        item.setdefault("label", "1 Movie" if str(k) == "1" else f"{k} Movies")
        item.setdefault("price", "မသတ်မှတ်ရသေးပါ")
        item.setdefault("open", True)
        if "links" not in item:
            old_link = str(item.pop("link", "")).strip()
            item["links"] = [{"name": "", "url": old_link}] if old_link else []
        else:
            fixed_links = []
            for lk in item["links"]:
                if isinstance(lk, str) and lk.strip():
                    fixed_links.append({"name": "", "url": lk.strip()})
                elif isinstance(lk, dict) and lk.get("url"):
                    fixed_links.append({"name": str(lk.get("name", "")).strip(), "url": str(lk["url"]).strip()})
            item["links"] = fixed_links
        fixed_pkgs[str(k)] = item
    return fixed_pkgs


def normalize_db(loaded: dict) -> dict:
    base = copy.deepcopy(DEFAULT_DB)
    if not isinstance(loaded, dict):
        return base
    if "bot_open" in loaded:
        base["bot_open"] = bool(loaded["bot_open"])
    if isinstance(loaded.get("poster_link"), str) and loaded["poster_link"].strip():
        base["poster_link"] = loaded["poster_link"].strip()
    if isinstance(loaded.get("special_price"), str) and loaded["special_price"].strip():
        base["special_price"] = loaded["special_price"].strip()
    if isinstance(loaded.get("contacts"), list):
        base["contacts"] = [str(c).strip() for c in loaded["contacts"] if str(c).strip()]
    if isinstance(loaded.get("payments"), list):
        base["payments"] = loaded["payments"]
    if isinstance(loaded.get("packages"), dict) and loaded["packages"]:
        base["packages"] = normalize_packages(loaded["packages"])
    if isinstance(loaded.get("orders"), list):
        base["orders"] = loaded["orders"]
    if isinstance(loaded.get("used_slips"), dict):
        base["used_slips"] = loaded["used_slips"]
    return base


def write_local_db():
    try:
        LOCAL_DB_FILE.write_text(json.dumps(db_data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"Local DB write error: {e}", flush=True)


def parse_bio_meta(description: str):
    if not description:
        return None, None
    idx = description.find(DB_BIO_PREFIX)
    if idx == -1:
        return None, None
    raw = description[idx + len(DB_BIO_PREFIX):].strip()
    try:
        meta = json.loads(raw)
        return meta.get("m"), meta.get("f")
    except Exception:
        return None, None


def load_db():
    global db_data, db_message_id, db_file_id

    if LOCAL_DB_FILE.exists():
        try:
            loaded = json.loads(LOCAL_DB_FILE.read_text(encoding="utf-8"))
            db_data = normalize_db(loaded)
        except Exception as e:
            print(f"Local DB read error: {e}", flush=True)

    if not DB_CHANNEL_ID:
        write_local_db()
        return

    try:
        chat = bot.get_chat(DB_CHANNEL_ID)
        bio_msg_id, bio_file_id = parse_bio_meta(chat.description or "")

        if bio_file_id:
            file_info = bot.get_file(bio_file_id)
            raw_bytes = bot.download_file(file_info.file_path)
            loaded = json.loads(raw_bytes.decode("utf-8"))
            db_data = normalize_db(loaded)
            db_message_id = bio_msg_id
            db_file_id = bio_file_id
            write_local_db()
            print(
                f"Loaded JSON DB from Channel Bio (msg={db_message_id}, orders={len(db_data['orders'])}, slips={len(db_data['used_slips'])})",
                flush=True,
            )
            return

        if chat.pinned_message and chat.pinned_message.text:
            try:
                loaded = json.loads(chat.pinned_message.text)
                db_data = normalize_db(loaded)
                print("Migrated old pinned text DB to JSON file format.", flush=True)
            except Exception:
                pass
    except Exception as e:
        print(f"DB Load error: {e}", flush=True)

    save_db()


def save_db() -> bool:
    global db_message_id, db_file_id

    with db_lock:
        write_local_db()
        if not DB_CHANNEL_ID:
            return False

        payload = json.dumps(db_data, ensure_ascii=False, indent=2).encode("utf-8")
        caption = (
            f"🗄️ <b>VIP Bot JSON Database</b>\n"
            f"⚠️ <i>ဤဖိုင်ကို မဖျက်ပါနှင့် (Pin ထိုးရန်မလို)</i>\n"
            f"🤖 Bot: {'🟢 Open' if db_data['bot_open'] else '🔴 Closed'}\n"
            f"🧾 Orders: {len(db_data['orders'])} | Slips: {len(db_data['used_slips'])}\n"
            f"🕒 Updated: {now_mm_str()}"
        )

        new_file_id = None

        if db_message_id:
            try:
                bio = io.BytesIO(payload)
                bio.name = "kenbs1_db.json"
                bio.seek(0)
                res = bot.edit_message_media(
                    media=InputMediaDocument(bio, caption=caption, parse_mode="HTML"),
                    chat_id=DB_CHANNEL_ID,
                    message_id=db_message_id,
                )
                if hasattr(res, "document") and res.document:
                    new_file_id = res.document.file_id
            except Exception as e:
                if "message is not modified" in str(e).lower():
                    return True
                print(f"Edit DB file failed, sending new file: {e}", flush=True)
                db_message_id = None

        if not db_message_id or not new_file_id:
            try:
                bio = io.BytesIO(payload)
                bio.name = "kenbs1_db.json"
                bio.seek(0)
                sent = bot.send_document(
                    DB_CHANNEL_ID,
                    bio,
                    caption=caption,
                    parse_mode="HTML",
                    disable_notification=True,
                )
                db_message_id = sent.message_id
                new_file_id = sent.document.file_id
            except Exception as e:
                print(f"Send DB file error: {e}", flush=True)
                return False

        db_file_id = new_file_id
        bio_text = f'{DB_BIO_PREFIX}{json.dumps({"m": db_message_id, "f": db_file_id}, separators=(",", ":"))}'
        try:
            bot.set_chat_description(DB_CHANNEL_ID, bio_text)
        except Exception as e:
            if "not modified" not in str(e).lower():
                print(f"DB Bio update error: {e}", flush=True)
                return False
        return True


def find_order(order_id: str):
    for o in reversed(db_data.get("orders", [])):
        if o.get("order_id") == order_id:
            return o
    return None


# ====================================================
# 4. HELPERS & UI BUILDERS
# ====================================================
def is_admin(user_id: int) -> bool:
    return int(user_id) in ADMIN_IDS


def notify_admins(text: str, reply_markup=None, parse_mode="HTML"):
    for aid in ADMIN_IDS:
        try:
            bot.send_message(aid, text, parse_mode=parse_mode, reply_markup=reply_markup, disable_web_page_preview=True)
        except Exception as e:
            print(f"Admin notify error ({aid}): {e}", flush=True)


def send_photo_to_admins(image_bytes: bytes, caption: str, reply_markup=None, cached_file_id=None):
    for aid in ADMIN_IDS:
        try:
            if cached_file_id:
                bot.send_photo(aid, cached_file_id, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
            else:
                bio = io.BytesIO(image_bytes)
                bio.name = "payment_slip.jpg"
                sent = bot.send_photo(aid, bio, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
                if sent and sent.photo:
                    cached_file_id = sent.photo[-1].file_id
        except Exception as e:
            print(f"Admin photo send error ({aid}): {e}", flush=True)
    return cached_file_id


def update_slip_archive_caption(order: dict, status_label: str, admin_name: str):
    if not SLIP_ARCHIVE_CHANNEL_ID or not order.get("archive_msg_id"):
        return
    uname_part = f" (@{html.escape(order.get('username', ''))})" if order.get("username") else ""
    dup_line = "\n🚨 <b>DUPLICATE SLIP ALERT</b>" if order.get("is_duplicate") else ""
    caption = (
        f"🧾 <b>Slip Archive – #{order['order_id']}</b>{dup_line}\n\n"
        f"👤 <b>Customer:</b> {html.escape(order.get('user_name', 'Customer'))}{uname_part}\n"
        f"🆔 <b>User ID:</b> <code>{order['user_id']}</code>\n"
        f"🎬 <b>Package:</b> {html.escape(order.get('package_label', ''))}\n"
        f"💰 <b>ငွေပမာဏ:</b> <b>{fmt_ks(order.get('amount', 0))}</b>\n"
        f"📝 <b>မှတ်ချက်:</b> {html.escape(order.get('note') or '-')}\n"
        f"🕒 <b>အချိန်:</b> {order.get('created_at_str', '')}\n"
        f"📌 <b>Status:</b> {html.escape(status_label)} (by {html.escape(admin_name)})"
    )
    try:
        bot.edit_message_caption(
            caption=caption,
            chat_id=SLIP_ARCHIVE_CHANNEL_ID,
            message_id=order["archive_msg_id"],
            parse_mode="HTML",
        )
    except Exception as e:
        print(f"Archive caption update error: {e}", flush=True)


def get_user_display(user) -> str:
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    safe_name = html.escape(full_name) if full_name else "Customer"
    if user.username:
        return f"{safe_name} (@{html.escape(user.username)})"
    return safe_name


def get_sorted_pkg_keys():
    return sorted(db_data["packages"].keys(), key=lambda x: int(x) if str(x).isdigit() else 9999)


def format_payments_block() -> str:
    payments = db_data.get("payments", [])
    if not payments:
        return "💳 <b>ငွေလွှဲရန်:</b> Admin ထံ ဆက်သွယ်မေးမြန်းပါ။"
    lines = ["💳 <b>ငွေလွှဲရန် အကောင့်များ</b> <i>(နံပါတ်ကို နှိပ်၍ Copy ကူးနိုင်သည်)</i>"]
    for p in payments:
        p_type = html.escape(p.get("type", "Payment"))
        p_num = html.escape(p.get("number", ""))
        p_name = html.escape(p.get("name", ""))
        lines.append(f"📱 <b>{p_type}</b> – <code>{p_num}</code> ({p_name})")
    return "\n".join(lines)


def format_contacts_inline() -> str:
    contacts = db_data.get("contacts", [])
    return " / ".join(html.escape(c) for c in contacts) if contacts else f"@{BOT_USERNAME}"


def format_contacts_list() -> str:
    lines = [f"• {html.escape(c)}" for c in db_data.get("contacts", [])]
    if BOT_USERNAME:
        lines.append(f"• https://t.me/{BOT_USERNAME}")
    return "\n".join(lines)


def make_upload_url(user_id: int, user_name: str, pkg_key: str = "") -> str:
    params = {"uid": str(user_id), "name": user_name or "Customer"}
    if pkg_key:
        params["pkg"] = str(pkg_key)
    return f"{BASE_URL}/miniapp/upload?{urlencode(params)}"


def make_poster_button(style="primary"):
    link = (db_data.get("poster_link") or DEFAULT_POSTER_LINK).strip()
    if link.startswith("http"):
        return StyledButton("🎬 ရရှိနိုင်တဲ့ ဇာတ်လမ်း Poster များ", url=link, style=style)
    return None


def make_upload_button(user_id: int, user_name: str, pkg_key: str = ""):
    if BASE_URL.startswith("https://"):
        return StyledButton(
            "🧾 ငွေလွှဲပြေစာ ပို့ရန်",
            web_app=WebAppInfo(url=make_upload_url(user_id, user_name, pkg_key)),
            style="success",
        )
    return None


def get_main_buttons(user_id: int, user_name: str) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        label = pkg.get("label", f"{k} Movies")
        price = pkg.get("price", "")
        if pkg.get("open", True):
            markup.add(StyledButton(f"🎥 {label} – {price}", callback_data=f"pkg_{k}", style="primary"))
        else:
            markup.add(StyledButton(f"🔴 {label} – {price} (ယာယီပိတ်)", callback_data=f"pkg_{k}", style="danger"))

    poster_btn = make_poster_button(style="primary")
    if poster_btn:
        markup.add(poster_btn)

    upload_btn = make_upload_button(user_id, user_name)
    if upload_btn:
        markup.add(upload_btn)

    return markup


def get_closed_buttons():
    poster_btn = make_poster_button(style="success")
    if not poster_btn:
        return None
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(poster_btn)
    return markup


def build_closed_message() -> str:
    return (
        f"⚠️ <b>VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်</b>\n\n"
        f"<blockquote>"
        f"လက်ရှိတွင် VIP Member အသစ်လက်ခံခြင်းကို ခေတ္တယာယီပိတ်ထားပါသည်။\n"
        f"ပြန်လည်ဖွင့်လှစ်ချိန်တွင် အကြောင်းကြားပေးပါမည် ခင်ဗျာ 🙏\n\n"
        f"🎬 ပြန်မဖွင့်သေးခင် အောက်ပါခလုတ်ကို နှိပ်၍ <b>ရရှိနိုင်တဲ့ ဇာတ်လမ်း Poster များ</b> ကို ဝင်ရောက်ကြည့်ရှုထားနိုင်ပါသည်။"
        f"</blockquote>\n\n"
        f"📩 <b>ဆက်သွယ်ရန်:</b> {format_contacts_inline()}"
    )


def build_price_list_message(user) -> str:
    display_name = get_user_display(user)
    pkg_lines = []
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        label = html.escape(pkg.get("label", f"{k} Movies"))
        price = html.escape(pkg.get("price", ""))
        status_tag = "" if pkg.get("open", True) else " <i>(ယာယီပိတ်)</i>"
        pkg_lines.append(f"🎥 {label} – <b>{price}</b>{status_tag}")

    price_block = "\n".join(pkg_lines)
    special_price = html.escape(db_data.get("special_price", "2,000 Ks"))
    pay_block = format_payments_block()
    contacts_block = format_contacts_list()

    return (
        f"မင်္ဂလာပါ <b>{display_name}</b> ခင်ဗျာ 🙏\n\n"
        f"🎬 <b>VIP MEMBER PRICE LIST</b> 🎬\n\n"
        f"<blockquote>"
        f"📌 <b>VIP ဇာတ်ကားဈေးနှုန်းများ</b>\n"
        f"{price_block}\n\n"
        f"📍 <b>မှတ်ချက်:</b> အထူးဇာတ်ကားအချို့သည် <b>{special_price}</b> ကျသင့်နိုင်ပါသည်။"
        f"</blockquote>\n\n"
        f"<blockquote>{pay_block}</blockquote>\n\n"
        f"⚠️ <b>အရေးကြီးအသိပေးချက်</b>\n"
        f"ငွေလွှဲပြီးပါက အောက်ပါ <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်မှတစ်ဆင့် ပြေစာပုံ ပေးပို့ပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည်။\n\n"
        f"📩 <b>ဆက်သွယ်ရန်</b>\n"
        f"{contacts_block}"
    )


def get_order_action_buttons(order_id: str, amount: int) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        StyledButton(f"✅ Approve ({fmt_ks(amount)})", callback_data=f"ord:acc:{order_id}", style="success"),
        StyledButton("✏️ ငွေပြင်ပြီး Approve လုပ်မည်", callback_data=f"ord:edit:{order_id}", style="primary"),
        StyledButton("⚠️ Slip ပြန်ပို့ခိုင်းမည် (Reject)", callback_data=f"ord:rej:{order_id}", style="danger"),
    )
    return markup


def get_edit_amount_buttons(order_id: str) -> InlineKeyboardMarkup:
    # လက်ရှိ Package ဈေးနှုန်းများ + အထူးကားဈေးကို ခလုတ်အဖြစ် အလိုအလျောက် စုစည်းပေးမည်
    presets = set()
    for pkg in db_data["packages"].values():
        val = parse_ks(pkg.get("price", 0))
        if val > 0:
            presets.add(val)
    sp = parse_ks(db_data.get("special_price", 2000))
    if sp > 0:
        presets.add(sp)
    if not presets:
        presets = {1000, 2000, 5000, 6000, 8000}

    sorted_amts = sorted(presets)
    markup = InlineKeyboardMarkup(row_width=2)
    row_btns = [StyledButton(f"💰 {fmt_ks(a)}", callback_data=f"ord:setamt:{order_id}:{a}", style="success") for a in sorted_amts]
    for i in range(0, len(row_btns), 2):
        markup.add(*row_btns[i:i + 2])

    markup.add(StyledButton("✍️ ငွေပမာဏ ကိုယ်တိုင်ရိုက်ထည့်မည်", callback_data=f"ord:custom:{order_id}", style="primary"))
    markup.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data=f"ord:back:{order_id}", style="danger"))
    return markup


def extract_target_user_id(reply_msg):
    if reply_msg.forward_from:
        return reply_msg.forward_from.id
    text_to_search = reply_msg.text or reply_msg.caption or ""
    match = re.search(r"User ID:\s*(\d+)", text_to_search)
    return int(match.group(1)) if match else None


# ====================================================
# 5. REVENUE REPORT BUILDER (APPROVED ORDERS ONLY)
# ====================================================
def build_revenue_report_text() -> str:
    now = now_mm()
    today_date = now.date()
    today_str = today_date.strftime("%Y-%m-%d")
    this_month = today_date.strftime("%Y-%m")
    d7_start = today_date - timedelta(days=6)
    d15_start = today_date - timedelta(days=14)

    today_sum, today_cnt = 0, 0
    d7_sum, d7_cnt = 0, 0
    d15_sum, d15_cnt = 0, 0
    month_sum, month_cnt = 0, 0
    total_sum, total_cnt = 0, 0

    month_pkg_breakdown = {}
    recent_approved = []

    for o in db_data.get("orders", []):
        if o.get("status") != "approved":
            continue
        amt = int(o.get("amount", 0))
        o_date_str = o.get("approved_date") or o.get("date") or ""
        o_month_str = o_date_str[:7]

        total_sum += amt
        total_cnt += 1

        if o_date_str == today_str:
            today_sum += amt
            today_cnt += 1

        if o_month_str == this_month:
            month_sum += amt
            month_cnt += 1
            lbl = o.get("package_label") or "Other"
            pkg_stat = month_pkg_breakdown.setdefault(lbl, {"cnt": 0, "sum": 0})
            pkg_stat["cnt"] += 1
            pkg_stat["sum"] += amt

        try:
            d_obj = datetime.strptime(o_date_str, "%Y-%m-%d").date()
            if d_obj >= d7_start:
                d7_sum += amt
                d7_cnt += 1
            if d_obj >= d15_start:
                d15_sum += amt
                d15_cnt += 1
        except Exception:
            pass

        recent_approved.append(o)

    breakdown_lines = []
    for lbl, st in sorted(month_pkg_breakdown.items(), key=lambda x: x[1]["sum"], reverse=True):
        breakdown_lines.append(f"• {html.escape(lbl)}: {st['cnt']} ဦး – <b>{fmt_ks(st['sum'])}</b>")
    breakdown_block = "\n".join(breakdown_lines) if breakdown_lines else "• ယခုလ Approved စာရင်း မရှိသေးပါ"

    recent_lines = []
    for o in reversed(recent_approved[-5:]):
        recent_lines.append(
            f"• <code>{o['order_id']}</code> | {html.escape(o.get('user_name', '')[:16])} | <b>{fmt_ks(o.get('amount', 0))}</b>"
        )
    recent_block = "\n".join(recent_lines) if recent_lines else "• မရှိသေးပါ"

    return (
        f"📊 <b>VIP ဝင်ငွေစာရင်းချုပ် (@{BOT_USERNAME})</b>\n"
        f"<i>(Approve လုပ်ပြီးသား Order များကိုသာ ပေါင်းတွက်ထားသည်)</i>\n\n"
        f"<blockquote>"
        f"📅 <b>ယနေ့ ({today_str}):</b> {today_cnt} ဦး – <b>{fmt_ks(today_sum)}</b>\n"
        f"🗓️ <b>၇ ရက်စာ:</b> {d7_cnt} ဦး – <b>{fmt_ks(d7_sum)}</b>\n"
        f"🗓️ <b>၁၅ ရက်စာ:</b> {d15_cnt} ဦး – <b>{fmt_ks(d15_sum)}</b>\n"
        f"📆 <b>ယခုလစာ ({this_month}):</b> {month_cnt} ဦး – <b>{fmt_ks(month_sum)}</b>\n"
        f"💰 <b>စုစုပေါင်း (All Time):</b> {total_cnt} ဦး – <b>{fmt_ks(total_sum)}</b>"
        f"</blockquote>\n\n"
        f"📦 <b>ယခုလ Package အလိုက် ဝင်ငွေ:</b>\n{breakdown_block}\n\n"
        f"🧾 <b>နောက်ဆုံး Approved ၅ ခု:</b>\n{recent_block}"
    )


# ====================================================
# 6. WEB SERVER (UPLOAD SLIP MINI APP + AUTO KEEP-AWAKE)
# ====================================================
@app.route("/", methods=["GET", "HEAD"])
@app.route("/health", methods=["GET", "HEAD"])
def health():
    return f"VIP Bot (@{BOT_USERNAME}) is alive! ({now_mm_str()})", 200


@app.route("/miniapp/upload")
def miniapp_upload():
    html_path = BASE_DIR / "upload.html"
    if html_path.exists():
        return send_file(html_path)
    return "upload.html ဖိုင် မတွေ့ပါ။", 404


@app.route("/api/upload-config")
def api_upload_config():
    pkgs = []
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        pkgs.append({
            "key": str(k),
            "label": pkg.get("label", f"{k} Movies"),
            "price": pkg.get("price", ""),
            "open": bool(pkg.get("open", True)),
        })
        if str(k) == "1":
            pkgs.append({
                "key": "special",
                "label": "1 Movie (အထူးကား)",
                "price": db_data.get("special_price", "2,000 Ks"),
                "open": bool(pkg.get("open", True)),
            })

    return jsonify({
        "bot_open": bool(db_data.get("bot_open", True)),
        "payments": db_data.get("payments", []),
        "packages": pkgs,
    })


@app.route("/api/upload-slip", methods=["POST"])
def api_upload_slip():
    if not db_data.get("bot_open", True):
        return jsonify({"ok": False, "error": "VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။"}), 503

    slip_file = request.files.get("slip")
    if not slip_file:
        return jsonify({"ok": False, "error": "ငွေလွှဲပြေစာပုံ ရွေးချယ်ပေးပါ။"}), 400

    image_bytes = slip_file.read()
    if not image_bytes:
        return jsonify({"ok": False, "error": "ပုံဖိုင် ဖတ်မရပါ။ ပြန်ရွေးပေးပါ။"}), 400

    raw_uid = (request.form.get("user_id") or "").strip()
    if not raw_uid.isdigit():
        return jsonify({"ok": False, "error": "Telegram User ID မရရှိပါ။ Bot မှတစ်ဆင့် ပြန်ဖွင့်ပေးပါ။"}), 400
    user_id = int(raw_uid)

    user_name = (request.form.get("user_name") or "Customer").strip()
    username = (request.form.get("username") or "").strip()
    pkg_key = (request.form.get("package") or "1").strip()
    note = (request.form.get("note") or "").strip()

    if pkg_key == "special":
        one_pkg = db_data["packages"].get("1", {"open": True})
        if not one_pkg.get("open", True):
            return jsonify({"ok": False, "error": "ဤ Package ကို ယာယီပိတ်ထားပါသည်။"}), 400
        pkg_label = "1 Movie (အထူးကား)"
        pkg_price_str = db_data.get("special_price", "2,000 Ks")
    else:
        pkg = db_data["packages"].get(pkg_key)
        if not pkg:
            return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package မတွေ့ပါ။"}), 400
        if not pkg.get("open", True):
            return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package ကို ယာယီပိတ်ထားပါသည်။"}), 400
        pkg_label = pkg.get("label", f"{pkg_key} Movies")
        pkg_price_str = pkg.get("price", "")

    amount_ks = parse_ks(pkg_price_str)
    slip_hash = hashlib.sha256(image_bytes).hexdigest()
    now_str = now_mm_str()
    uname_part = f" (@{html.escape(username)})" if username else ""
    safe_name = html.escape(user_name)
    safe_note = html.escape(note) if note else "-"

    used_slips = db_data.setdefault("used_slips", {})
    prev_record = used_slips.get(slip_hash)

    if prev_record:
        prev_user = html.escape(str(prev_record.get("user", "Unknown")))
        prev_time = html.escape(str(prev_record.get("time", "Unknown")))
        prev_uid = prev_record.get("user_id", "")

        warn_cap = (
            f"🚨 <b>DUPLICATE SLIP (ပြေစာထပ်နေပါသည်)!</b> (@{BOT_USERNAME})\n\n"
            f"<blockquote>"
            f"👤 <b>လက်ရှိပို့သူ:</b> {safe_name}{uname_part}\n"
            f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
            f"🎬 <b>Package:</b> {html.escape(pkg_label)} ({fmt_ks(amount_ks)})\n"
            f"📝 <b>မှတ်ချက်:</b> {safe_note}\n\n"
            f"📌 <b>ယခင်ပို့ခဲ့သူ:</b> {prev_user} (<code>{prev_uid}</code>)\n"
            f"🕒 <b>ယခင်အချိန်:</b> {prev_time}"
            f"</blockquote>"
        )
        send_photo_to_admins(image_bytes, warn_cap)
        return jsonify({
            "ok": False,
            "error": f"ဤငွေလွှဲပြေစာကို ယခင်က အသုံးပြုပြီးသား ဖြစ်နေပါသည် ({prev_time})။ ငွေလွှဲအသစ်ဖြစ်ပါက ပြေစာအသစ် တင်ပေးပါ။",
        }), 409

    order_id = f"ORD-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"

    # 1. Send slip photo to Slip Archive Channel (if configured)
    archive_msg_id = None
    cached_file_id = None
    if SLIP_ARCHIVE_CHANNEL_ID:
        try:
            bio = io.BytesIO(image_bytes)
            bio.name = f"{order_id}.jpg"
            arch_cap = (
                f"🧾 <b>Slip Archive – #{order_id}</b>\n\n"
                f"👤 <b>Customer:</b> {safe_name}{uname_part}\n"
                f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
                f"🎬 <b>Package:</b> {html.escape(pkg_label)}\n"
                f"💰 <b>ငွေပမာဏ:</b> <b>{fmt_ks(amount_ks)}</b>\n"
                f"📝 <b>မှတ်ချက်:</b> {safe_note}\n"
                f"🕒 <b>အချိန်:</b> {now_str}\n"
                f"📌 <b>Status:</b> ⏳ PENDING"
            )
            sent_arch = bot.send_photo(SLIP_ARCHIVE_CHANNEL_ID, bio, caption=arch_cap, parse_mode="HTML")
            archive_msg_id = sent_arch.message_id
            if sent_arch.photo:
                cached_file_id = sent_arch.photo[-1].file_id
        except Exception as e:
            print(f"Slip Archive Channel send error: {e}", flush=True)

    # 2. Save order & slip hash in DB
    order_record = {
        "order_id": order_id,
        "user_id": user_id,
        "user_name": user_name,
        "username": username,
        "package_key": pkg_key,
        "package_label": pkg_label,
        "amount": amount_ks,
        "note": note,
        "status": "pending",
        "date": today_mm_str(),
        "approved_date": "",
        "created_at_str": now_str,
        "archive_msg_id": archive_msg_id,
        "is_duplicate": False,
    }
    db_data.setdefault("orders", []).append(order_record)
    if len(db_data["orders"]) > 2000:
        db_data["orders"] = db_data["orders"][-2000:]

    used_slips[slip_hash] = {
        "order_id": order_id,
        "user": user_name,
        "user_id": user_id,
        "package": pkg_label,
        "time": now_str,
    }
    if len(used_slips) > 2000:
        for old_k in list(used_slips.keys())[:-2000]:
            del used_slips[old_k]
    save_db()

    # 3. Send to all Admins with Approve (Amount) / Edit Amount / Reject buttons
    admin_cap = (
        f"🧾 <b>Payment Slip အသစ် – #{order_id}</b> (@{BOT_USERNAME})\n\n"
        f"<blockquote>"
        f"👤 <b>Customer:</b> {safe_name}{uname_part}\n"
        f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
        f"🎬 <b>Package:</b> {html.escape(pkg_label)}\n"
        f"💰 <b>ဈေးနှုန်း:</b> <b>{fmt_ks(amount_ks)}</b>\n"
        f"📝 <b>မှတ်ချက်:</b> {safe_note}\n"
        f"🕒 <b>အချိန်:</b> {now_str}"
        f"</blockquote>\n\n"
        f"💡 <i>(ဤပုံကို Reply ထောက်ပြီး Customer ဆီ စာ/ပုံ ပြန်ပို့နိုင်ပါသည်)</i>"
    )
    send_photo_to_admins(
        image_bytes,
        admin_cap,
        reply_markup=get_order_action_buttons(order_id, amount_ks),
        cached_file_id=cached_file_id,
    )

    # 4. Confirm to Customer
    try:
        bot.send_message(
            user_id,
            f"✅ <b>ငွေလွှဲပြေစာ လက်ခံရရှိပါပြီ!</b>\n\n"
            f"<blockquote>"
            f"🧾 <b>Order ID:</b> <code>{order_id}</code>\n"
            f"🎬 <b>Package:</b> {html.escape(pkg_label)} ({fmt_ks(amount_ks)})\n"
            f"📝 <b>မှတ်ချက်:</b> {safe_note}"
            f"</blockquote>\n\n"
            f"Admin စစ်ဆေးပြီး မကြာမီ အကြောင်းပြန်ပေးပါမည် ခင်ဗျာ 🙏",
            parse_mode="HTML",
        )
    except Exception as e:
        print(f"Customer confirm DM error: {e}", flush=True)

    return jsonify({"ok": True, "order_id": order_id})


def run_web():
    app.run(host="0.0.0.0", port=PORT, threaded=True, use_reloader=False)


def keep_awake_loop():
    time.sleep(20)
    if not BASE_URL.startswith("https://"):
        keep_awake_info["status"] = "⚠️ BASE_URL မထည့်ရသေးပါ"
        print("⚠️ Keep-Awake မလုပ်နိုင်ပါ: Render Environment တွင် BASE_URL ထည့်ပေးပါ။", flush=True)
        return

    ping_url = f"{BASE_URL}/health"
    print(f"✅ Auto Keep-Awake စတင်ပါပြီ: {ping_url} ({KEEP_AWAKE_SECONDS}s တစ်ခါ)", flush=True)

    while True:
        try:
            req = urllib.request.Request(ping_url, headers={"User-Agent": "KenBS1-KeepAwake/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                keep_awake_info["count"] += 1
                keep_awake_info["last_ping"] = now_mm_str()
                keep_awake_info["status"] = f"🟢 OK (HTTP {resp.status})"
                print(
                    f"💓 Keep-Awake Ping #{keep_awake_info['count']} OK -> HTTP {resp.status} ({keep_awake_info['last_ping']})",
                    flush=True,
                )
            time.sleep(KEEP_AWAKE_SECONDS)
        except Exception as e:
            keep_awake_info["status"] = "⚠️ Retry နေသည်"
            print(f"⚠️ Keep-Awake Ping Error: {e} (30s အကြာ ပြန်စမ်းမည်)", flush=True)
            time.sleep(30)


# ====================================================
# 7. ORDER FINALIZE HELPERS
# ====================================================
def finalize_order_approve(order: dict, final_amount: int, admin_user, call=None):
    order["amount"] = int(final_amount)
    order["status"] = "approved"
    order["approved_date"] = today_mm_str()
    order["handled_by"] = admin_user.id
    order["handled_at"] = now_mm_str()
    save_db()

    admin_name = f"{admin_user.first_name or ''} {admin_user.last_name or ''}".strip() or "Admin"
    update_slip_archive_caption(order, f"✅ APPROVED ({fmt_ks(final_amount)})", admin_name)

    try:
        bot.send_message(
            order["user_id"],
            f"🎉 <b>ဂုဏ်ယူပါတယ်ခင်ဗျာ!</b>\n\n"
            f"<blockquote>"
            f"🧾 <b>Order ID:</b> <code>{order['order_id']}</code>\n"
            f"🎬 <b>Package:</b> {html.escape(order.get('package_label', ''))}\n"
            f"💰 <b>အတည်ပြုငွေပမာဏ:</b> <b>{fmt_ks(final_amount)}</b>"
            f"</blockquote>\n\n"
            f"✅ လူကြီးမင်း၏ Payment Slip ကို Admin မှ စစ်ဆေးအတည်ပြုပြီးပါပြီ။\n"
            f"📢 မိမိရွေးချယ်ထားသော Package / ဇာတ်ကား Link တွင် Join Request နှိပ်ထားပေးပါဗျ 🙏",
            parse_mode="HTML",
        )
    except Exception as e:
        print(f"Approve DM error: {e}", flush=True)

    if call:
        bot.answer_callback_query(call.id, f"✅ {fmt_ks(final_amount)} ဖြင့် Approve ပြီးပါပြီ!", show_alert=True)
        suffix = f"\n\n✅ <b>APPROVED ({fmt_ks(final_amount)})</b> by {html.escape(admin_name)}"
        try:
            if call.message.photo:
                bot.edit_message_caption(
                    (call.message.caption or "") + suffix,
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                )
            else:
                bot.edit_message_text(
                    (call.message.text or "") + suffix,
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                )
        except Exception:
            pass


# ====================================================
# 8. ADMIN PANEL UI BUILDERS
# ====================================================
def build_admin_main_kb() -> InlineKeyboardMarkup:
    bot_on = db_data.get("bot_open", True)
    bot_label = "🤖 Bot အခြေအနေ : 🟢 ဖွင့်ထားသည် (နှိပ်၍ပိတ်ရန်)" if bot_on else "🤖 Bot အခြေအနေ : 🔴 ပိတ်ထားသည် (နှိပ်၍ဖွင့်ရန်)"
    bot_style = "success" if bot_on else "danger"

    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        StyledButton(bot_label, callback_data="adm:toggle_bot", style=bot_style),
        StyledButton("💰 ဝင်ငွေစာရင်းကြည့်ရန် (Report)", callback_data="adm:report", style="success"),
        StyledButton("📦 Package တစ်ခုချင်း အဖွင့် / အပိတ်", callback_data="adm:menu_pkg_toggles", style="primary"),
        StyledButton("🏷️ ဈေးနှုန်းနှင့် Package ပြင်ရန်", callback_data="adm:menu_prices", style="primary"),
        StyledButton("🔗 Channel Link, Poster Link & Contact", callback_data="adm:menu_links", style="primary"),
        StyledButton("💳 ငွေလွှဲအကောင့် စီမံရန်", callback_data="adm:menu_pays", style="primary"),
        StyledButton("📊 Setting အားလုံးကြည့်ရန်", callback_data="adm:status", style="primary"),
    )
    return markup


def build_cancel_kb() -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(StyledButton("❌ ပယ်ဖျက်မည်", callback_data="adm:cancel", style="danger"))
    return markup


def build_settings_summary_text() -> str:
    db_status = "✅ Channel Bio JSON (No Pin)" if (DB_CHANNEL_ID and db_file_id) else "⚠️ Local File (DB_CHANNEL_ID စစ်ပါ)"
    arch_status = "✅ ချိတ်ဆက်ပြီး" if SLIP_ARCHIVE_CHANNEL_ID else "⚠️ SLIP_ARCHIVE_CHANNEL_ID မထည့်ရသေးပါ"
    bot_status = "🟢 ဖွင့်ထားသည်" if db_data.get("bot_open", True) else "🔴 ယာယီပိတ်ထားသည်"
    poster_link = html.escape(db_data.get("poster_link") or DEFAULT_POSTER_LINK)
    ka_line = f"{keep_awake_info['status']} (Last: {keep_awake_info['last_ping']})"

    pay_lines = []
    for i, p in enumerate(db_data.get("payments", []), 1):
        pay_lines.append(f"  {i}. <b>{html.escape(p['type'])}</b> – <code>{html.escape(p['number'])}</code> ({html.escape(p['name'])})")
    pay_text = "\n".join(pay_lines) if pay_lines else "  မထည့်ရသေးပါ"

    pkg_lines = []
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        icon = "🟢" if pkg.get("open", True) else "🔴"
        label = html.escape(pkg.get("label", f"{k} Movies"))
        price = html.escape(pkg.get("price", ""))
        links = pkg.get("links", [])
        if not links:
            pkg_lines.append(f"{icon} <b>{label}:</b> {price}\n   🔗 Link မထည့်ရသေးပါ")
        else:
            l_strs = []
            for i, item in enumerate(links, 1):
                nm = f" ({html.escape(item['name'])})" if item.get("name") else ""
                l_strs.append(f"   {i}. 🔗{nm} {item['url']}")
            pkg_lines.append(f"{icon} <b>{label}:</b> {price}\n" + "\n".join(l_strs))

    return (
        f"⚙️ <b>လက်ရှိ Settings များ (@{BOT_USERNAME})</b>\n\n"
        f"🤖 <b>Bot Status:</b> {bot_status}\n"
        f"💓 <b>Keep-Awake:</b> {html.escape(ka_line)}\n"
        f"🗄️ <b>Database:</b> {db_status}\n"
        f"📸 <b>Slip Archive Channel:</b> {arch_status}\n"
        f"🧾 <b>Orders:</b> {len(db_data.get('orders', []))} | Slips: {len(db_data.get('used_slips', {}))}\n"
        f"🎬 <b>Poster Channel:</b> {poster_link}\n"
        f"⭐ <b>အထူးကားဈေး:</b> {html.escape(db_data.get('special_price', '2,000 Ks'))}\n"
        f"📩 <b>Contacts:</b> {format_contacts_inline()}\n\n"
        f"💳 <b>ငွေလွှဲအကောင့်များ:</b>\n{pay_text}\n\n"
        f"📦 <b>Package နှင့် Link များ:</b>\n" + "\n\n".join(pkg_lines)
    )


# ====================================================
# 9. CHANNEL JOIN REQUEST HANDLER
# ====================================================
@bot.chat_join_request_handler()
def handle_join_request(req):
    user = req.from_user
    chat = req.chat
    display_name = get_user_display(user)
    channel_title = html.escape(chat.title or "VIP Channel")
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

    daily_members_log.setdefault(today_mm_str(), set()).add(display_name)

    try:
        if not db_data.get("bot_open", True):
            bot.send_message(user.id, build_closed_message(), parse_mode="HTML", reply_markup=get_closed_buttons())
        else:
            bot.send_message(
                user.id,
                f"မင်္ဂလာပါ <b>{display_name}</b> ခင်ဗျာ 🙏\n\n"
                f"📢 <b>{channel_title}</b> သို့ Join Request ပေးပို့ထားတာကို တွေ့ရှိရပါသည်။\n\n"
                f"VIP ဝင်ရောက်ရန် အောက်ပါအကောင့်များသို့ ငွေလွှဲပြီး <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်မှတစ်ဆင့် ပြေစာပေးပို့ပေးပါဗျ။ Admin မှ စစ်ဆေးပြီး ချက်ချင်း Accept ပေးပါမည်။\n\n"
                f"<blockquote>{format_payments_block()}</blockquote>\n\n"
                f"📩 <b>ဆက်သွယ်ရန်:</b> {format_contacts_inline()}",
                parse_mode="HTML",
                reply_markup=get_main_buttons(user.id, full_name),
            )
    except Exception as e:
        print(f"Join request DM error: {e}", flush=True)

    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        StyledButton("✅ Accept (လက်ခံမည်)", callback_data=f"jr_acc_{chat.id}_{user.id}", style="success"),
        StyledButton("❌ Decline (ငြင်းမည်)", callback_data=f"jr_dec_{chat.id}_{user.id}", style="danger"),
    )
    notify_admins(
        f"🚪 <b>Channel Join Request အသစ်!</b> (@{BOT_USERNAME})\n\n"
        f"📢 Channel: <b>{channel_title}</b>\n"
        f"👤 Customer: {display_name}\n"
        f"🆔 User ID: <code>{user.id}</code>\n\n"
        f"💡 <i>(ငွေလွှဲပြေစာ စစ်ပြီးမှ Accept / Decline နှိပ်ပါ)</i>",
        reply_markup=markup,
    )


# ====================================================
# 10. ADMIN COMMANDS
# ====================================================
@bot.message_handler(commands=["myid"])
def cmd_myid(message):
    role = "👑 Admin" if is_admin(message.chat.id) else "👤 Customer"
    bot.reply_to(
        message,
        f"🆔 <b>သင့် Telegram ID:</b> <code>{message.chat.id}</code>\n📌 <b>အဆင့်:</b> {role}",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["admin"])
def cmd_admin(message):
    uid = message.chat.id
    if not ADMIN_IDS:
        ADMIN_IDS.add(uid)
    if not is_admin(uid):
        bot.reply_to(message, "⛔ ဤနေရာသည် Admin သီးသန့်ဖြစ်ပါသည်။")
        return

    admin_states.pop(uid, None)
    bot.reply_to(
        message,
        f"🛠️ <b>Admin ထိန်းချုပ်ခန်း (@{BOT_USERNAME})</b>\n\n"
        f"<blockquote>အောက်ပါခလုတ်များကို နှိပ်၍ ဝင်ငွေစာရင်းကြည့်ခြင်း၊ Bot/Package အဖွင့်အပိတ်၊ ဈေးနှုန်း၊ Link နှင့် ငွေလွှဲအကောင့်များကို စီမံနိုင်ပါသည်။</blockquote>",
        parse_mode="HTML",
        reply_markup=build_admin_main_kb(),
    )


@bot.message_handler(commands=["report"])
def cmd_report(message):
    if not is_admin(message.chat.id):
        return
    bot.reply_to(message, build_revenue_report_text(), parse_mode="HTML")


@bot.message_handler(commands=["cancel"])
def cmd_cancel(message):
    if is_admin(message.chat.id) and message.chat.id in admin_states:
        admin_states.pop(message.chat.id, None)
        bot.reply_to(message, "✅ လုပ်ဆောင်ချက်ကို ပယ်ဖျက်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())


@bot.message_handler(commands=["botopen"])
def cmd_bot_open(message):
    if not is_admin(message.chat.id):
        return
    db_data["bot_open"] = True
    save_db()
    bot.reply_to(message, "🟢 <b>Bot ကို ပြန်လည်ဖွင့်လှစ်ပြီးပါပြီ!</b>", parse_mode="HTML")


@bot.message_handler(commands=["botclose"])
def cmd_bot_close(message):
    if not is_admin(message.chat.id):
        return
    db_data["bot_open"] = False
    save_db()
    bot.reply_to(
        message,
        "🔴 <b>Bot ကို ခေတ္တယာယီပိတ်ထားပြီးပါပြီ။</b>\n(Customer များသည် Poster Channel Link ခလုတ်ကိုသာ တွေ့မြင်နိုင်ပါမည်)",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["togglepkg"])
def cmd_togglepkg(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or parts[1] not in db_data["packages"]:
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/togglepkg 10</code>", parse_mode="HTML")
        return
    k = parts[1]
    pkg = db_data["packages"][k]
    pkg["open"] = not pkg.get("open", True)
    save_db()
    status = "🟢 ဖွင့်လိုက်ပါပြီ" if pkg["open"] else "🔴 ယာယီပိတ်လိုက်ပါပြီ"
    bot.reply_to(message, f"📦 <b>{html.escape(pkg['label'])}</b> ကို {status}", parse_mode="HTML")


@bot.message_handler(commands=["setposterlink"])
def cmd_setposterlink(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().startswith("http"):
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/setposterlink https://t.me/+xxxxx</code>", parse_mode="HTML")
        return
    db_data["poster_link"] = parts[1].strip()
    save_db()
    bot.reply_to(
        message,
        f"🎬 Poster Channel Link ကို <b>{html.escape(db_data['poster_link'])}</b> သို့ ပြောင်းလဲပြီးပါပြီ!",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@bot.message_handler(commands=["sync"])
def cmd_sync(message):
    if not is_admin(message.chat.id):
        return
    load_db()
    bot.reply_to(message, "🔄 Database မှ Data အသစ်များကို ပြန်လည် Sync လုပ်ပြီးပါပြီ!")


@bot.message_handler(commands=["addpay"])
def cmd_addpay(message):
    if not is_admin(message.chat.id):
        return
    content = message.text[7:].strip()
    parts = [x.strip() for x in content.split("|")]
    if len(parts) < 3 or not parts[0] or not parts[1]:
        bot.reply_to(message, "⚠️ ဥပမာ -\n<code>/addpay Wave | 09764199664 | Min Zayar Oo</code>", parse_mode="HTML")
        return
    db_data.setdefault("payments", []).append({"type": parts[0], "number": parts[1], "name": parts[2]})
    save_db()
    bot.reply_to(
        message,
        f"💳 <b>{html.escape(parts[0])}</b> – <code>{html.escape(parts[1])}</code> ({html.escape(parts[2])})\nထည့်သွင်းပြီးပါပြီ!",
        parse_mode="HTML",
    )


@bot.message_handler(commands=["delpay"])
def cmd_delpay(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/delpay 1</code>", parse_mode="HTML")
        return
    idx = int(parts[1]) - 1
    payments = db_data.get("payments", [])
    if 0 <= idx < len(payments):
        removed = payments.pop(idx)
        save_db()
        bot.reply_to(message, f"🗑️ <b>{html.escape(removed['type'])}</b> ({html.escape(removed['number'])}) ကို ဖျက်ပြီးပါပြီ။", parse_mode="HTML")
    else:
        bot.reply_to(message, "❌ အဲဒီနံပါတ် မရှိပါ။ /settings နဲ့ ပြန်စစ်ပါ။")


@bot.message_handler(commands=["setprice"])
def cmd_setprice(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/setprice 10 5,000 Ks</code>", parse_mode="HTML")
        return
    pkg_key = parts[1]
    new_price = parts[2].strip()
    if pkg_key not in db_data["packages"]:
        label = "1 Movie" if pkg_key == "1" else f"{pkg_key} Movies"
        db_data["packages"][pkg_key] = {"label": label, "price": new_price, "links": [], "open": True}
    else:
        db_data["packages"][pkg_key]["price"] = new_price
    save_db()
    bot.reply_to(message, f"💰 <b>{pkg_key} Movie(s) ဈေးနှုန်း</b> ကို <b>{html.escape(new_price)}</b> သို့ ပြောင်းလဲပြီးပါပြီ!", parse_mode="HTML")


@bot.message_handler(commands=["setspecial"])
def cmd_setspecial(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/setspecial 2,000 Ks</code>", parse_mode="HTML")
        return
    db_data["special_price"] = parts[1].strip()
    save_db()
    bot.reply_to(message, f"⭐ အထူးကားဈေးနှုန်းကို <b>{html.escape(db_data['special_price'])}</b> သို့ ပြောင်းလဲပြီးပါပြီ!", parse_mode="HTML")


@bot.message_handler(commands=["setcontact"])
def cmd_setcontact(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/setcontact @moon_translate25, @beststoryken</code>", parse_mode="HTML")
        return
    db_data["contacts"] = [x.strip() for x in parts[1].split(",") if x.strip()]
    save_db()
    bot.reply_to(message, f"📩 Contact များကို <b>{format_contacts_inline()}</b> သို့ ပြောင်းလဲပြီးပါပြီ!", parse_mode="HTML")


@bot.message_handler(commands=["addlink", "setlink"])
def cmd_addlink(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split(maxsplit=2)
    if len(parts) < 3 or not parts[1].isdigit():
        bot.reply_to(
            message,
            "⚠️ ဥပမာ -\n<code>/addlink 10 https://t.me/+xxxxx</code>\nသို့မဟုတ် -\n<code>/addlink 10 Channel 1 | https://t.me/+xxxxx</code>",
            parse_mode="HTML",
        )
        return
    pkg_key = parts[1]
    rest = parts[2].strip()
    if "|" in rest:
        link_name, link_url = [x.strip() for x in rest.split("|", 1)]
    else:
        link_name, link_url = "", rest

    if pkg_key not in db_data["packages"]:
        label = "1 Movie" if pkg_key == "1" else f"{pkg_key} Movies"
        db_data["packages"][pkg_key] = {"label": label, "price": "မသတ်မှတ်ရသေးပါ", "links": [], "open": True}
    db_data["packages"][pkg_key]["links"].append({"name": link_name, "url": link_url})
    save_db()
    label = db_data["packages"][pkg_key]["label"]
    bot.reply_to(
        message,
        f"🔗 <b>{html.escape(label)}</b> ထဲသို့ Link ထည့်သွင်းပြီးပါပြီ!\n{html.escape(link_name) + ' - ' if link_name else ''}{link_url}",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


@bot.message_handler(commands=["dellink"])
def cmd_dellink(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split()
    if len(parts) < 3 or parts[1] not in db_data["packages"] or not parts[2].isdigit():
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/dellink 10 1</code>", parse_mode="HTML")
        return
    pkg_key = parts[1]
    idx = int(parts[2]) - 1
    links = db_data["packages"][pkg_key].get("links", [])
    if 0 <= idx < len(links):
        removed = links.pop(idx)
        save_db()
        bot.reply_to(
            message,
            f"🗑️ <b>{html.escape(db_data['packages'][pkg_key]['label'])}</b> မှ Link ({idx + 1}) ကို ဖျက်ပြီးပါပြီ။\n({removed['url']})",
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    else:
        bot.reply_to(message, "❌ အဲဒီ Link နံပါတ် မရှိပါ။ /settings နဲ့ ပြန်စစ်ပါ။")


@bot.message_handler(commands=["delpkg"])
def cmd_delpkg(message):
    if not is_admin(message.chat.id):
        return
    parts = message.text.split()
    if len(parts) < 2 or parts[1] not in db_data["packages"]:
        bot.reply_to(message, "⚠️ ဥပမာ - <code>/delpkg 30</code>", parse_mode="HTML")
        return
    pkg_key = parts[1]
    label = db_data["packages"][pkg_key].get("label", f"{pkg_key} Movies")
    del db_data["packages"][pkg_key]
    save_db()
    bot.reply_to(message, f"🗑️ <b>{html.escape(label)}</b> ကို ဖျက်ပြီးပါပြီ။", parse_mode="HTML")


@bot.message_handler(commands=["settings", "setting", "links", "payments"])
def cmd_settings(message):
    if not is_admin(message.chat.id):
        return
    bot.reply_to(message, build_settings_summary_text(), parse_mode="HTML", disable_web_page_preview=True)


@bot.message_handler(commands=["today"])
def cmd_today(message):
    if not is_admin(message.chat.id):
        return
    t_str = today_mm_str()
    members = daily_members_log.get(t_str, set())
    if not members:
        bot.reply_to(message, f"📅 ယနေ့ ({t_str}) ဝင်ရောက်လာသူ မရှိသေးပါ။")
    else:
        member_list = "\n".join(f"• {name}" for name in members)
        bot.reply_to(message, f"📅 <b>ယနေ့ ({t_str}) ဝင်ရောက်လာသူများ ({len(members)} ဦး):</b>\n\n{member_list}", parse_mode="HTML")


# ====================================================
# 11. CALLBACK HANDLER
# ====================================================
def render_pkg_toggles(call):
    markup = InlineKeyboardMarkup(row_width=1)
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        is_on = pkg.get("open", True)
        status = "🟢 ဖွင့်ထားသည်" if is_on else "🔴 ယာယီပိတ်"
        style = "success" if is_on else "danger"
        markup.add(StyledButton(f"{pkg['label']} – {pkg['price']} : {status}", callback_data=f"adm:toggle_pkg:{k}", style=style))
    markup.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
    bot.edit_message_text(
        "📦 <b>Package တစ်ခုချင်းစီ ယာယီအဖွင့် / အပိတ်</b>\n<i>(နှိပ်လိုက်ရုံဖြင့် ချက်ချင်းပြောင်းလဲမည်)</i>",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup,
    )


def render_prices_menu(call):
    markup = InlineKeyboardMarkup(row_width=1)
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        markup.add(StyledButton(f"✏️ {pkg['label']} ပြင်ရန် ({pkg['price']})", callback_data=f"adm:edit_price:{k}", style="primary"))
    markup.add(
        StyledButton(f"⭐ အထူးကားဈေး ပြင်ရန် ({db_data.get('special_price', '2,000 Ks')})", callback_data="adm:edit_special", style="primary"),
        StyledButton("➕ Package အသစ်ထည့်ရန်", callback_data="adm:add_pkg", style="success"),
        StyledButton("🗑️ Package ဖျက်ရန်", callback_data="adm:del_pkg_list", style="danger"),
        StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"),
    )
    bot.edit_message_text(
        "🏷️ <b>ဈေးနှုန်းနှင့် Package စီမံခန်း</b>",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup,
    )


def render_links_menu(call):
    markup = InlineKeyboardMarkup(row_width=1)
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        cnt = len(pkg.get("links", []))
        markup.add(StyledButton(f"🔗 {pkg['label']} Links ({cnt} ခု)", callback_data=f"adm:link_pkg:{k}", style="primary"))
    markup.add(
        StyledButton("🎬 Poster Channel Link ပြင်ရန်", callback_data="adm:edit_poster_link", style="success"),
        StyledButton("📩 ဆက်သွယ်ရန် Contact ပြင်ရန်", callback_data="adm:edit_contacts", style="success"),
        StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
    )
    bot.edit_message_text(
        "🔗 <b>Channel Link, Poster Link နှင့် Contact စီမံခန်း</b>",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup,
    )


def render_pkg_links_detail(call, pkg_key: str):
    pkg = db_data["packages"].get(pkg_key)
    if not pkg:
        render_links_menu(call)
        return
    links = pkg.get("links", [])
    lines = []
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(StyledButton(f"➕ {pkg['label']} ထဲ Link အသစ်ထည့်ရန်", callback_data=f"adm:add_link:{pkg_key}", style="success"))
    for i, item in enumerate(links):
        nm = item.get("name") or f"Link {i + 1}"
        lines.append(f"{i + 1}. <b>{html.escape(nm)}</b>: {item['url']}")
        markup.add(StyledButton(f"🗑️ ဖျက်ရန် – {i + 1}. {nm[:24]}", callback_data=f"adm:del_link:{pkg_key}:{i}", style="danger"))
    markup.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_links", style="primary"))
    body = "\n".join(lines) if lines else "Link မထည့်ရသေးပါ။"
    bot.edit_message_text(
        f"🔗 <b>{html.escape(pkg['label'])} – Channel Links</b>\n\n{body}",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup,
        disable_web_page_preview=True,
    )


def render_pays_menu(call):
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        StyledButton("➕ ငွေလွှဲအကောင့် အသစ်ထည့်ရန်", callback_data="adm:add_pay", style="success"),
        StyledButton("🗑️ ရှိပြီးသားအကောင့် ဖျက်ရန်", callback_data="adm:del_pay_list", style="danger"),
        StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"),
    )
    bot.edit_message_text(
        f"💳 <b>ငွေလွှဲအကောင့် စီမံခန်း</b>\n\n<blockquote>{format_payments_block()}</blockquote>",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        parse_mode="HTML",
        reply_markup=markup,
    )


@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    data = call.data
    user = call.from_user
    uid = user.id
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

    # --- Customer Package Buttons ---
    if data.startswith("pkg_"):
        if not db_data.get("bot_open", True) and not is_admin(uid):
            bot.answer_callback_query(call.id, "⚠️ VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
            bot.send_message(call.message.chat.id, build_closed_message(), parse_mode="HTML", reply_markup=get_closed_buttons())
            return

        pkg_key = data.split("_", 1)[1]
        if pkg_key not in db_data["packages"]:
            bot.answer_callback_query(call.id, "Package မတွေ့ပါ။")
            return

        pkg = db_data["packages"][pkg_key]
        if not pkg.get("open", True) and not is_admin(uid):
            bot.answer_callback_query(
                call.id,
                f"🔴 {pkg.get('label', 'ဤ Package')} ကို ခေတ္တယာယီပိတ်ထားပါသည်။ တခြား Package များကို ရွေးချယ်နိုင်ပါသည် 🙏",
                show_alert=True,
            )
            return

        bot.answer_callback_query(call.id)
        label = pkg.get("label", f"{pkg_key} Movies")
        price = pkg.get("price", "")
        links = pkg.get("links", [])
        pay_block = format_payments_block()
        special_price = html.escape(db_data.get("special_price", "2,000 Ks"))

        markup = InlineKeyboardMarkup(row_width=1)
        link_lines = []
        for i, item in enumerate(links, 1):
            url = item["url"]
            nm = item.get("name") or (f"Channel {i}" if len(links) > 1 else label)
            link_lines.append(f"🔗 <b>{html.escape(nm)}:</b> {url}")
            if url.startswith("http"):
                btn_text = f"🎬 {nm} ဝင်ကြည့်ရန်" if pkg_key == "1" else f"🔗 {nm} Join Request ရန်"
                markup.add(StyledButton(btn_text, url=url, style="primary"))

        upload_btn = make_upload_button(uid, full_name, pkg_key)
        if upload_btn:
            markup.add(upload_btn)

        if not links:
            msg_text = (
                f"🎬 <b>Package:</b> {html.escape(label)}\n"
                f"💰 <b>ကျသင့်ငွေ:</b> <b>{html.escape(price)}</b>\n\n"
                f"<blockquote>{pay_block}</blockquote>\n\n"
                f"👇 ငွေလွှဲပြီးပါက အောက်ပါ <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်ကို နှိပ်၍ ပြေစာပုံ တင်ပေးပါဗျ။\n"
                f"📩 <b>ဆက်သွယ်ရန်:</b> {format_contacts_inline()}"
            )
        elif pkg_key == "1":
            links_block = "\n".join(link_lines)
            msg_text = (
                f"🎬 <b>1 Movie ဇာတ်ကားစာရင်း (Catalog Channels)</b>\n"
                f"💰 <b>ဈေးနှုန်း:</b> {html.escape(price)} (အထူးကား {special_price})\n\n"
                f"<blockquote>"
                f"📌 <b>ကြည့်ရှုပုံအဆင့်ဆင့်</b>\n"
                f"1️⃣ အောက်ပါ Link မှတစ်ဆင့် ဇာတ်ကားစာရင်း Channel ထဲ ဝင်ကြည့်ပါ။\n"
                f"2️⃣ မိမိကြည့်လိုသော ဇာတ်ကား Link ကို နှိပ်ပြီး <b>Join Request</b> ပို့ထားပါ။\n"
                f"3️⃣ ငွေလွှဲပြီး <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်မှတစ်ဆင့် ပြေစာတင်ပေးပါဗျ။"
                f"</blockquote>\n\n"
                f"{links_block}\n\n"
                f"<blockquote>{pay_block}</blockquote>"
            )
        else:
            links_block = "\n".join(link_lines)
            msg_text = (
                f"🎬 <b>Package:</b> {html.escape(label)}\n"
                f"💰 <b>ကျသင့်ငွေ:</b> <b>{html.escape(price)}</b>\n\n"
                f"<blockquote>{pay_block}</blockquote>\n\n"
                f"📢 <b>Channel Join Request ပို့ထားရန် Link များ</b>\n"
                f"{links_block}\n\n"
                f"👇 ငွေလွှဲပြီးပါက အောက်ပါ <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်မှတစ်ဆင့် ပြေစာတင်ပေးပါဗျ။"
            )

        bot.send_message(
            call.message.chat.id,
            msg_text,
            parse_mode="HTML",
            reply_markup=markup if markup.keyboard else None,
            disable_web_page_preview=True,
        )
        return

    # --- Admin-Only Callbacks ---
    if not is_admin(uid):
        bot.answer_callback_query(call.id, "⛔ Admin သီးသန့်ဖြစ်ပါသည်။", show_alert=True)
        return

    # --- Order Approve / Edit Amount / Reject ---
    if data.startswith("ord:"):
        parts = data.split(":")
        action = parts[1]
        order_id = parts[2]
        order = find_order(order_id)
        if not order:
            bot.answer_callback_query(call.id, "❌ Order မှတ်တမ်း မတွေ့ပါ။", show_alert=True)
            return

        if action == "acc":
            if order.get("status") != "pending":
                bot.answer_callback_query(call.id, f"ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                return
            finalize_order_approve(order, order.get("amount", 0), user, call)
            return

        if action == "edit":
            if order.get("status") != "pending":
                bot.answer_callback_query(call.id, f"ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                return
            bot.answer_callback_query(call.id, "ငွေပမာဏအမှန်ကို ရွေးချယ်ပါ")
            bot.edit_message_reply_markup(
                call.message.chat.id,
                call.message.message_id,
                reply_markup=get_edit_amount_buttons(order_id),
            )
            return

        if action == "back":
            bot.answer_callback_query(call.id)
            bot.edit_message_reply_markup(
                call.message.chat.id,
                call.message.message_id,
                reply_markup=get_order_action_buttons(order_id, order.get("amount", 0)),
            )
            return

        if action == "setamt":
            if order.get("status") != "pending":
                bot.answer_callback_query(call.id, f"ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                return
            chosen_amt = int(parts[3])
            finalize_order_approve(order, chosen_amt, user, call)
            return

        if action == "custom":
            if order.get("status") != "pending":
                bot.answer_callback_query(call.id, f"ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                return
            admin_states[uid] = {
                "action": "approve_custom_amt",
                "order_id": order_id,
                "msg_chat_id": call.message.chat.id,
                "msg_id": call.message.message_id,
                "is_photo": bool(call.message.photo),
                "orig_caption": call.message.caption or call.message.text or "",
            }
            bot.answer_callback_query(call.id)
            bot.send_message(
                uid,
                f"✍️ Order <code>{order_id}</code> အတွက် အတည်ပြုမည့် <b>ငွေပမာဏ (ဂဏန်းသီးသန့်)</b> ရိုက်ထည့်ပေးပါ။\n\nဥပမာ – <code>3000</code>",
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return

        if action == "rej":
            if order.get("status") != "pending":
                bot.answer_callback_query(call.id, f"ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                return
            order["status"] = "rejected"
            order["handled_by"] = uid
            order["handled_at"] = now_mm_str()
            save_db()
            update_slip_archive_caption(order, "❌ REJECTED", full_name)
            try:
                bot.send_message(
                    order["user_id"],
                    "⚠️ <b>Admin မှ အကြောင်းကြားစာ</b>\n\n"
                    "လူကြီးမင်း ပေးပို့ထားသော Payment Slip ပုံမရှင်းလင်းပါသဖြင့် <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်မှတစ်ဆင့် ပြန်လည်ပေးပို့ပေးပါခင်ဗျာ 🙏",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            bot.answer_callback_query(call.id, "⚠️ ပြေစာပြန်ပို့ခိုင်းသည့်စာ ပို့ပြီးပါပြီ!")
            suffix = f"\n\n❌ <b>REJECTED</b> by {html.escape(full_name)}"
            try:
                if call.message.photo:
                    bot.edit_message_caption((call.message.caption or "") + suffix, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML")
                else:
                    bot.edit_message_text((call.message.text or "") + suffix, chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML")
            except Exception:
                pass
            return

    # --- Admin Panel Navigation ---
    if data.startswith("adm:"):
        if data in ("adm:main", "adm:cancel"):
            admin_states.pop(uid, None)
            bot.answer_callback_query(call.id)
            bot.edit_message_text(
                f"🛠️ <b>Admin ထိန်းချုပ်ခန်း (@{BOT_USERNAME})</b>\n\n"
                f"<blockquote>ပြင်ဆင်လိုသည့် ခလုတ်ကို အောက်တွင် ရွေးချယ်နှိပ်ပါ။</blockquote>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_admin_main_kb(),
            )
            return

        if data == "adm:report":
            bot.answer_callback_query(call.id)
            markup = InlineKeyboardMarkup(row_width=1)
            markup.add(
                StyledButton("🔄 စာရင်းပြန်စစ်မည် (Refresh)", callback_data="adm:report", style="success"),
                StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"),
            )
            try:
                bot.edit_message_text(
                    build_revenue_report_text(),
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=markup,
                )
            except Exception:
                pass
            return

        if data == "adm:toggle_bot":
            db_data["bot_open"] = not db_data.get("bot_open", True)
            save_db()
            msg = "🟢 Bot ဖွင့်လိုက်ပါပြီ" if db_data["bot_open"] else "🔴 Bot ယာယီပိတ်လိုက်ပါပြီ"
            bot.answer_callback_query(call.id, msg)
            bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=build_admin_main_kb())
            return

        if data == "adm:menu_pkg_toggles":
            bot.answer_callback_query(call.id)
            render_pkg_toggles(call)
            return

        if data.startswith("adm:toggle_pkg:"):
            k = data.split(":", 2)[2]
            if k in db_data["packages"]:
                db_data["packages"][k]["open"] = not db_data["packages"][k].get("open", True)
                save_db()
                state_txt = "🟢 ဖွင့်လိုက်ပါပြီ" if db_data["packages"][k]["open"] else "🔴 ယာယီပိတ်လိုက်ပါပြီ"
                bot.answer_callback_query(call.id, f"{db_data['packages'][k]['label']}: {state_txt}")
                render_pkg_toggles(call)
            return

        if data == "adm:menu_prices":
            bot.answer_callback_query(call.id)
            render_prices_menu(call)
            return

        if data.startswith("adm:edit_price:"):
            k = data.split(":", 2)[2]
            admin_states[uid] = {"action": "edit_price", "key": k}
            bot.answer_callback_query(call.id)
            label = db_data["packages"][k]["label"]
            bot.edit_message_text(
                f"✏️ <b>{html.escape(label)}</b> အတွက် ဈေးနှုန်းအသစ် ရိုက်ထည့်ပေးပါ။\n\nဥပမာ – <code>5,000 Ks</code>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return

        if data == "adm:edit_special":
            admin_states[uid] = {"action": "edit_special"}
            bot.answer_callback_query(call.id)
            bot.edit_message_text(
                "⭐ <b>အထူးကားဈေးနှုန်း</b> အသစ် ရိုက်ထည့်ပေးပါ။\n\nဥပမာ – <code>2,000 Ks</code>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return

        if data == "adm:add_pkg":
            admin_states[uid] = {"action": "add_pkg"}
            bot.answer_callback_query(call.id)
            bot.edit_message_text(
                "➕ <b>Package အသစ်ထည့်ရန်</b>\n\n"
                "အောက်ပါပုံစံအတိုင်း <code>|</code> ခံပြီး ပို့ပေးပါ-\n"
                "<code>ကားအရေအတွက် | ဈေးနှုန်း</code>\n\n"
                "ဥပမာ – <code>40 | 10,000 Ks</code>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return

        if data == "adm:del_pkg_list":
            bot.answer_callback_query(call.id)
            markup = InlineKeyboardMarkup(row_width=1)
            for k in get_sorted_pkg_keys():
                pkg = db_data["packages"][k]
                markup.add(StyledButton(f"🗑️ ဖျက်ရန် – {pkg['label']} ({pkg['price']})", callback_data=f"adm:del_pkg:{k}", style="danger"))
            markup.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_prices", style="primary"))
            bot.edit_message_text(
                "🗑️ <b>ဖျက်လိုသော Package ကို နှိပ်ပါ</b>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return

        if data.startswith("adm:del_pkg:"):
            k = data.split(":", 2)[2]
            if k in db_data["packages"]:
                del db_data["packages"][k]
                save_db()
                bot.answer_callback_query(call.id, "✅ Package ဖျက်ပြီးပါပြီ။", show_alert=True)
            render_prices_menu(call)
            return

        if data == "adm:menu_links":
            bot.answer_callback_query(call.id)
            render_links_menu(call)
            return

        if data.startswith("adm:link_pkg:"):
            k = data.split(":", 2)[2]
            bot.answer_callback_query(call.id)
            render_pkg_links_detail(call, k)
            return

        if data.startswith("adm:add_link:"):
            k = data.split(":", 2)[2]
            admin_states[uid] = {"action": "add_link", "key": k}
            bot.answer_callback_query(call.id)
            label = db_data["packages"][k]["label"]
            bot.edit_message_text(
                f"➕ <b>{html.escape(label)}</b> ထဲ Link အသစ်ထည့်ရန်\n\n"
                f"Link တိုက်ရိုက်ပို့နိုင်သလို နာမည်ပါတွဲထည့်ချင်ရင် <code>|</code> ခံပြီး ပို့ပါ-\n"
                f"• <code>https://t.me/+xxxxx</code>\n"
                f"• <code>Channel 1 | https://t.me/+xxxxx</code>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return

        if data.startswith("adm:del_link:"):
            _, _, k, idx_s = data.split(":")
            idx = int(idx_s)
            links = db_data["packages"].get(k, {}).get("links", [])
            if 0 <= idx < len(links):
                links.pop(idx)
                save_db()
                bot.answer_callback_query(call.id, "✅ Link ဖျက်ပြီးပါပြီ။", show_alert=True)
            render_pkg_links_detail(call, k)
            return

        if data == "adm:edit_poster_link":
            admin_states[uid] = {"action": "edit_poster_link"}
            bot.answer_callback_query(call.id)
            cur = html.escape(db_data.get("poster_link") or DEFAULT_POSTER_LINK)
            bot.edit_message_text(
                f"🎬 <b>Poster Channel Link ပြင်ရန်</b>\n"
                f"လက်ရှိ Link: <code>{cur}</code>\n\n"
                f"Link အသစ်ကို Paste ချပြီး ပေးပို့ပါ (ဥပမာ – <code>https://t.me/+xxxxx</code>)",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
                disable_web_page_preview=True,
            )
            return

        if data == "adm:edit_contacts":
            admin_states[uid] = {"action": "edit_contacts"}
            bot.answer_callback_query(call.id)
            bot.edit_message_text(
                f"📩 <b>ဆက်သွယ်ရန် Contact ပြင်ရန်</b>\n"
                f"လက်ရှိ: {format_contacts_inline()}\n\n"
                f"ကော်မာ (<code>,</code>) ခံပြီး ရိုက်ထည့်ပေးပါ-\n"
                f"ဥပမာ – <code>@moon_translate25, @beststoryken</code>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return

        if data == "adm:menu_pays":
            bot.answer_callback_query(call.id)
            render_pays_menu(call)
            return

        if data == "adm:add_pay":
            admin_states[uid] = {"action": "add_pay"}
            bot.answer_callback_query(call.id)
            bot.edit_message_text(
                "➕ <b>ငွေလွှဲအကောင့် အသစ်ထည့်ရန်</b>\n\n"
                "အောက်ပါပုံစံအတိုင်း <code>|</code> ခံပြီး ပို့ပေးပါ-\n"
                "<code>Payအမျိုးအစား | ဖုန်းနံပါတ် | အကောင့်နာမည်</code>\n\n"
                "ဥပမာ – <code>Wave | 09123456789 | Min Zayar Oo</code>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return

        if data == "adm:del_pay_list":
            bot.answer_callback_query(call.id)
            markup = InlineKeyboardMarkup(row_width=1)
            for i, p in enumerate(db_data.get("payments", [])):
                markup.add(StyledButton(f"🗑️ {p['type']} – {p['number']} ({p['name']})", callback_data=f"adm:del_pay:{i}", style="danger"))
            markup.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_pays", style="primary"))
            bot.edit_message_text(
                "🗑️ <b>ဖျက်လိုသော ငွေလွှဲအကောင့်ကို နှိပ်ပါ</b>",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=markup,
            )
            return

        if data.startswith("adm:del_pay:"):
            idx = int(data.split(":", 2)[2])
            pays = db_data.get("payments", [])
            if 0 <= idx < len(pays):
                pays.pop(idx)
                save_db()
                bot.answer_callback_query(call.id, "✅ ငွေလွှဲအကောင့် ဖျက်ပြီးပါပြီ။", show_alert=True)
            render_pays_menu(call)
            return

        if data == "adm:status":
            bot.answer_callback_query(call.id)
            markup = InlineKeyboardMarkup(row_width=1)
            markup.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
            bot.edit_message_text(
                build_settings_summary_text(),
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                parse_mode="HTML",
                reply_markup=markup,
                disable_web_page_preview=True,
            )
            return

    # --- Join Request Accept / Decline ---
    if data.startswith("jr_acc_"):
        parts = data.split("_")
        chat_id, target_id = int(parts[2]), int(parts[3])
        try:
            bot.approve_chat_join_request(chat_id, target_id)
            try:
                bot.send_message(
                    target_id,
                    "🎉 <b>ဂုဏ်ယူပါတယ်ခင်ဗျာ!</b>\n\n"
                    "✅ လူကြီးမင်း၏ VIP Channel Join Request ကို Admin မှ လက်ခံ (Accept) ပေးလိုက်ပါပြီ။ ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီဗျ 🙏",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            bot.answer_callback_query(call.id, "✅ Channel ထဲ လက်ခံပြီးပါပြီ!")
            bot.edit_message_text(
                (call.message.text or "") + "\n\n✅ [Admin မှ Channel ထဲ လက်ခံပြီးပါပြီ]",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
        except Exception as e:
            bot.answer_callback_query(call.id, f"Accept မရပါ: {e}", show_alert=True)
        return

    if data.startswith("jr_dec_"):
        parts = data.split("_")
        chat_id, target_id = int(parts[2]), int(parts[3])
        try:
            bot.decline_chat_join_request(chat_id, target_id)
            try:
                bot.send_message(
                    target_id,
                    "⚠️ <b>Admin မှ အကြောင်းကြားစာ</b>\n\n"
                    "လူကြီးမင်း၏ Channel Join Request ကို ငြင်းပယ်ထားပါသည်။ ငွေလွှဲပြေစာ (Payment Slip) ပေးပို့ပြီးမှ ပြန်လည် Join Request နှိပ်ပေးပါခင်ဗျာ 🙏",
                    parse_mode="HTML",
                )
            except Exception:
                pass
            bot.answer_callback_query(call.id, "❌ ငြင်းပယ်ပြီးပါပြီ!")
            bot.edit_message_text(
                (call.message.text or "") + "\n\n❌ [Admin မှ ငြင်းပယ်ပြီးပါပြီ]",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
            )
        except Exception as e:
            bot.answer_callback_query(call.id, f"Decline မရပါ: {e}", show_alert=True)
        return


# ====================================================
# 12. /start & /help
# ====================================================
@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    user = message.from_user
    display_name = get_user_display(user)
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
    daily_members_log.setdefault(today_mm_str(), set()).add(display_name)

    if not db_data.get("bot_open", True) and not is_admin(message.chat.id):
        bot.reply_to(message, build_closed_message(), parse_mode="HTML", reply_markup=get_closed_buttons())
        return

    if not is_admin(message.chat.id):
        notify_admins(
            f"🔔 <b>Customer အသစ် (@{BOT_USERNAME})</b>\n"
            f"👤 အမည်: {display_name}\n"
            f"🆔 User ID: <code>{user.id}</code>"
        )

    bot.reply_to(
        message,
        build_price_list_message(user),
        parse_mode="HTML",
        reply_markup=get_main_buttons(user.id, full_name),
        disable_web_page_preview=True,
    )


# ====================================================
# 13. DIRECT MEDIA HANDLER (GUIDE TO MINI APP + ADMIN REPLY)
# ====================================================
@bot.message_handler(content_types=["photo", "document"])
def handle_media(message):
    user = message.from_user
    uid = message.chat.id
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

    if is_admin(uid):
        if message.reply_to_message:
            target_id = extract_target_user_id(message.reply_to_message)
            if target_id:
                cap = html.escape(message.caption or "")
                try:
                    if message.photo:
                        bot.send_photo(target_id, message.photo[-1].file_id, caption=f"📩 <b>Admin မှ အကြောင်းကြားစာ</b>\n\n{cap}", parse_mode="HTML")
                    elif message.document:
                        bot.send_document(target_id, message.document.file_id, caption=f"📩 <b>Admin မှ အကြောင်းကြားစာ</b>\n\n{cap}", parse_mode="HTML")
                    bot.reply_to(message, "✅ Customer ဆီသို့ ပုံ/ဖိုင် ပို့ပြီးပါပြီ။")
                except Exception as e:
                    bot.reply_to(message, f"❌ ပို့မရပါ: {e}")
        return

    if not db_data.get("bot_open", True):
        bot.reply_to(message, build_closed_message(), parse_mode="HTML", reply_markup=get_closed_buttons())
        return

    upload_btn = make_upload_button(uid, full_name)
    if upload_btn:
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(upload_btn)
        bot.reply_to(
            message,
            "⚠️ <b>ငွေလွှဲပြေစာ ပေးပို့ရန်</b>\n\n"
            "<blockquote>ငွေလွှဲပြေစာ (Payment Slip) ကို Chat ထဲ တိုက်ရိုက်မပို့ဘဲ အောက်ပါ <b>\"🧾 ငွေလွှဲပြေစာ ပို့ရန်\"</b> ခလုတ်ကို နှိပ်၍ Package ရွေးချယ်တင်ပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည် 🙏</blockquote>",
            parse_mode="HTML",
            reply_markup=kb,
        )
        return

    bot.reply_to(message, "⚠️ BASE_URL မသတ်မှတ်ရသေးပါ။ Admin ထံ ဆက်သွယ်ပေးပါ။")


# ====================================================
# 14. TEXT HANDLER (ADMIN INPUTS + REPLY + CUSTOMER MSG)
# ====================================================
def process_admin_state(message) -> bool:
    uid = message.chat.id
    state = admin_states.get(uid)
    if not state:
        return False

    text = (message.text or "").strip()
    if not text:
        bot.reply_to(message, "⚠️ စာသားရိုက်ထည့်ပေးပါ။")
        return True

    action = state["action"]

    if action == "approve_custom_amt":
        amt = parse_ks(text)
        if amt <= 0:
            bot.reply_to(message, "⚠️ ဂဏန်းသီးသန့် ရိုက်ထည့်ပေးပါ (ဥပမာ – <code>3000</code>)။", parse_mode="HTML")
            return True
        order = find_order(state["order_id"])
        admin_states.pop(uid, None)
        if not order or order.get("status") != "pending":
            bot.reply_to(message, "⚠️ Order မတွေ့ပါ (သို့မဟုတ်) လုပ်ဆောင်ပြီးသား ဖြစ်နေပါသည်။")
            return True
        finalize_order_approve(order, amt, message.from_user)
        admin_name = f"{message.from_user.first_name or ''} {message.from_user.last_name or ''}".strip() or "Admin"
        suffix = f"\n\n✅ <b>APPROVED ({fmt_ks(amt)})</b> by {html.escape(admin_name)}"
        try:
            if state.get("is_photo"):
                bot.edit_message_caption(
                    state.get("orig_caption", "") + suffix,
                    chat_id=state["msg_chat_id"],
                    message_id=state["msg_id"],
                    parse_mode="HTML",
                )
            else:
                bot.edit_message_text(
                    state.get("orig_caption", "") + suffix,
                    chat_id=state["msg_chat_id"],
                    message_id=state["msg_id"],
                    parse_mode="HTML",
                )
        except Exception:
            pass
        bot.reply_to(
            message,
            f"✅ Order <code>{order['order_id']}</code> ကို <b>{fmt_ks(amt)}</b> ဖြင့် Approve ပြီး စာရင်းသွင်းပြီးပါပြီ!",
            parse_mode="HTML",
        )
        return True

    if action == "edit_price":
        k = state["key"]
        db_data["packages"][k]["price"] = text
        admin_states.pop(uid, None)
        save_db()
        bot.reply_to(
            message,
            f"✅ <b>{html.escape(db_data['packages'][k]['label'])}</b> ဈေးနှုန်းကို <b>{html.escape(text)}</b> သို့ ပြောင်းလဲပြီးပါပြီ။",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    if action == "edit_special":
        db_data["special_price"] = text
        admin_states.pop(uid, None)
        save_db()
        bot.reply_to(
            message,
            f"✅ အထူးကားဈေးနှုန်းကို <b>{html.escape(text)}</b> သို့ ပြောင်းလဲပြီးပါပြီ။",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    if action == "add_pkg":
        parts = [x.strip() for x in text.split("|", 1)]
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1]:
            bot.reply_to(message, "⚠️ ပုံစံမှားနေပါသည်။ ဥပမာ – <code>40 | 10,000 Ks</code>", parse_mode="HTML")
            return True
        k, price = parts[0], parts[1]
        label = "1 Movie" if k == "1" else f"{k} Movies"
        db_data["packages"][k] = {"label": label, "price": price, "links": [], "open": True}
        admin_states.pop(uid, None)
        save_db()
        bot.reply_to(
            message,
            f"✅ <b>{html.escape(label)} – {html.escape(price)}</b> Package အသစ်ထည့်ပြီးပါပြီ။",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    if action == "add_link":
        k = state["key"]
        if "|" in text:
            name_p, url_p = [x.strip() for x in text.split("|", 1)]
        else:
            name_p, url_p = "", text
        db_data["packages"][k]["links"].append({"name": name_p, "url": url_p})
        admin_states.pop(uid, None)
        save_db()
        bot.reply_to(
            message,
            f"✅ <b>{html.escape(db_data['packages'][k]['label'])}</b> ထဲသို့ Link အသစ်ထည့်ပြီးပါပြီ။",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    if action == "edit_poster_link":
        if not text.startswith("http"):
            bot.reply_to(message, "⚠️ Link အမှန် (<code>https://t.me/...</code>) ရိုက်ထည့်ပေးပါ။", parse_mode="HTML")
            return True
        db_data["poster_link"] = text
        admin_states.pop(uid, None)
        save_db()
        bot.reply_to(
            message,
            f"✅ Poster Channel Link ကို <b>{html.escape(text)}</b> သို့ ပြောင်းလဲပြီးပါပြီ။",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
            disable_web_page_preview=True,
        )
        return True

    if action == "edit_contacts":
        db_data["contacts"] = [x.strip() for x in text.split(",") if x.strip()]
        admin_states.pop(uid, None)
        save_db()
        bot.reply_to(
            message,
            f"✅ Contact များကို <b>{format_contacts_inline()}</b> သို့ ပြောင်းလဲပြီးပါပြီ။",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    if action == "add_pay":
        parts = [x.strip() for x in text.split("|")]
        if len(parts) < 3 or not parts[0] or not parts[1]:
            bot.reply_to(message, "⚠️ ပုံစံမှားနေပါသည်။ ဥပမာ – <code>Wave | 09123456789 | Min Zayar Oo</code>", parse_mode="HTML")
            return True
        db_data.setdefault("payments", []).append({"type": parts[0], "number": parts[1], "name": parts[2]})
        admin_states.pop(uid, None)
        save_db()
        bot.reply_to(
            message,
            f"✅ ငွေလွှဲအကောင့် အသစ်ထည့်ပြီးပါပြီ:\n📱 <b>{html.escape(parts[0])}</b> – <code>{html.escape(parts[1])}</code> ({html.escape(parts[2])})",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    return False


@bot.message_handler(func=lambda message: True)
def handle_message(message):
    user = message.from_user
    uid = message.chat.id
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

    if is_admin(uid):
        if process_admin_state(message):
            return
        if message.reply_to_message:
            target_id = extract_target_user_id(message.reply_to_message)
            if target_id:
                try:
                    bot.send_message(
                        target_id,
                        f"📩 <b>Admin မှ အကြောင်းကြားစာ</b>\n\n<blockquote>{html.escape(message.text or '')}</blockquote>",
                        parse_mode="HTML",
                    )
                    bot.reply_to(message, "✅ Customer ဆီသို့ စာပို့ပြီးပါပြီ။")
                    return
                except Exception as e:
                    bot.reply_to(message, f"❌ ပို့မရပါ: {e}")
                    return
        bot.reply_to(
            message,
            build_price_list_message(user),
            parse_mode="HTML",
            reply_markup=get_main_buttons(user.id, full_name),
            disable_web_page_preview=True,
        )
        return

    if not db_data.get("bot_open", True):
        bot.reply_to(message, build_closed_message(), parse_mode="HTML", reply_markup=get_closed_buttons())
        return

    display_name = get_user_display(user)
    notify_admins(
        f"💬 <b>Customer စာအသစ်</b> (@{BOT_USERNAME})\n"
        f"👤 ပေးပို့သူ: {display_name}\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"✉️ စာသား: {html.escape(message.text or '')}"
    )

    bot.reply_to(
        message,
        build_price_list_message(user),
        parse_mode="HTML",
        reply_markup=get_main_buttons(user.id, full_name),
        disable_web_page_preview=True,
    )


# ====================================================
# 15. START BOT
# ====================================================
def start_bot_polling():
    global BOT_USERNAME
    try:
        BOT_USERNAME = bot.get_me().username or "VIP_Bot"
    except Exception:
        BOT_USERNAME = "VIP_Bot"

    load_db()

    try:
        bot.set_my_commands([
            BotCommand("start", "ဈေးနှုန်းစာရင်းနှင့် မီနူးကြည့်ရန်"),
            BotCommand("myid", "မိမိ Telegram ID ကြည့်ရန်"),
            BotCommand("admin", "Admin ထိန်းချုပ်ခန်း"),
            BotCommand("report", "ဝင်ငွေစာရင်းကြည့်ရန် (Admin)"),
        ])
    except Exception as e:
        print(f"Set commands error: {e}", flush=True)

    while True:
        try:
            bot.remove_webhook()
            time.sleep(2)
            print(f"@{BOT_USERNAME} စတင်အလုပ်လုပ်နေပါပြီ...", flush=True)
            bot.polling(
                non_stop=True,
                interval=1,
                timeout=20,
                allowed_updates=["message", "callback_query", "chat_join_request"],
            )
        except Exception as e:
            print(f"Polling error (restarting in 5s): {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    threading.Thread(target=run_web, daemon=True).start()
    threading.Thread(target=keep_awake_loop, daemon=True).start()
    start_bot_polling()
