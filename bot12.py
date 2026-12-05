import copy
import csv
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
    BotCommandScopeChat,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    KeyboardButton,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

# ====================================================
# 1. ENVIRONMENT CONFIG (MULTI-BOT 1, 2, 3)
# ====================================================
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


BOT_TOKENS = {}
for idx in (1, 2, 3):
    tk = (os.environ.get(f"BOT_TOKEN_{idx}") or "").strip()
    if idx == 1 and not tk:
        tk = (os.environ.get("BOT_TOKEN") or "").strip()
    if tk:
        BOT_TOKENS[f"bot{idx}"] = tk

if not BOT_TOKENS:
    raise RuntimeError("BOT_TOKEN_1 (or BOT_TOKEN) environment variable is required.")

ADMIN_IDS = parse_admin_ids()
DB_CHANNEL_ID = parse_int_env("DB_CHANNEL_ID") or parse_int_env("ARCHIVE_CHANNEL_ID")
SLIP_ARCHIVE_CHANNEL_ID = parse_int_env("SLIP_ARCHIVE_CHANNEL_ID")
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
KEEP_AWAKE_SECONDS = int(os.environ.get("KEEP_AWAKE_SECONDS", "240"))

MM_TZ = timezone(timedelta(hours=6, minutes=30))
BASE_DIR = Path(__file__).resolve().parent
LOCAL_DB_FILE = BASE_DIR / "kenbs_multi_db.json"
LOCAL_VIDEO_FILE = BASE_DIR / "tutorial_video.mp4"
DB_BIO_PREFIX = "DB:"

# Customer Bottom Keyboard Button Labels
BTN_PRICES = "🎬 VIP ဈေးနှုန်းများ"
BTN_UPLOAD = "🧾 ငွေလွှဲပြေစာ ပို့ရန်"
BTN_POSTER = "🖼️ ဇာတ်လမ်း Poster များ"
BTN_GUIDE = "❓ ဝယ်ယူနည်း / ဆက်သွယ်ရန်"

bots = {k: telebot.TeleBot(tk, threaded=True) for k, tk in BOT_TOKENS.items()}
PRIMARY_BOT_KEY = next(iter(bots.keys()))
primary_bot = bots[PRIMARY_BOT_KEY]
bot_usernames = {k: k for k in bots}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 15 * 1024 * 1024  # 15 MB

daily_members_log = {}
admin_states = {}  # {(bot_key, admin_id): {...}}
join_requests = {}  # {"chat_id:user_id": {...}}
admin_menu_synced = set()  # {(bot_key, admin_id)}
db_message_id = None
db_file_id = None

db_lock = threading.Lock()
order_lock = threading.Lock()
jr_lock = threading.Lock()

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

READY_MADE_UPGRADES = {
    "up_10_20": {"label": "⬆️ Upgrade (10 → 20)", "price": "2,000 Ks", "links": [], "open": True, "is_upgrade": True},
    "up_10_30": {"label": "⬆️ Upgrade (10 → 30)", "price": "4,000 Ks", "links": [], "open": True, "is_upgrade": True},
    "up_10_40": {"label": "⬆️ Upgrade (10 → 40)", "price": "6,000 Ks", "links": [], "open": False, "is_upgrade": True},
    "up_10_50": {"label": "⬆️ Upgrade (10 → 50)", "price": "8,000 Ks", "links": [], "open": False, "is_upgrade": True},
    "up_20_30": {"label": "⬆️ Upgrade (20 → 30)", "price": "2,000 Ks", "links": [], "open": True, "is_upgrade": True},
    "up_20_40": {"label": "⬆️ Upgrade (20 → 40)", "price": "4,000 Ks", "links": [], "open": False, "is_upgrade": True},
    "up_20_50": {"label": "⬆️ Upgrade (20 → 50)", "price": "6,000 Ks", "links": [], "open": False, "is_upgrade": True},
    "up_30_40": {"label": "⬆️ Upgrade (30 → 40)", "price": "2,000 Ks", "links": [], "open": False, "is_upgrade": True},
    "up_30_50": {"label": "⬆️ Upgrade (30 → 50)", "price": "4,000 Ks", "links": [], "open": False, "is_upgrade": True},
    "up_40_50": {"label": "⬆️ Upgrade (40 → 50)", "price": "2,000 Ks", "links": [], "open": False, "is_upgrade": True},
}

DEFAULT_TIER_GROUPS = {
    "10": {"chat_id": None, "title": "", "value": 5000, "label": "10M", "slot": "P.1 (10 Movies)"},
    "20": {"chat_id": None, "title": "", "value": 6000, "label": "20M", "slot": "P.2 (20 Movies)"},
    "30": {"chat_id": None, "title": "", "value": 8000, "label": "30M", "slot": "P.3 (30 Movies)"},
    "40": {"chat_id": None, "title": "", "value": 10000, "label": "40M", "slot": "P.4 (40 Movies)"},
    "50": {"chat_id": None, "title": "", "value": 12000, "label": "50M", "slot": "P.5 (50 Movies)"},
}

DEFAULT_DB = {
    "bot_open": True,
    "bot_states": {k: True for k in BOT_TOKENS},
    "ready_upgrades_v2": True,
    "poster_link": DEFAULT_POSTER_LINK,
    "special_price": "2,000 Ks",
    "contacts": ["@moon_translate25", "@beststoryken"],
    "payments": [
        {"type": "KPay", "number": "09764199664", "name": "Min Zayar Oo"}
    ],
    "packages": {
        "1": {"label": "1 Movie", "price": "1,000 Ks", "links": [], "open": True, "is_upgrade": False},
        "10": {"label": "10 Movies", "price": "5,000 Ks", "links": [], "open": True, "is_upgrade": False},
        "20": {"label": "20 Movies", "price": "6,000 Ks", "links": [], "open": True, "is_upgrade": False},
        "30": {"label": "30 Movies", "price": "8,000 Ks", "links": [], "open": True, "is_upgrade": False},
        **copy.deepcopy(READY_MADE_UPGRADES),
    },
    "tier_groups": copy.deepcopy(DEFAULT_TIER_GROUPS),
    "tutorial_video": {"file_ids": {}, "updated_at": ""},
    "orders": [],
    "used_slips": {},
}

db_data = copy.deepcopy(DEFAULT_DB)


def is_bot_open(bot_key: str) -> bool:
    if not db_data.get("bot_open", True):
        return False
    return bool(db_data.get("bot_states", {}).get(bot_key, True))


def has_tutorial_video() -> bool:
    tv = db_data.get("tutorial_video") or {}
    return bool(tv.get("file_ids")) or LOCAL_VIDEO_FILE.exists()


def normalize_packages(pkgs: dict) -> dict:
    fixed_pkgs = {}
    for k, v in pkgs.items():
        if not isinstance(v, dict):
            continue
        sk = str(k)
        item = dict(v)
        item.setdefault("label", "1 Movie" if sk == "1" else f"{sk} Movies")
        item.setdefault("price", "မသတ်မှတ်ရသေးပါ")
        item.setdefault("open", True)
        item.setdefault("is_upgrade", sk.startswith("up_"))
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
        fixed_pkgs[sk] = item
    return fixed_pkgs


def normalize_tier_groups(raw_tiers) -> dict:
    tiers = copy.deepcopy(DEFAULT_TIER_GROUPS)
    if not isinstance(raw_tiers, dict):
        return tiers
    for k, v in raw_tiers.items():
        sk = str(k)
        if not isinstance(v, dict):
            continue
        base_item = tiers.get(sk, {
            "chat_id": None,
            "title": "",
            "value": 0,
            "label": f"{sk}M",
            "slot": f"{sk} Movies",
        })
        cid = v.get("chat_id")
        if isinstance(cid, str) and cid.lstrip("-").isdigit():
            cid = int(cid)
        elif not isinstance(cid, int):
            cid = None
        base_item["chat_id"] = cid
        base_item["title"] = str(v.get("title") or "").strip()
        if v.get("value"):
            base_item["value"] = parse_ks(v.get("value"))
        if v.get("label"):
            base_item["label"] = str(v.get("label")).strip()
        if v.get("slot"):
            base_item["slot"] = str(v.get("slot")).strip()
        tiers[sk] = base_item
    return tiers


def normalize_db(loaded: dict) -> dict:
    base = copy.deepcopy(DEFAULT_DB)
    if not isinstance(loaded, dict):
        return base
    if "bot_open" in loaded:
        base["bot_open"] = bool(loaded["bot_open"])
    if isinstance(loaded.get("bot_states"), dict):
        for bk in BOT_TOKENS:
            base["bot_states"][bk] = bool(loaded["bot_states"].get(bk, True))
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
        if not loaded.get("ready_upgrades_v2"):
            for uk, uv in READY_MADE_UPGRADES.items():
                if uk not in base["packages"]:
                    base["packages"][uk] = copy.deepcopy(uv)
    base["ready_upgrades_v2"] = True
    base["tier_groups"] = normalize_tier_groups(loaded.get("tier_groups"))
    if isinstance(loaded.get("tutorial_video"), dict):
        tv = loaded["tutorial_video"]
        base["tutorial_video"] = {
            "file_ids": dict(tv.get("file_ids") or {}),
            "updated_at": str(tv.get("updated_at") or ""),
        }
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
        chat = primary_bot.get_chat(DB_CHANNEL_ID)
        bio_msg_id, bio_file_id = parse_bio_meta(chat.description or "")

        if bio_file_id:
            file_info = primary_bot.get_file(bio_file_id)
            raw_bytes = primary_bot.download_file(file_info.file_path)
            loaded = json.loads(raw_bytes.decode("utf-8"))
            db_data = normalize_db(loaded)
            db_message_id = bio_msg_id
            db_file_id = bio_file_id
            write_local_db()
            print(
                f"Loaded JSON DB from Channel Bio (orders={len(db_data['orders'])}, slips={len(db_data['used_slips'])})",
                flush=True,
            )
            return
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
            f"🗄️ <b>Multi-Bot VIP JSON Database</b>\n"
            f"⚠️ <i>ဤဖိုင်ကို မဖျက်ပါနှင့် (Pin ထိုးရန်မလို)</i>\n"
            f"🤖 Bots: {len(bots)} | Master: {'🟢 Open' if db_data['bot_open'] else '🔴 Closed'}\n"
            f"🧾 Orders: {len(db_data['orders'])} | Locked Slips: {len(db_data['used_slips'])}\n"
            f"🕒 Updated: {now_mm_str()}"
        )

        new_file_id = None

        if db_message_id:
            try:
                bio = io.BytesIO(payload)
                bio.name = "kenbs_multi_db.json"
                bio.seek(0)
                res = primary_bot.edit_message_media(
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
                bio.name = "kenbs_multi_db.json"
                bio.seek(0)
                sent = primary_bot.send_document(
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
            primary_bot.set_chat_description(DB_CHANNEL_ID, bio_text)
        except Exception as e:
            if "not modified" not in str(e).lower():
                print(f"DB Bio update error: {e}", flush=True)
                return False
        return True


def find_order(order_id: str):
    target = order_id.strip().upper()
    for o in reversed(db_data.get("orders", [])):
        if str(o.get("order_id", "")).upper() == target:
            return o
    return None


# ====================================================
# 4. MENU SCOPES (SEPARATE CUSTOMER VS ADMIN MENUS)
# ====================================================
CUSTOMER_COMMANDS = [
    BotCommand("start", "🎬 VIP ဈေးနှုန်းနှင့် Package များ"),
    BotCommand("pay", "🧾 ငွေလွှဲအကောင့်နှင့် ပြေစာပို့ရန်"),
    BotCommand("poster", "🖼️ ရရှိနိုင်တဲ့ ဇာတ်လမ်း Poster များ"),
    BotCommand("guide", "❓ VIP ဝင်နည်းအဆင့်ဆင့်"),
]

ADMIN_COMMANDS = [
    BotCommand("admin", "🛠️ Admin ထိန်းချုပ်ခန်း"),
    BotCommand("report", "📊 ဝင်ငွေစာရင်းချုပ် (နေ့စဉ် / လချုပ်)"),
    BotCommand("export", "📥 Excel/CSV ဖိုင်ထုတ်ရန်"),
    BotCommand("settings", "⚙️ Bot Settings များစစ်ရန်"),
    BotCommand("start", "🎬 Customer မီနူးကြည့်ရန်"),
]


def ensure_admin_menu(bot_key: str, b: telebot.TeleBot, admin_id: int):
    pair = (bot_key, int(admin_id))
    if pair in admin_menu_synced:
        return
    try:
        b.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=int(admin_id)))
        admin_menu_synced.add(pair)
    except Exception as e:
        print(f"[{bot_key}] Admin menu sync error ({admin_id}): {e}", flush=True)


# ====================================================
# 5. HELPERS & UI BUILDERS
# ====================================================
def is_admin(user_id: int) -> bool:
    return int(user_id) in ADMIN_IDS


def notify_admins(bot_obj, text: str, reply_markup=None, parse_mode="HTML"):
    for aid in ADMIN_IDS:
        try:
            bot_obj.send_message(aid, text, parse_mode=parse_mode, reply_markup=reply_markup, disable_web_page_preview=True)
        except Exception as e:
            print(f"Admin notify error ({aid}): {e}", flush=True)


def get_user_display(user) -> str:
    full_name = f"{user.first_name or ''} {user.last_name or ''}".strip()
    safe_name = html.escape(full_name) if full_name else "Customer"
    if user.username:
        return f"{safe_name} (@{html.escape(user.username)})"
    return safe_name


def get_sorted_pkg_keys():
    def sort_key(k):
        pkg = db_data["packages"].get(k, {})
        sk = str(k)
        is_up = bool(pkg.get("is_upgrade") or sk.startswith("up_"))
        if not is_up and sk.isdigit():
            return (0, int(sk), 0, sk)
        if not is_up:
            return (1, 0, 0, sk)
        m = re.match(r"^up_(\d+)_(\d+)$", sk)
        if m:
            return (2, int(m.group(1)), int(m.group(2)), sk)
        return (3, 0, 0, sk)

    return sorted(db_data["packages"].keys(), key=sort_key)


def get_sorted_tier_keys():
    return sorted(
        db_data.setdefault("tier_groups", copy.deepcopy(DEFAULT_TIER_GROUPS)).keys(),
        key=lambda k: int(k) if str(k).isdigit() else 999,
    )


def get_tier_value(tier_key: str) -> int:
    pkg = db_data.get("packages", {}).get(str(tier_key))
    if pkg:
        val = parse_ks(pkg.get("price", 0))
        if val > 0:
            return val
    tg = db_data.get("tier_groups", {}).get(str(tier_key), {})
    return parse_ks(tg.get("value", 0))


def get_standard_pkg_keys():
    return [k for k in get_sorted_pkg_keys() if not (db_data["packages"][k].get("is_upgrade") or str(k).startswith("up_"))]


def get_upgrade_pkg_keys(only_open: bool = False):
    keys = [k for k in get_sorted_pkg_keys() if (db_data["packages"][k].get("is_upgrade") or str(k).startswith("up_"))]
    if only_open:
        return [k for k in keys if db_data["packages"][k].get("open", True)]
    return keys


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


def format_contacts_inline(bot_key: str) -> str:
    contacts = db_data.get("contacts", [])
    return " / ".join(html.escape(c) for c in contacts) if contacts else f"@{bot_usernames.get(bot_key, 'VIP_Bot')}"


def format_contacts_list(bot_key: str) -> str:
    lines = [f"• {html.escape(c)}" for c in db_data.get("contacts", [])]
    uname = bot_usernames.get(bot_key)
    if uname:
        lines.append(f"• https://t.me/{uname}")
    return "\n".join(lines)


def make_upload_url(bot_key: str, user_id: int, user_name: str, pkg_key: str = "") -> str:
    params = {"bot": bot_key, "uid": str(user_id), "name": user_name or "Customer"}
    if pkg_key:
        params["pkg"] = str(pkg_key)
    return f"{BASE_URL}/miniapp/upload?{urlencode(params)}"


def make_poster_button(style="primary"):
    link = (db_data.get("poster_link") or DEFAULT_POSTER_LINK).strip()
    if link.startswith("http"):
        return StyledButton("🎬 ရရှိနိုင်တဲ့ ဇာတ်လမ်း Poster များ", url=link, style=style)
    return None


def make_upload_button(bot_key: str, user_id: int, user_name: str, pkg_key: str = ""):
    if BASE_URL.startswith("https://"):
        return StyledButton(
            "🧾 ငွေလွှဲပြေစာ ပို့ရန်",
            web_app=WebAppInfo(url=make_upload_url(bot_key, user_id, user_name, pkg_key)),
            style="success",
        )
    return None


def get_customer_reply_kb(bot_key: str, user_id: int, user_name: str) -> ReplyKeyboardMarkup:
    kb = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True)
    if BASE_URL.startswith("https://"):
        upload_key = KeyboardButton(
            text=BTN_UPLOAD,
            web_app=WebAppInfo(url=make_upload_url(bot_key, user_id, user_name)),
        )
    else:
        upload_key = KeyboardButton(text=BTN_UPLOAD)

    kb.row(KeyboardButton(text=BTN_PRICES), upload_key)
    kb.row(KeyboardButton(text=BTN_POSTER), KeyboardButton(text=BTN_GUIDE))
    return kb


def get_main_buttons(bot_key: str, user_id: int, user_name: str) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for k in get_standard_pkg_keys():
        pkg = db_data["packages"][k]
        label = pkg.get("label", f"{k} Movies")
        price = pkg.get("price", "")
        if pkg.get("open", True):
            markup.add(StyledButton(f"🎥 {label} – {price}", callback_data=f"pkg_{k}", style="primary"))
        else:
            markup.add(StyledButton(f"🔴 {label} – {price} (ယာယီပိတ်)", callback_data=f"pkg_{k}", style="danger"))

    if get_upgrade_pkg_keys(only_open=True):
        markup.add(StyledButton("🔄 သက်တမ်းတိုး / Upgrade ဈေးနှုန်းများ", callback_data="menu_upgrades", style="primary"))

    poster_btn = make_poster_button(style="primary")
    if poster_btn:
        markup.add(poster_btn)

    if has_tutorial_video():
        markup.add(StyledButton("🎥 အသုံးပြုနည်း Video ကြည့်ရန်", callback_data="show_guide_video", style="primary"))

    upload_btn = make_upload_button(bot_key, user_id, user_name)
    if upload_btn:
        markup.add(upload_btn)

    return markup


def get_upgrade_menu_buttons(bot_key: str, user_id: int, user_name: str) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for k in get_upgrade_pkg_keys(only_open=True):
        pkg = db_data["packages"][k]
        markup.add(StyledButton(f"{pkg['label']} – {pkg['price']}", callback_data=f"pkg_{k}", style="primary"))

    upload_btn = make_upload_button(bot_key, user_id, user_name)
    if upload_btn:
        markup.add(upload_btn)

    markup.add(StyledButton("🔙 မူလဈေးနှုန်းစာရင်းသို့", callback_data="menu_main", style="danger"))
    return markup


def get_closed_buttons():
    poster_btn = make_poster_button(style="success")
    if not poster_btn:
        return None
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(poster_btn)
    return markup


def build_closed_message(bot_key: str) -> str:
    return (
        f"⚠️ <b>VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်</b>\n\n"
        f"<blockquote>"
        f"လက်ရှိတွင် VIP Member အသစ်လက်ခံခြင်းကို ခေတ္တယာယီပိတ်ထားပါသည်။\n"
        f"ပြန်လည်ဖွင့်လှစ်ချိန်တွင် အကြောင်းကြားပေးပါမည် ခင်ဗျာ 🙏\n\n"
        f"🎬 ပြန်မဖွင့်သေးခင် အောက်ပါခလုတ်ကို နှိပ်၍ <b>ရရှိနိုင်တဲ့ ဇာတ်လမ်း Poster များ</b> ကို ဝင်ရောက်ကြည့်ရှုထားနိုင်ပါသည်။"
        f"</blockquote>\n\n"
        f"📩 <b>ဆက်သွယ်ရန်:</b> {format_contacts_inline(bot_key)}"
    )


def build_price_list_message(bot_key: str) -> str:
    std_lines = []
    for k in get_standard_pkg_keys():
        pkg = db_data["packages"][k]
        label = html.escape(pkg.get("label", f"{k} Movies"))
        price = html.escape(pkg.get("price", ""))
        status_tag = "" if pkg.get("open", True) else " <i>(ယာယီပိတ်)</i>"
        std_lines.append(f"🎥 {label} – <b>{price}</b>{status_tag}")

    price_block = "\n".join(std_lines)
    special_price = html.escape(db_data.get("special_price", "2,000 Ks"))
    has_up = bool(get_upgrade_pkg_keys(only_open=True))
    up_tip = (
        "\n🔄 <i>Member ဟောင်းများ သက်တမ်းတိုး / Upgrade လုပ်လိုပါက အောက်ပါ <b>«🔄 သက်တမ်းတိုး / Upgrade ဈေးနှုန်းများ»</b> ခလုတ်ကို နှိပ်ပါ။</i>"
        if has_up
        else ""
    )
    pay_block = format_payments_block()
    contacts_block = format_contacts_list(bot_key)

    return (
        f"🎬 <b>VIP MEMBER PRICE LIST</b> 🎬\n\n"
        f"<blockquote>"
        f"📌 <b>VIP ဇာတ်ကားဈေးနှုန်းများ</b>\n"
        f"{price_block}\n\n"
        f"📍 <b>မှတ်ချက်:</b> 1 Movie ကို ၂ ကား / ၃ ကားနှင့်အထက် တွဲဝယ်နိုင်ပြီး အထူးဇာတ်ကားအချို့သည် <b>{special_price}</b> ကျသင့်နိုင်ပါသည်။"
        f"{up_tip}"
        f"</blockquote>\n\n"
        f"<blockquote>{pay_block}</blockquote>\n\n"
        f"⚠️ <b>အရေးကြီးသတိပေးချက်</b>\n"
        f"မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> လုပ်သူဖြစ်စေ ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
        f"အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်နေရာတွင်သာ မဖြစ်မနေ ထည့်ပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည်။\n\n"
        f"📩 <b>ဆက်သွယ်ရန်</b>\n"
        f"{contacts_block}"
    )


def build_upgrade_list_message(bot_key: str) -> str:
    open_ups = get_upgrade_pkg_keys(only_open=True)
    lines = [
        f"{html.escape(db_data['packages'][k]['label'])} – <b>{html.escape(db_data['packages'][k]['price'])}</b>"
        for k in open_ups
    ]
    list_block = "\n".join(lines) if lines else "လက်ရှိတွင် ဖွင့်ထားသော Upgrade Package မရှိသေးပါ။"
    return (
        f"🔄 <b>Member ဟောင်း သက်တမ်းတိုး / Upgrade ဈေးနှုန်းများ</b>\n\n"
        f"<blockquote>{list_block}</blockquote>\n\n"
        f"<blockquote>{format_payments_block()}</blockquote>\n\n"
        f"⚠️ <b>သတိပေးချက်:</b> သက်တမ်းတိုး / Upgrade ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
        f"<b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်ထဲတွင် မိမိတိုးမည့် Upgrade ကိုရွေးပြီး မဖြစ်မနေ ထည့်ပေးပါဗျ 🙏"
    )


def build_guide_message(bot_key: str, compact: bool = False) -> str:
    if compact:
        return (
            f"📖 <b>VIP Member ဝင်ယူပုံ အဆင့်ဆင့်</b>\n\n"
            f"1️⃣ Package ရွေးပြီး VIP Channel Link တွင် <b>Join Request</b> ပို့ထားပါ။\n"
            f"2️⃣ ငွေလွှဲပြီး Screenshot ရိုက်ထားပါ။\n"
            f"3️⃣ မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်နေရာတွင်သာ ပြေစာတင်ပေးပါ။\n\n"
            f"📩 <b>ဆက်သွယ်ရန်:</b> {format_contacts_inline(bot_key)}"
        )

    return (
        f"📖 <b>VIP Member ဝင်ယူပုံ အဆင့်ဆင့်</b>\n\n"
        f"<blockquote>"
        f"1️⃣ <b>Package ရွေးပါ</b> – <b>\"🎬 VIP ဈေးနှုန်းများ\"</b> မှ မိမိဝယ်လိုသော Package (သို့) Upgrade ကိုနှိပ်ပြီး VIP Channel Link တွင် <b>Join Request</b> ပို့ထားပါ။\n\n"
        f"2️⃣ <b>ငွေလွှဲပါ</b> – အောက်ပါအကောင့်များသို့ ကျသင့်ငွေလွှဲပြီး Screenshot ရိုက်ထားပါ။\n\n"
        f"3️⃣ <b>ပြေစာတင်ပါ</b> – မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> လုပ်သူဖြစ်စေ Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်နေရာတွင်သာ မဖြစ်မနေ ထည့်ပေးပါ။"
        f"</blockquote>\n\n"
        f"<blockquote>{format_payments_block()}</blockquote>\n\n"
        f"✅ Admin စစ်ဆေးပြီး မကြာမီ VIP Channel ထဲ လက်ခံ (Accept) ပေးပါမည် ခင်ဗျာ 🙏\n"
        f"📩 <b>အခက်အခဲရှိပါက ဆက်သွယ်ရန်:</b> {format_contacts_inline(bot_key)}"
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
    presets = set()
    for pkg in db_data["packages"].values():
        if pkg.get("open", True):
            val = parse_ks(pkg.get("price", 0))
            if val > 0:
                presets.add(val)
    sp = parse_ks(db_data.get("special_price", 2000))
    if sp > 0:
        presets.add(sp)
    presets.update({2000, 3000})

    sorted_amts = sorted(presets)
    markup = InlineKeyboardMarkup(row_width=2)
    row_btns = [StyledButton(f"💰 {fmt_ks(a)}", callback_data=f"ord:setamt:{order_id}:{a}", style="success") for a in sorted_amts]
    for i in range(0, len(row_btns), 2):
        markup.add(*row_btns[i:i + 2])

    markup.add(StyledButton("✍️ ငွေပမာဏ ကိုယ်တိုင်ရိုက်ထည့်မည်", callback_data=f"ord:custom:{order_id}", style="primary"))
    markup.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data=f"ord:back:{order_id}", style="danger"))
    return markup


def extract_target_user_id(reply_msg):
    """Reply ထောက်ထားသော စာအသစ်/စာအဟောင်း ၂ မျိုးလုံးမှ Customer User ID ကို ဖတ်ယူသည်။"""
    if reply_msg.forward_from:
        return reply_msg.forward_from.id
    text_to_search = reply_msg.text or reply_msg.caption or ""
    for pattern in (r"User ID:\s*(\d+)", r"🆔\s*(\d+)"):
        match = re.search(pattern, text_to_search)
        if match:
            return int(match.group(1))
    return None


def extract_forwarded_chat(message):
    """Forward ပို့လာသော Channel/Group မှ Chat ID နှင့် Title ကို ဖတ်ယူသည်။"""
    fchat = getattr(message, "forward_from_chat", None)
    if fchat:
        return fchat.id, (getattr(fchat, "title", "") or "")
    forigin = getattr(message, "forward_origin", None)
    if forigin:
        ch = getattr(forigin, "chat", None)
        if ch:
            return ch.id, (getattr(ch, "title", "") or "")
    return None, ""


# ====================================================
# 6. TIER MEMBERSHIP CHECK + GREEN/RED PAYMENT BADGE + LIVE JR SYNC
# ====================================================
def check_user_in_chat(chat_id: int, user_id: int) -> bool:
    for b_inst in bots.values():
        try:
            member = b_inst.get_chat_member(chat_id, user_id)
            st = getattr(member, "status", "")
            if st in ("creator", "administrator", "member"):
                return True
            if st == "restricted" and getattr(member, "is_member", True):
                return True
            return False
        except Exception:
            continue
    return False


def get_user_tier_membership(user_id: int):
    """Bot မလုပ်ခင်က ဝင်ထားပြီးသား Package Group (P.1/P.2/P.3...) များကို စစ်ဆေးသည်။"""
    matched = []
    if not user_id:
        return matched, None

    tiers = db_data.get("tier_groups", {})
    for tk in get_sorted_tier_keys():
        tg = tiers.get(tk) or {}
        cid = tg.get("chat_id")
        if not cid:
            continue
        if check_user_in_chat(cid, user_id):
            matched.append({
                "key": str(tk),
                "label": tg.get("label") or f"{tk}M",
                "title": tg.get("title") or tg.get("slot") or f"{tk} Movies",
                "value": get_tier_value(tk),
            })

    highest = matched[-1] if matched else None
    return matched, highest


def build_jr_payment_state(user_id: int) -> dict:
    """
    Join Request အတွက် အစိမ်း/အနီ ငွေပြခလုတ် + စာသား + Popup Alert အချက်အလက် တည်ဆောက်သည်။
    Double-Counting မဖြစ်စေရန် Bot ထဲတွင် Full Package (10/20/30+) ဝယ်ပြီးသားသူကို အဟောင်းကြေး ထပ်မပေါင်းပါ။
    """
    approved_orders = [
        o for o in db_data.get("orders", [])
        if o.get("status") == "approved" and int(o.get("user_id") or 0) == int(user_id)
    ]
    bot_sum = sum(int(o.get("amount", 0)) for o in approved_orders)

    has_bot_full_pkg = False
    for o in approved_orders:
        pk = str(o.get("package_key") or "")
        if pk.isdigit() and int(pk) >= 10:
            has_bot_full_pkg = True
            break

    matched_tiers, highest_tier = get_user_tier_membership(user_id)
    tier_names = ", ".join(t["label"] for t in matched_tiers) if matched_tiers else "မရှိသေးပါ"

    text_lines = []
    if highest_tier:
        text_lines.append(
            f"🏅 <b>ရှိပြီးသား Group:</b> {html.escape(tier_names)} ({fmt_ks(highest_tier['value'])})"
        )

    if approved_orders:
        latest = approved_orders[-1]
        latest_amt = fmt_ks(latest.get("amount", 0))
        latest_pkg = html.escape(latest.get("package_label") or "VIP")
        latest_date = html.escape(latest.get("approved_date") or latest.get("date") or "")
        if len(approved_orders) == 1:
            text_lines.append(f"💰 <b>အတည်ပြုပြီးငွေ:</b> <b>{latest_amt}</b> ({latest_pkg} – {latest_date})")
        else:
            text_lines.append(
                f"💰 <b>နောက်ဆုံးအတည်ပြုငွေ:</b> <b>{latest_amt}</b> ({latest_pkg} – {latest_date})\n"
                f"💵 <b>Bot စုစုပေါင်း:</b> <b>{fmt_ks(bot_sum)}</b> <i>({len(approved_orders)} ကြိမ်)</i>"
            )

    # --- ခလုတ်စာသားနှင့် အရောင် (အစိမ်း / အနီ) တွက်ချက်ခြင်း ---
    if bot_sum > 0:
        if highest_tier and not has_bot_full_pkg and highest_tier["value"] > 0:
            old_val = highest_tier["value"]
            combined = old_val + bot_sum
            btn_text = f"🟢 ဟောင်း {old_val:,} + အသစ် {bot_sum:,} = {combined:,} Ks"
            btn_style = "success"
            text_lines.append(
                f"➕ <b>စုစုပေါင်းတန်ဖိုး:</b> <b>{fmt_ks(combined)}</b> "
                f"<i>({html.escape(highest_tier['label'])} ဟောင်း + အသစ်)</i>"
            )
            latest_p = approved_orders[-1].get("package_label") or "VIP"
            alert_text = (
                f"Member ဟောင်း ({tier_names}): {old_val:,} Ks\n"
                f"အသစ်လွှဲငွေ: {bot_sum:,} Ks ({latest_p})\n"
                f"စုစုပေါင်း: {combined:,} Ks"
            )
        else:
            btn_text = f"🟢 ငွေလွှဲပြီး : {bot_sum:,} Ks"
            btn_style = "success"
            latest_p = approved_orders[-1].get("package_label") or "VIP"
            alert_text = (
                f"Bot မှ Approve ပြီးငွေ: {bot_sum:,} Ks ({len(approved_orders)} ကြိမ်)\n"
                f"နောက်ဆုံး: {latest_p}\n"
                f"ရှိပြီးသား Group: {tier_names}"
            )
    else:
        if highest_tier and highest_tier["value"] > 0:
            old_val = highest_tier["value"]
            btn_text = f"🔴 အသစ်မလွှဲရသေး ({highest_tier['label']} ဟောင်း: {old_val:,} Ks)"
            btn_style = "danger"
            alert_text = (
                f"Bot တွင် အသစ်ငွေလွှဲ Approve မရှိသေးပါ (0 Ks)\n"
                f"ရှိပြီးသား Group ဟောင်း: {tier_names} ({old_val:,} Ks)"
            )
        else:
            btn_text = "🔴 ငွေမလွှဲရသေးပါ (0 Ks)"
            btn_style = "danger"
            alert_text = "ဤ Customer သည် Bot တွင် ငွေလွှဲ Approve ဖြစ်ထားခြင်း မရှိသေးပါ (0 Ks)။"

    return {
        "btn_text": btn_text,
        "btn_style": btn_style,
        "text_block": "\n".join(text_lines),
        "alert_text": alert_text[:195],
    }


def build_jr_markup(chat_id: int, user_id: int, pay_state: dict = None) -> InlineKeyboardMarkup:
    if pay_state is None:
        pay_state = build_jr_payment_state(user_id)
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(
        StyledButton(
            pay_state["btn_text"],
            callback_data=f"jr:info:{chat_id}:{user_id}",
            style=pay_state["btn_style"],
        )
    )
    markup.add(
        StyledButton("✅ Accept (လက်ခံမည်)", callback_data=f"jr:acc:{chat_id}:{user_id}", style="success"),
        StyledButton("❌ Decline (ငြင်းမည်)", callback_data=f"jr:dec:{chat_id}:{user_id}", style="danger"),
    )
    return markup


def sync_join_request_messages(jr_entry: dict, status_line: str):
    """Bot ၃ ကောင်လုံးရှိ Join Request ခလုတ်များအားလုံးကို တစ်ပြိုင်နက် ဖျောက်ပေးသည်။"""
    for m in jr_entry.get("tracked_msgs", []):
        b = bots.get(m.get("bot_key"))
        if not b:
            continue
        try:
            b.edit_message_text(
                f"{m['text']}\n\n{status_line}",
                chat_id=m["chat_id"],
                message_id=m["message_id"],
                parse_mode="HTML",
                reply_markup=None,
            )
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                print(f"Sync JR msg error: {e}", flush=True)


def refresh_pending_join_requests_for_user(user_id: int):
    """Join Request အရင်ဝင်နေပြီးမှ Admin က Approve နှိပ်လိုက်ပါက အနီခလုတ်မှ အစိမ်းခလုတ်သို့ Live Update ပြောင်းပေးသည်။"""
    if not user_id:
        return
    pay_state = build_jr_payment_state(user_id)

    targets = []
    with jr_lock:
        for jr_entry in join_requests.values():
            if jr_entry.get("status") == "pending" and int(jr_entry.get("user_id") or 0) == int(user_id):
                cid = jr_entry["chat_id"]
                uid = jr_entry["user_id"]
                for m in jr_entry.get("tracked_msgs", []):
                    new_text = f"{m['base_text']}\n{pay_state['text_block']}" if pay_state["text_block"] else m["base_text"]
                    m["text"] = new_text
                    targets.append((m["bot_key"], m["chat_id"], m["message_id"], new_text, cid, uid))

    for bk, aid, mid, new_text, cid, uid in targets:
        b = bots.get(bk)
        if not b:
            continue
        try:
            b.edit_message_text(
                new_text,
                chat_id=aid,
                message_id=mid,
                parse_mode="HTML",
                reply_markup=build_jr_markup(cid, uid, pay_state),
            )
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                print(f"Live JR payment refresh error ({bk}/{aid}): {e}", flush=True)


def cleanup_old_join_requests():
    now_ts = time.time()
    stale = [k for k, v in join_requests.items() if now_ts - v.get("ts", 0) > 86400]
    for k in stale:
        join_requests.pop(k, None)


# ====================================================
# 7. ORDER SYNC (REMOVE BUTTONS + REJECT LOCK UNLOCK)
# ====================================================
def sync_order_messages(order: dict, status_line: str):
    """Slip Channel နှင့် Admin DM များအားလုံးတွင် ခလုတ်များဖျောက်ပြီး Status ပြောင်းပေးသည်။"""
    base_cap = order.get("base_caption") or ""
    new_cap = f"{base_cap}\n\n{status_line}"
    for m in order.get("tracked_msgs", []):
        b = bots.get(m.get("bot_key")) or primary_bot
        cid = m.get("chat_id")
        mid = m.get("message_id")
        if not cid or not mid:
            continue
        try:
            b.edit_message_caption(
                caption=new_cap,
                chat_id=cid,
                message_id=mid,
                parse_mode="HTML",
                reply_markup=None,
            )
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                print(f"Sync order msg error ({cid}/{mid}): {e}", flush=True)


def finalize_order_approve(order: dict, final_amount: int, admin_user, call=None, caller_bot=None):
    with order_lock:
        if order.get("status") != "pending":
            if call and caller_bot:
                caller_bot.answer_callback_query(
                    call.id,
                    f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။",
                    show_alert=True,
                )
            return False

        order["amount"] = int(final_amount)
        order["status"] = "approved"
        order["approved_date"] = today_mm_str()
        order["handled_by"] = admin_user.id
        order["handled_at"] = now_mm_str()
        save_db()

    admin_name = f"{admin_user.first_name or ''} {admin_user.last_name or ''}".strip() or "Admin"
    status_line = f"✅ <b>APPROVED ({fmt_ks(final_amount)})</b> by {html.escape(admin_name)} ({order['handled_at']})"
    sync_order_messages(order, status_line)

    # စောင့်နေသော Join Request များတွင် အနီခလုတ်မှ အစိမ်းခလုတ်သို့ Bot ၃ ကောင်လုံး Live Update ပြောင်းပေးမည်
    refresh_pending_join_requests_for_user(order.get("user_id", 0))

    cust_bot = bots.get(order.get("bot_key")) or primary_bot
    try:
        cust_bot.send_message(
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

    if call and caller_bot:
        caller_bot.answer_callback_query(call.id, f"✅ {fmt_ks(final_amount)} ဖြင့် Approve ပြီးပါပြီ!", show_alert=True)
    return True


def finalize_order_reject(order: dict, admin_user, call=None, caller_bot=None):
    with order_lock:
        if order.get("status") != "pending":
            if call and caller_bot:
                caller_bot.answer_callback_query(
                    call.id,
                    f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။",
                    show_alert=True,
                )
            return False

        order["status"] = "rejected"
        order["handled_by"] = admin_user.id
        order["handled_at"] = now_mm_str()

        slip_hash = order.get("slip_hash")
        if slip_hash and slip_hash in db_data.get("used_slips", {}):
            if db_data["used_slips"][slip_hash].get("order_id") == order["order_id"]:
                del db_data["used_slips"][slip_hash]

        save_db()

    admin_name = f"{admin_user.first_name or ''} {admin_user.last_name or ''}".strip() or "Admin"
    status_line = f"❌ <b>REJECTED</b> by {html.escape(admin_name)} ({order['handled_at']}) <i>[Slip Lock ပြန်ဖွင့်ပြီး]</i>"
    sync_order_messages(order, status_line)

    cust_bot = bots.get(order.get("bot_key")) or primary_bot
    try:
        cust_bot.send_message(
            order["user_id"],
            "⚠️ <b>Admin မှ အကြောင်းကြားစာ</b>\n\n"
            "လူကြီးမင်း ပေးပို့ထားသော Payment Slip ပုံမရှင်းလင်းပါ (သို့မဟုတ်) Package ရွေးချယ်မှု မှားယွင်းနေပါသဖြင့် "
            "<b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှတစ်ဆင့် ပြန်လည်ပေးပို့ပေးပါခင်ဗျာ 🙏",
            parse_mode="HTML",
        )
    except Exception as e:
        print(f"Reject DM error: {e}", flush=True)

    if call and caller_bot:
        caller_bot.answer_callback_query(call.id, "⚠️ Reject လုပ်ပြီး Slip Lock ပြန်ဖွင့်ပေးလိုက်ပါပြီ!", show_alert=True)
    return True


# ====================================================
# 8. TUTORIAL VIDEO MULTI-BOT HELPER
# ====================================================
def get_tutorial_video_bytes():
    if LOCAL_VIDEO_FILE.exists():
        try:
            return LOCAL_VIDEO_FILE.read_bytes()
        except Exception:
            pass

    file_ids = (db_data.get("tutorial_video") or {}).get("file_ids") or {}
    for bk, fid in file_ids.items():
        b_src = bots.get(bk)
        if not b_src or not fid:
            continue
        try:
            finfo = b_src.get_file(fid)
            raw = b_src.download_file(finfo.file_path)
            try:
                LOCAL_VIDEO_FILE.write_bytes(raw)
            except Exception:
                pass
            return raw
        except Exception as e:
            print(f"Download tutorial video via {bk} failed: {e}", flush=True)
    return None


def send_tutorial_video(bot_key: str, b: telebot.TeleBot, chat_id: int, caption: str, reply_markup=None) -> bool:
    tv = db_data.setdefault("tutorial_video", {"file_ids": {}, "updated_at": ""})
    file_ids = tv.setdefault("file_ids", {})
    cached_fid = file_ids.get(bot_key)

    if cached_fid:
        try:
            b.send_video(chat_id, cached_fid, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
            return True
        except Exception as e:
            print(f"[{bot_key}] Cached tutorial video failed, falling back to bytes: {e}", flush=True)

    raw_bytes = get_tutorial_video_bytes()
    if not raw_bytes:
        return False

    try:
        bio = io.BytesIO(raw_bytes)
        bio.name = "vip_guide.mp4"
        sent = b.send_video(chat_id, bio, caption=caption, parse_mode="HTML", reply_markup=reply_markup)
        if sent and sent.video:
            file_ids[bot_key] = sent.video.file_id
            save_db()
        return True
    except Exception as e:
        print(f"[{bot_key}] Send tutorial video bytes failed: {e}", flush=True)
        return False


# ====================================================
# 9. REVENUE REPORT & CSV EXPORT BUILDERS
# ====================================================
def build_revenue_report_text() -> str:
    now = now_mm()
    today_date = now.date()
    today_str = today_date.strftime("%Y-%m-%d")
    this_month = today_date.strftime("%Y-%m")
    d7_start = today_date - timedelta(days=6)
    d15_start = today_date - timedelta(days=14)

    today_sum = today_cnt = 0
    d7_sum = d7_cnt = 0
    d15_sum = d15_cnt = 0
    month_sum = month_cnt = 0
    total_sum = total_cnt = 0

    month_bot_breakdown = {}
    month_pkg_breakdown = {}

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

            b_name = o.get("bot_username") or o.get("bot_key") or "Bot"
            bs = month_bot_breakdown.setdefault(b_name, {"cnt": 0, "sum": 0})
            bs["cnt"] += 1
            bs["sum"] += amt

            lbl = o.get("package_label") or "Other"
            ps = month_pkg_breakdown.setdefault(lbl, {"cnt": 0, "sum": 0})
            ps["cnt"] += 1
            ps["sum"] += amt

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

    bot_lines = []
    for bn, st in sorted(month_bot_breakdown.items(), key=lambda x: x[1]["sum"], reverse=True):
        prefix = "" if bn in ("Manual/Direct", "External/Direct") else "@"
        bot_lines.append(f"• {prefix}{html.escape(bn)}: {st['cnt']} ဦး – <b>{fmt_ks(st['sum'])}</b>")
    bot_block = "\n".join(bot_lines) if bot_lines else "• ယခုလ Approved စာရင်း မရှိသေးပါ"

    pkg_lines = [
        f"• {html.escape(lbl)}: {st['cnt']} ဦး – <b>{fmt_ks(st['sum'])}</b>"
        for lbl, st in sorted(month_pkg_breakdown.items(), key=lambda x: x[1]["sum"], reverse=True)
    ]
    pkg_block = "\n".join(pkg_lines) if pkg_lines else "• မရှိသေးပါ"

    return (
        f"📊 <b>VIP ဝင်ငွေစာရင်းချုပ် (Bot {len(bots)} ကောင် + အပြင်ဝင်ငွေ)</b>\n"
        f"<i>(Approve လုပ်ပြီးသားနှင့် အပြင်ပြေစာများကိုသာ ပေါင်းတွက်ထားသည်)</i>\n\n"
        f"<blockquote>"
        f"📅 <b>ယနေ့ ({today_str}):</b> {today_cnt} ဦး – <b>{fmt_ks(today_sum)}</b>\n"
        f"🗓️ <b>၇ ရက်စာ:</b> {d7_cnt} ဦး – <b>{fmt_ks(d7_sum)}</b>\n"
        f"🗓️ <b>၁၅ ရက်စာ:</b> {d15_cnt} ဦး – <b>{fmt_ks(d15_sum)}</b>\n"
        f"📆 <b>ယခုလစာ ({this_month}):</b> {month_cnt} ဦး – <b>{fmt_ks(month_sum)}</b>\n"
        f"💰 <b>စုစုပေါင်း (All Time):</b> {total_cnt} ဦး – <b>{fmt_ks(total_sum)}</b>"
        f"</blockquote>\n\n"
        f"🤖 <b>ယခုလ Source / Bot အလိုက် ဝင်ငွေ:</b>\n{bot_block}\n\n"
        f"📦 <b>ယခုလ Package အလိုက် ဝင်ငွေ:</b>\n{pkg_block}"
    )


def build_csv_export(period: str = ""):
    target_month = month_mm_str() if not period else period.strip().lower()
    rows = []
    total_amt = 0

    for o in db_data.get("orders", []):
        if o.get("status") != "approved":
            continue
        o_date = o.get("approved_date") or o.get("date") or ""
        if target_month != "all" and not o_date.startswith(target_month):
            continue
        amt = int(o.get("amount", 0))
        total_amt += amt
        rows.append([
            o_date,
            o.get("created_at_str", ""),
            o.get("order_id", ""),
            o.get("bot_username") or o.get("bot_key") or "",
            o.get("user_name", ""),
            f"@{o['username']}" if o.get("username") else "",
            str(o.get("user_id", "")),
            o.get("package_label", ""),
            amt,
            o.get("note", ""),
        ])

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Date", "Time", "Order ID", "Source/Bot", "Customer Name", "Username", "User ID", "Package", "Amount (Ks)", "Note"])
    writer.writerows(rows)
    writer.writerow([])
    writer.writerow(["TOTAL", "", f"{len(rows)} Orders", "", "", "", "", "", total_amt, ""])

    csv_bytes = buf.getvalue().encode("utf-8-sig")
    filename = f"vip_sales_{target_month}.csv"
    return csv_bytes, filename, len(rows), total_amt


# ====================================================
# 10. WEB SERVER (UPLOAD SLIP MINI APP + KEEP-AWAKE)
# ====================================================
@app.route("/", methods=["GET", "HEAD"])
@app.route("/health", methods=["GET", "HEAD"])
def health():
    names = ", ".join(f"@{u}" for u in bot_usernames.values())
    return f"Multi-Bot VIP ({names}) is alive! ({now_mm_str()})", 200


@app.route("/miniapp/upload")
def miniapp_upload():
    html_path = BASE_DIR / "upload.html"
    if html_path.exists():
        return send_file(html_path)
    return "upload.html ဖိုင် မတွေ့ပါ။", 404


@app.route("/api/upload-config")
def api_upload_config():
    bot_key = (request.args.get("bot") or PRIMARY_BOT_KEY).strip()
    if bot_key not in bots:
        bot_key = PRIMARY_BOT_KEY

    pkgs = []
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        sk = str(k)
        is_up = bool(pkg.get("is_upgrade") or sk.startswith("up_"))
        is_open = bool(pkg.get("open", True))

        if is_up and not is_open:
            continue

        pkgs.append({
            "key": sk,
            "label": pkg.get("label", f"{sk} Movies"),
            "price": pkg.get("price", ""),
            "unit_price": parse_ks(pkg.get("price", 0)),
            "open": is_open,
            "is_upgrade": is_up,
            "allow_qty": sk == "1",
        })
        if sk == "1":
            sp_str = db_data.get("special_price", "2,000 Ks")
            pkgs.append({
                "key": "special",
                "label": "1 Movie (အထူးကား)",
                "price": sp_str,
                "unit_price": parse_ks(sp_str),
                "open": is_open,
                "is_upgrade": False,
                "allow_qty": True,
            })

    return jsonify({
        "bot_open": is_bot_open(bot_key),
        "bot_username": bot_usernames.get(bot_key, ""),
        "payments": db_data.get("payments", []),
        "packages": pkgs,
    })


@app.route("/api/upload-slip", methods=["POST"])
def api_upload_slip():
    bot_key = (request.form.get("bot_key") or PRIMARY_BOT_KEY).strip()
    if bot_key not in bots:
        bot_key = PRIMARY_BOT_KEY

    if not is_bot_open(bot_key):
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

    active_bot = bots[bot_key]
    active_bot_name = bot_usernames.get(bot_key, bot_key)

    user_name = (request.form.get("user_name") or "Customer").strip()
    username = (request.form.get("username") or "").strip()
    pkg_key = (request.form.get("package") or "1").strip()
    note = (request.form.get("note") or "").strip()

    raw_qty = (request.form.get("qty") or "1").strip()
    qty = int(raw_qty) if raw_qty.isdigit() else 1
    qty = max(1, min(qty, 50))

    if pkg_key == "special":
        one_pkg = db_data["packages"].get("1", {"open": True})
        if not one_pkg.get("open", True):
            return jsonify({"ok": False, "error": "ဤ Package ကို ယာယီပိတ်ထားပါသည်။"}), 400
        base_label = "1 Movie (အထူးကား)"
        unit_ks = parse_ks(db_data.get("special_price", "2,000 Ks"))
    else:
        pkg = db_data["packages"].get(pkg_key)
        if not pkg:
            return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package မတွေ့ပါ။"}), 400
        if not pkg.get("open", True):
            return jsonify({"ok": False, "error": "ရွေးချယ်ထားသော Package ကို ယာယီပိတ်ထားပါသည်။"}), 400
        base_label = pkg.get("label", f"{pkg_key} Movies")
        unit_ks = parse_ks(pkg.get("price", ""))
        if pkg_key != "1":
            qty = 1

    amount_ks = unit_ks * qty
    pkg_label = f"{base_label} × {qty}" if qty > 1 else base_label

    slip_hash = hashlib.sha256(image_bytes).hexdigest()
    now_str = now_mm_str()

    with order_lock:
        used_slips = db_data.setdefault("used_slips", {})
        prev_record = used_slips.get(slip_hash)
        if prev_record:
            prev_time = prev_record.get("time", "")
            return jsonify({
                "ok": False,
                "error": f"ဤငွေလွှဲပြေစာကို ယခင်က အသုံးပြုပြီးသား ဖြစ်နေပါသည် ({prev_time})။ ပြေစာအသစ်ကိုသာ ပေးပို့ပေးပါ။",
            }), 409

        order_id = f"ORD-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"
        used_slips[slip_hash] = {
            "order_id": order_id,
            "bot_key": bot_key,
            "user": user_name,
            "user_id": user_id,
            "package": pkg_label,
            "time": now_str,
        }
        if len(used_slips) > 3000:
            for old_k in list(used_slips.keys())[:-3000]:
                del used_slips[old_k]

    uname_part = f" (@{html.escape(username)})" if username else ""
    safe_name = html.escape(user_name)
    safe_note = html.escape(note) if note else "-"

    base_caption = (
        f"🧾 <b>Payment Slip – #{order_id}</b>\n"
        f"🤖 <b>Bot:</b> @{html.escape(active_bot_name)}\n\n"
        f"<blockquote>"
        f"👤 <b>Customer:</b> {safe_name}{uname_part}\n"
        f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
        f"🎬 <b>Package:</b> {html.escape(pkg_label)}\n"
        f"💰 <b>ဈေးနှုန်း:</b> <b>{fmt_ks(amount_ks)}</b>\n"
        f"📝 <b>မှတ်ချက်:</b> {safe_note}\n"
        f"🕒 <b>အချိန်:</b> {now_str}"
        f"</blockquote>"
    )

    action_kb = get_order_action_buttons(order_id, amount_ks)
    tracked_msgs = []

    if SLIP_ARCHIVE_CHANNEL_ID:
        try:
            bio = io.BytesIO(image_bytes)
            bio.name = f"{order_id}.jpg"
            sent_ch = primary_bot.send_photo(
                SLIP_ARCHIVE_CHANNEL_ID,
                bio,
                caption=base_caption,
                parse_mode="HTML",
                reply_markup=action_kb,
            )
            tracked_msgs.append({
                "bot_key": PRIMARY_BOT_KEY,
                "chat_id": SLIP_ARCHIVE_CHANNEL_ID,
                "message_id": sent_ch.message_id,
            })
        except Exception as e:
            print(f"Slip Channel send error: {e}", flush=True)

    cached_fid = None
    for aid in ADMIN_IDS:
        try:
            if cached_fid:
                sent_dm = active_bot.send_photo(aid, cached_fid, caption=base_caption, parse_mode="HTML", reply_markup=action_kb)
            else:
                bio = io.BytesIO(image_bytes)
                bio.name = f"{order_id}.jpg"
                sent_dm = active_bot.send_photo(aid, bio, caption=base_caption, parse_mode="HTML", reply_markup=action_kb)
                if sent_dm and sent_dm.photo:
                    cached_fid = sent_dm.photo[-1].file_id
            tracked_msgs.append({
                "bot_key": bot_key,
                "chat_id": aid,
                "message_id": sent_dm.message_id,
            })
        except Exception as e:
            print(f"Admin DM slip send error ({aid}): {e}", flush=True)

    order_record = {
        "order_id": order_id,
        "bot_key": bot_key,
        "bot_username": active_bot_name,
        "user_id": user_id,
        "user_name": user_name,
        "username": username,
        "package_key": pkg_key,
        "package_label": pkg_label,
        "qty": qty,
        "amount": amount_ks,
        "note": note,
        "slip_hash": slip_hash,
        "status": "pending",
        "date": today_mm_str(),
        "approved_date": "",
        "created_at_str": now_str,
        "base_caption": base_caption,
        "tracked_msgs": tracked_msgs,
    }
    with order_lock:
        db_data.setdefault("orders", []).append(order_record)
        if len(db_data["orders"]) > 3000:
            db_data["orders"] = db_data["orders"][-3000:]
    save_db()

    try:
        active_bot.send_message(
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
        return

    ping_url = f"{BASE_URL}/health"
    while True:
        try:
            req = urllib.request.Request(ping_url, headers={"User-Agent": "KenBS-MultiBot/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                keep_awake_info["count"] += 1
                keep_awake_info["last_ping"] = now_mm_str()
                keep_awake_info["status"] = f"🟢 OK (HTTP {resp.status})"
            time.sleep(KEEP_AWAKE_SECONDS)
        except Exception as e:
            keep_awake_info["status"] = "⚠️ Retry နေသည်"
            print(f"Keep-Awake error: {e}", flush=True)
            time.sleep(30)


# ====================================================
# 11. ADMIN PANEL UI BUILDERS
# ====================================================
def build_admin_main_kb() -> InlineKeyboardMarkup:
    bot_on = db_data.get("bot_open", True)
    bot_label = "🤖 Bot အားလုံး : 🟢 ဖွင့်ထားသည် (နှိပ်၍ပိတ်ရန်)" if bot_on else "🤖 Bot အားလုံး : 🔴 ပိတ်ထားသည် (နှိပ်၍ဖွင့်ရန်)"
    bot_style = "success" if bot_on else "danger"

    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(
        StyledButton("➕ အပြင်ပြေစာ ထည့်ရန် (ပုံပါ + Lock)", callback_data="adm:add_ext_slip", style="success"),
        StyledButton("💰 ဝင်ငွေစာရင်းနှင့် Excel/CSV ထုတ်ရန်", callback_data="adm:report", style="success"),
        StyledButton(bot_label, callback_data="adm:toggle_bot", style=bot_style),
        StyledButton("🎛️ Bot တစ်ကောင်ချင်း အဖွင့် / အပိတ်", callback_data="adm:menu_bot_toggles", style="primary"),
        StyledButton("🏅 Tier Group သတ်မှတ်ရန် (P.1 / P.2 / P.3)", callback_data="adm:menu_tiers", style="primary"),
        StyledButton("📦 Package & Ready-Made Upgrade အဖွင့်/အပိတ်", callback_data="adm:menu_pkg_toggles", style="primary"),
        StyledButton("🏷️ ဈေးနှုန်းနှင့် Package / Upgrade ပြင်ရန်", callback_data="adm:menu_prices", style="primary"),
        StyledButton("🔗 Channel Link, Poster Link & Contact", callback_data="adm:menu_links", style="primary"),
        StyledButton("💳 ငွေလွှဲအကောင့် စီမံရန်", callback_data="adm:menu_pays", style="primary"),
        StyledButton("🎥 အသုံးပြုနည်း Video စီမံရန်", callback_data="adm:menu_video", style="primary"),
        StyledButton("📊 Setting အားလုံးကြည့်ရန်", callback_data="adm:status", style="primary"),
    )
    return markup


def build_cancel_kb() -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    markup.add(StyledButton("❌ ပယ်ဖျက်မည်", callback_data="adm:cancel", style="danger"))
    return markup


def build_settings_summary_text(bot_key: str) -> str:
    db_status = "✅ Channel Bio JSON (No Pin)" if (DB_CHANNEL_ID and db_file_id) else "⚠️ Local File (DB_CHANNEL_ID စစ်ပါ)"
    arch_status = "✅ ချိတ်ဆက်ပြီး" if SLIP_ARCHIVE_CHANNEL_ID else "⚠️ SLIP_ARCHIVE_CHANNEL_ID မထည့်ရသေးပါ"
    master_status = "🟢 ဖွင့်ထားသည်" if db_data.get("bot_open", True) else "🔴 ယာယီပိတ်ထားသည်"
    ka_line = f"{keep_awake_info['status']} (Last: {keep_awake_info['last_ping']})"
    vid_status = f"✅ ထည့်ပြီး ({(db_data.get('tutorial_video') or {}).get('updated_at') or '-'})" if has_tutorial_video() else "⚠️ မထည့်ရသေးပါ"

    bot_status_lines = []
    for bk in bots:
        icon = "🟢" if is_bot_open(bk) else "🔴"
        bot_status_lines.append(f"  • {icon} @{html.escape(bot_usernames.get(bk, bk))} ({bk})")

    tier_lines = []
    for tk in get_sorted_tier_keys():
        tg = db_data["tier_groups"][tk]
        val = get_tier_value(tk)
        if tg.get("chat_id"):
            tname = html.escape(tg.get("title") or str(tg["chat_id"]))
            tier_lines.append(f"  • ✅ <b>{html.escape(tg['slot'])}</b> ({fmt_ks(val)}): {tname}")
        else:
            tier_lines.append(f"  • ⚪ <b>{html.escape(tg['slot'])}</b> ({fmt_ks(val)}): မချိတ်ရသေးပါ")

    pay_lines = [
        f"  {i}. <b>{html.escape(p['type'])}</b> – <code>{html.escape(p['number'])}</code> ({html.escape(p['name'])})"
        for i, p in enumerate(db_data.get("payments", []), 1)
    ]
    pay_text = "\n".join(pay_lines) if pay_lines else "  မထည့်ရသေးပါ"

    pkg_lines = []
    for k in get_sorted_pkg_keys():
        pkg = db_data["packages"][k]
        icon = "🟢" if pkg.get("open", True) else "🔴"
        label = html.escape(pkg.get("label", f"{k} Movies"))
        price = html.escape(pkg.get("price", ""))
        links = pkg.get("links", [])
        if not links:
            pkg_lines.append(f"{icon} <b>{label}:</b> {price} (Link: 0)")
        else:
            l_strs = [f"   {i}. 🔗{(' (' + html.escape(item['name']) + ')') if item.get('name') else ''} {item['url']}" for i, item in enumerate(links, 1)]
            pkg_lines.append(f"{icon} <b>{label}:</b> {price}\n" + "\n".join(l_strs))

    return (
        f"⚙️ <b>Multi-Bot VIP Settings</b>\n\n"
        f"🔌 <b>Master Switch:</b> {master_status}\n"
        f"🤖 <b>Active Bots ({len(bots)}):</b>\n" + "\n".join(bot_status_lines) + "\n"
        f"💓 <b>Keep-Awake:</b> {html.escape(ka_line)}\n"
        f"🗄️ <b>Database:</b> {db_status}\n"
        f"📸 <b>Slip Channel:</b> {arch_status}\n"
        f"🎥 <b>Guide Video:</b> {html.escape(vid_status)}\n"
        f"🧾 <b>Orders:</b> {len(db_data.get('orders', []))} | Locked Slips: {len(db_data.get('used_slips', {}))}\n"
        f"🎬 <b>Poster Channel:</b> {html.escape(db_data.get('poster_link') or DEFAULT_POSTER_LINK)}\n"
        f"⭐ <b>အထူးကားဈေး:</b> {html.escape(db_data.get('special_price', '2,000 Ks'))}\n"
        f"📩 <b>Contacts:</b> {format_contacts_inline(bot_key)}\n\n"
        f"🏅 <b>Member ဟောင်း စစ်ဆေးမည့် Tier Groups:</b>\n" + "\n".join(tier_lines) + "\n\n"
        f"💳 <b>ငွေလွှဲအကောင့်များ:</b>\n{pay_text}\n\n"
        f"📦 <b>Package နှင့် Link များ:</b>\n" + "\n".join(pkg_lines)
    )


# ====================================================
# 12. REGISTER HANDLERS FOR EACH BOT
# ====================================================
def register_handlers(bot_key: str, b: telebot.TeleBot):

    def process_set_tier_group_msg(message, state) -> bool:
        """Tier Group Channel ID ကို Forward စာ/ပုံ/ဗီဒီယို (သို့) -100... ဂဏန်းဖြင့် လက်ခံသိမ်းဆည်းသည်။"""
        uid = message.chat.id
        tk = state["tier_key"]
        tg = db_data.setdefault("tier_groups", copy.deepcopy(DEFAULT_TIER_GROUPS)).get(tk)
        if not tg:
            admin_states.pop((bot_key, uid), None)
            return True

        chat_id, chat_title = extract_forwarded_chat(message)
        if not chat_id:
            raw_txt = (message.text or "").strip()
            if raw_txt.lstrip("-").isdigit():
                chat_id = int(raw_txt)
                try:
                    cinfo = primary_bot.get_chat(chat_id)
                    chat_title = cinfo.title or str(chat_id)
                except Exception:
                    chat_title = str(chat_id)

        if not chat_id:
            b.reply_to(
                message,
                "⚠️ <b>Channel ID မတွေ့ပါ!</b>\n\n"
                "ထို VIP Channel/Group ထဲမှ စာ (သို့) ပုံတစ်ခုကို ဤနေရာသို့ <b>Forward</b> ပို့ပေးပါ "
                "(သို့မဟုတ်) <code>-100xxxxxxxxxx</code> ID ဂဏန်းကို တိုက်ရိုက်ရိုက်ပို့ပေးပါ။",
                parse_mode="HTML",
                reply_markup=build_cancel_kb(),
            )
            return True

        tg["chat_id"] = int(chat_id)
        tg["title"] = chat_title or str(chat_id)
        admin_states.pop((bot_key, uid), None)
        save_db()

        val = get_tier_value(tk)
        b.reply_to(
            message,
            f"✅ <b>{html.escape(tg['slot'])}</b> ကို ချိတ်ဆက်ပြီးပါပြီ!\n\n"
            f"📢 Channel: <b>{html.escape(tg['title'])}</b>\n"
            f"🆔 ID: <code>{tg['chat_id']}</code>\n"
            f"💰 တန်ဖိုး: <b>{fmt_ks(val)}</b>\n\n"
            f"<i>(Bot 1 ကို ဤ Channel ထဲ Admin ထည့်ထားပြီးဖြစ်ပါက Member ဟောင်းများ Join Request ပို့ချိန် အလိုအလျောက် တွက်ပေါင်းပြပေးပါမည်)</i>",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )
        return True

    def send_customer_menu(chat_id: int, user, with_reply_kb: bool = True):
        display_name = get_user_display(user)
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        if with_reply_kb and not is_admin(chat_id):
            b.send_message(
                chat_id,
                f"မင်္ဂလာပါ <b>{display_name}</b> ခင်ဗျာ 🙏\n"
                f"အောက်ခြေခလုတ်များမှတစ်ဆင့် အလွယ်တကူ ကြည့်ရှုဝယ်ယူနိုင်ပါသည် 👇",
                parse_mode="HTML",
                reply_markup=get_customer_reply_kb(bot_key, user.id, full_name),
            )
        b.send_message(
            chat_id,
            build_price_list_message(bot_key),
            parse_mode="HTML",
            reply_markup=get_main_buttons(bot_key, user.id, full_name),
            disable_web_page_preview=True,
        )

    def send_pay_screen(chat_id: int, user):
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        if not is_bot_open(bot_key) and not is_admin(chat_id):
            b.send_message(chat_id, build_closed_message(bot_key), parse_mode="HTML", reply_markup=get_closed_buttons())
            return
        kb = InlineKeyboardMarkup(row_width=1)
        upload_btn = make_upload_button(bot_key, user.id, full_name)
        if upload_btn:
            kb.add(upload_btn)
        b.send_message(
            chat_id,
            f"🧾 <b>ငွေလွှဲအကောင့်နှင့် ပြေစာပို့ရန်</b>\n\n"
            f"<blockquote>{format_payments_block()}</blockquote>\n\n"
            f"⚠️ <b>သတိပေးချက်:</b> မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> လုပ်သူဖြစ်စေ "
            f"ငွေလွှဲပြီးပါက Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်နေရာတွင်သာ မဖြစ်မနေ ထည့်ပေးပါဗျ 🙏",
            parse_mode="HTML",
            reply_markup=kb if kb.keyboard else None,
        )

    def send_poster_screen(chat_id: int):
        poster_btn = make_poster_button(style="primary")
        kb = InlineKeyboardMarkup(row_width=1)
        if poster_btn:
            kb.add(poster_btn)
        b.send_message(
            chat_id,
            "🖼️ <b>ရရှိနိုင်တဲ့ ဇာတ်လမ်း Poster များ</b>\n\n"
            "<blockquote>အောက်ပါခလုတ်ကို နှိပ်၍ ရရှိနိုင်သော ဇာတ်လမ်း Poster များကို ဝင်ရောက်ကြည့်ရှုနိုင်ပါသည် ခင်ဗျာ 🎬</blockquote>",
            parse_mode="HTML",
            reply_markup=kb if kb.keyboard else None,
        )

    def send_guide_screen(chat_id: int, user):
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        kb = InlineKeyboardMarkup(row_width=1)
        if is_bot_open(bot_key):
            upload_btn = make_upload_button(bot_key, user.id, full_name)
            if upload_btn:
                kb.add(upload_btn)
        poster_btn = make_poster_button(style="primary")
        if poster_btn:
            kb.add(poster_btn)

        markup = kb if kb.keyboard else None
        if has_tutorial_video():
            sent_ok = send_tutorial_video(bot_key, b, chat_id, build_guide_message(bot_key, compact=True), reply_markup=markup)
            if sent_ok:
                return

        b.send_message(
            chat_id,
            build_guide_message(bot_key, compact=False),
            parse_mode="HTML",
            reply_markup=markup,
            disable_web_page_preview=True,
        )

    @b.chat_join_request_handler()
    def handle_join_request(req):
        user = req.from_user
        chat = req.chat
        display_name = get_user_display(user)
        channel_title = html.escape(chat.title or "VIP Channel")
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"
        daily_members_log.setdefault(today_mm_str(), set()).add(display_name)

        jr_key = f"{chat.id}:{user.id}"
        now_ts = time.time()
        should_dm = False

        with jr_lock:
            cleanup_old_join_requests()
            existing = join_requests.get(jr_key)
            if existing and existing.get("status") != "pending" and (now_ts - existing.get("ts", 0)) < 60:
                return
            if not existing or existing.get("status") != "pending" or (now_ts - existing.get("ts", 0)) > 600:
                join_requests[jr_key] = {
                    "chat_id": chat.id,
                    "user_id": user.id,
                    "channel_title": chat.title or "VIP Channel",
                    "status": "pending",
                    "dm_sent": False,
                    "dm_bot_key": None,
                    "ts": now_ts,
                    "tracked_msgs": [],
                }
            jr_entry = join_requests[jr_key]
            if not jr_entry["dm_sent"]:
                jr_entry["dm_sent"] = True
                jr_entry["dm_bot_key"] = bot_key
                should_dm = True

        # Customer ဆီ ၁ စောင်တည်းသာ ပို့ပေးမည်
        if should_dm:
            try:
                if not is_bot_open(bot_key):
                    b.send_message(user.id, build_closed_message(bot_key), parse_mode="HTML", reply_markup=get_closed_buttons())
                else:
                    b.send_message(
                        user.id,
                        f"မင်္ဂလာပါ <b>{display_name}</b> ခင်ဗျာ 🙏\n\n"
                        f"📢 <b>{channel_title}</b> သို့ Join Request ပေးပို့ထားတာကို တွေ့ရှိရပါသည်။\n\n"
                        f"<blockquote>{format_payments_block()}</blockquote>\n\n"
                        f"⚠️ <b>သတိပေးချက်:</b> မန်ဘာအသစ်ဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> ဖြစ်စေ ငွေလွှဲပြီးပါက "
                        f"Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်နေရာတွင်သာ မဖြစ်မနေ ထည့်ပေးပါဗျ 🙏\n\n"
                        f"📩 <b>ဆက်သွယ်ရန်:</b> {format_contacts_inline(bot_key)}",
                        parse_mode="HTML",
                        reply_markup=get_main_buttons(bot_key, user.id, full_name),
                    )
            except Exception as e:
                print(f"Join request DM error ({bot_key}): {e}", flush=True)
                with jr_lock:
                    jr_entry["dm_sent"] = False

        base_admin_text = (
            f"🚪 <b>Channel Join Request အသစ်!</b> (@{html.escape(bot_usernames.get(bot_key, bot_key))})\n\n"
            f"📢 Channel: <b>{channel_title}</b>\n"
            f"👤 Customer: {display_name}\n"
            f"🆔 User ID: <code>{user.id}</code>"
        )
        pay_state = build_jr_payment_state(user.id)
        admin_text = f"{base_admin_text}\n{pay_state['text_block']}" if pay_state["text_block"] else base_admin_text
        markup = build_jr_markup(chat.id, user.id, pay_state)

        for aid in ADMIN_IDS:
            try:
                sent = b.send_message(aid, admin_text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
                with jr_lock:
                    if jr_entry["status"] == "pending":
                        jr_entry["tracked_msgs"].append({
                            "bot_key": bot_key,
                            "chat_id": aid,
                            "message_id": sent.message_id,
                            "base_text": base_admin_text,
                            "text": admin_text,
                        })
                    else:
                        final_line = jr_entry.get("status_line") or "✅ [လုပ်ဆောင်ပြီးပါပြီ]"
                        try:
                            b.edit_message_text(f"{admin_text}\n\n{final_line}", chat_id=aid, message_id=sent.message_id, parse_mode="HTML", reply_markup=None)
                        except Exception:
                            pass
            except Exception as e:
                print(f"JR admin notify error ({bot_key}/{aid}): {e}", flush=True)

    # --- Customer Commands ---
    @b.message_handler(commands=["start", "help"])
    def cmd_start(message):
        user = message.from_user
        uid = message.chat.id
        display_name = get_user_display(user)
        daily_members_log.setdefault(today_mm_str(), set()).add(display_name)

        if is_admin(uid):
            ensure_admin_menu(bot_key, b, uid)
            send_customer_menu(uid, user, with_reply_kb=False)
            return

        if not is_bot_open(bot_key):
            b.reply_to(message, build_closed_message(bot_key), parse_mode="HTML", reply_markup=get_closed_buttons())
            return

        notify_admins(
            b,
            f"🔔 <b>Customer အသစ် (@{html.escape(bot_usernames.get(bot_key, bot_key))})</b>\n"
            f"👤 Customer: {display_name}\n"
            f"🆔 User ID: <code>{user.id}</code>\n\n"
            f"💡 <i>(ဤစာကို Reply ထောက်ပြီး စာ/ပုံ ပြန်ပို့နိုင်သည်)</i>",
        )
        send_customer_menu(uid, user, with_reply_kb=True)

    @b.message_handler(commands=["pay"])
    def cmd_pay(message):
        send_pay_screen(message.chat.id, message.from_user)

    @b.message_handler(commands=["poster"])
    def cmd_poster(message):
        send_poster_screen(message.chat.id)

    @b.message_handler(commands=["guide"])
    def cmd_guide(message):
        send_guide_screen(message.chat.id, message.from_user)

    @b.message_handler(commands=["myid"])
    def cmd_myid(message):
        role = "👑 Admin" if is_admin(message.chat.id) else "👤 Customer"
        b.reply_to(message, f"🆔 <b>သင့် Telegram ID:</b> <code>{message.chat.id}</code>\n📌 <b>အဆင့်:</b> {role}", parse_mode="HTML")

    # --- Admin Commands (Hidden from Customer Menu) ---
    @b.message_handler(commands=["admin"])
    def cmd_admin(message):
        uid = message.chat.id
        if not ADMIN_IDS:
            ADMIN_IDS.add(uid)
        if not is_admin(uid):
            return
        ensure_admin_menu(bot_key, b, uid)
        admin_states.pop((bot_key, uid), None)
        b.reply_to(
            message,
            f"🛠️ <b>Admin ထိန်းချုပ်ခန်း (@{html.escape(bot_usernames.get(bot_key, bot_key))})</b>\n\n"
            f"<blockquote>Setting များအားလုံးသည် Bot {len(bots)} ကောင်လုံးတွင် တစ်ပြိုင်နက် သက်ရောက်ပါမည်။\n"
            f"📌 Commands: /report, /export, /addsale, /delorder, /settings</blockquote>",
            parse_mode="HTML",
            reply_markup=build_admin_main_kb(),
        )

    @b.message_handler(commands=["cancel"])
    def cmd_cancel(message):
        uid = message.chat.id
        if is_admin(uid) and (bot_key, uid) in admin_states:
            admin_states.pop((bot_key, uid), None)
            b.reply_to(message, "✅ လုပ်ဆောင်ချက်ကို ပယ်ဖျက်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())

    @b.message_handler(commands=["report"])
    def cmd_report(message):
        if not is_admin(message.chat.id):
            return
        kb = InlineKeyboardMarkup(row_width=1)
        kb.add(StyledButton("📥 ယခုလစာ Excel/CSV ဖိုင်ထုတ်မည်", callback_data="adm:export_month", style="success"))
        b.reply_to(message, build_revenue_report_text(), parse_mode="HTML", reply_markup=kb)

    @b.message_handler(commands=["export"])
    def cmd_export(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        period = parts[1].strip() if len(parts) > 1 else ""
        csv_bytes, filename, count, total_amt = build_csv_export(period)
        bio = io.BytesIO(csv_bytes)
        bio.name = filename
        label = "All Time" if period.lower() == "all" else (period or month_mm_str())
        b.send_document(
            message.chat.id,
            bio,
            caption=f"📥 <b>VIP ဝင်ငွေစာရင်း Excel/CSV ({html.escape(label)})</b>\n🧾 Orders: <b>{count}</b> | 💰 စုစုပေါင်း: <b>{fmt_ks(total_amt)}</b>",
            parse_mode="HTML",
        )

    @b.message_handler(commands=["addsale"])
    def cmd_addsale(message):
        if not is_admin(message.chat.id):
            return
        content = message.text[8:].strip()
        parts = [x.strip() for x in content.split("|")]
        amt = parse_ks(parts[0]) if parts else 0
        if amt <= 0 or len(parts) < 2 or not parts[1]:
            b.reply_to(
                message,
                "⚠️ <b>အပြင်မှ ငွေလွှဲစာရင်းထည့်နည်း (ပုံမပါ)</b>\n\n"
                "<code>/addsale ငွေပမာဏ | Package | Customerနာမည်</code>\n"
                "ဥပမာ – <code>/addsale 3000 | 1 Movie x3 | Mg Mg</code>\n\n"
                "💡 <i>ပြေစာပုံပါ Slip Channel ထဲသိမ်းချင်ပါက /admin → ➕ အပြင်ပြေစာ ထည့်ရန် ကို နှိပ်ပါ။</i>",
                parse_mode="HTML",
            )
            return

        pkg_label = parts[1]
        cust_name = parts[2] if len(parts) >= 3 and parts[2] else "Direct Customer"
        order_id = f"MAN-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"
        now_str = now_mm_str()
        today_s = today_mm_str()

        record = {
            "order_id": order_id,
            "bot_key": "manual",
            "bot_username": "Manual/Direct",
            "user_id": 0,
            "user_name": cust_name,
            "username": "",
            "package_key": "manual",
            "package_label": pkg_label,
            "amount": amt,
            "note": "Manual /addsale",
            "slip_hash": "",
            "status": "approved",
            "date": today_s,
            "approved_date": today_s,
            "created_at_str": now_str,
            "handled_by": message.from_user.id,
            "handled_at": now_str,
            "tracked_msgs": [],
        }
        with order_lock:
            db_data.setdefault("orders", []).append(record)
        save_db()

        b.reply_to(
            message,
            f"✅ <b>အပြင်ဝင်ငွေ စာရင်းသွင်းပြီးပါပြီ!</b>\n\n"
            f"🧾 ID: <code>{order_id}</code>\n"
            f"👤 Customer: {html.escape(cust_name)}\n"
            f"🎬 Package: {html.escape(pkg_label)}\n"
            f"💰 ပမာဏ: <b>{fmt_ks(amt)}</b>",
            parse_mode="HTML",
        )

    @b.message_handler(commands=["delorder"])
    def cmd_delorder(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            b.reply_to(message, "⚠️ ဥပမာ – <code>/delorder ORD-1203-A1B2</code>", parse_mode="HTML")
            return

        oid = parts[1].strip().upper()
        with order_lock:
            order = find_order(oid)
            if not order:
                b.reply_to(message, f"❌ Order <code>{html.escape(oid)}</code> မတွေ့ပါ။", parse_mode="HTML")
                return
            old_amt = order.get("amount", 0)
            old_status = order.get("status", "")
            order["status"] = "deleted"
            slip_hash = order.get("slip_hash")
            if slip_hash and slip_hash in db_data.get("used_slips", {}):
                if db_data["used_slips"][slip_hash].get("order_id") == order["order_id"]:
                    del db_data["used_slips"][slip_hash]
            save_db()

        admin_name = f"{message.from_user.first_name or ''} {message.from_user.last_name or ''}".strip() or "Admin"
        sync_order_messages(order, f"🗑️ <b>DELETED</b> by {html.escape(admin_name)} ({now_mm_str()})")
        b.reply_to(
            message,
            f"🗑️ Order <code>{order['order_id']}</code> ({fmt_ks(old_amt)}, ယခင်: {old_status}) ကို ဝင်ငွေစာရင်းထဲမှ ဖျက်လိုက်ပြီး Slip Lock ကိုပါ ပြန်ဖွင့်ပေးလိုက်ပါပြီ။",
            parse_mode="HTML",
        )

    @b.message_handler(commands=["settings", "setting", "links", "payments"])
    def cmd_settings(message):
        if not is_admin(message.chat.id):
            return
        b.reply_to(message, build_settings_summary_text(bot_key), parse_mode="HTML", disable_web_page_preview=True)

    @b.message_handler(commands=["botopen"])
    def cmd_bot_open(message):
        if not is_admin(message.chat.id):
            return
        db_data["bot_open"] = True
        for bk in bots:
            db_data.setdefault("bot_states", {})[bk] = True
        save_db()
        b.reply_to(message, "🟢 <b>Bot အားလုံးကို ပြန်လည်ဖွင့်လှစ်ပြီးပါပြီ!</b>", parse_mode="HTML")

    @b.message_handler(commands=["botclose"])
    def cmd_bot_close(message):
        if not is_admin(message.chat.id):
            return
        db_data["bot_open"] = False
        save_db()
        b.reply_to(message, "🔴 <b>Bot အားလုံးကို ခေတ္တယာယီပိတ်ထားပြီးပါပြီ။</b>", parse_mode="HTML")

    @b.message_handler(commands=["togglepkg"])
    def cmd_togglepkg(message):
        if not is_admin(message.chat.id):
            return
        parts = message.text.split()
        if len(parts) < 2 or parts[1] not in db_data["packages"]:
            b.reply_to(message, "⚠️ ဥပမာ – <code>/togglepkg 10</code> သို့မဟုတ် <code>/togglepkg up_10_40</code>", parse_mode="HTML")
            return
        k = parts[1]
        pkg = db_data["packages"][k]
        pkg["open"] = not pkg.get("open", True)
        save_db()
        status = "🟢 ဖွင့်လိုက်ပါပြီ" if pkg["open"] else "🔴 ယာယီပိတ်လိုက်ပါပြီ"
        b.reply_to(message, f"📦 <b>{html.escape(pkg['label'])}</b> ကို {status}", parse_mode="HTML")

    @b.message_handler(commands=["sync"])
    def cmd_sync(message):
        if not is_admin(message.chat.id):
            return
        load_db()
        b.reply_to(message, "🔄 Database မှ Data အသစ်များကို Sync လုပ်ပြီးပါပြီ!")

    @b.message_handler(commands=["today"])
    def cmd_today(message):
        if not is_admin(message.chat.id):
            return
        t_str = today_mm_str()
        members = daily_members_log.get(t_str, set())
        if not members:
            b.reply_to(message, f"📅 ယနေ့ ({t_str}) ဝင်ရောက်လာသူ မရှိသေးပါ။")
        else:
            b.reply_to(message, f"📅 <b>ယနေ့ ({t_str}) ဝင်ရောက်လာသူများ ({len(members)} ဦး):</b>\n\n" + "\n".join(f"• {m}" for m in members), parse_mode="HTML")

    # --- Admin Panel Sub-Menus ---
    def render_bot_toggles(call):
        markup = InlineKeyboardMarkup(row_width=1)
        for bk in bots:
            is_on = bool(db_data.get("bot_states", {}).get(bk, True))
            uname = bot_usernames.get(bk, bk)
            markup.add(StyledButton(f"@{uname} ({bk}) : {'🟢 ဖွင့်' if is_on else '🔴 ပိတ်'}", callback_data=f"adm:toggle_single_bot:{bk}", style="success" if is_on else "danger"))
        markup.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
        master_note = "" if db_data.get("bot_open", True) else "\n\n⚠️ <i>(မှတ်ချက်: Master Switch ပိတ်ထားပါသဖြင့် Bot အားလုံး ယာယီပိတ်နေပါသည်)</i>"
        b.edit_message_text(f"🎛️ <b>Bot တစ်ကောင်ချင်းစီ အဖွင့် / အပိတ်</b>{master_note}", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup)

    def render_tiers_menu(call):
        markup = InlineKeyboardMarkup(row_width=1)
        lines = []
        for tk in get_sorted_tier_keys():
            tg = db_data["tier_groups"][tk]
            val = get_tier_value(tk)
            cid = tg.get("chat_id")
            if cid:
                title = html.escape(tg.get("title") or str(cid))
                lines.append(f"✅ <b>{html.escape(tg['slot'])}</b> ({fmt_ks(val)})\n   └ {title} (<code>{cid}</code>)")
                markup.add(StyledButton(f"✏️ {tg['slot']} ပြောင်း / ဖျက်ရန်", callback_data=f"adm:tier_detail:{tk}", style="success"))
            else:
                lines.append(f"⚪ <b>{html.escape(tg['slot'])}</b> ({fmt_ks(val)}) – <i>မချိတ်ရသေးပါ</i>")
                markup.add(StyledButton(f"➕ {tg['slot']} ချိတ်ဆက်ရန်", callback_data=f"adm:set_tier:{tk}", style="primary"))

        markup.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"))
        b.edit_message_text(
            "🏅 <b>Member ဟောင်း စစ်ဆေးမည့် Tier Group များ (P.1 / P.2 / P.3)</b>\n\n"
            "<blockquote>Bot မလုပ်ခင်က ဝင်ထားသော Member ဟောင်းများ Join Request ပို့ချိန် မူလ Group တန်ဖိုး (5,000 / 6,000 / 8,000) နှင့် အသစ်လွှဲငွေကို အလိုအလျောက် ပေါင်းပြပေးရန် ဤနေရာတွင် တစ်ခါတည်း ချိတ်ထားပေးပါ။</blockquote>\n\n"
            + "\n".join(lines),
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=markup,
        )

    def render_tier_detail(call, tk: str):
        tg = db_data.get("tier_groups", {}).get(tk)
        if not tg:
            return render_tiers_menu(call)
        val = get_tier_value(tk)
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(
            StyledButton("🔄 Channel အသစ် ပြန်ချိတ်မည်", callback_data=f"adm:set_tier:{tk}", style="primary"),
            StyledButton("🗑️ ချိတ်ဆက်မှု ဖျက်မည်", callback_data=f"adm:clear_tier:{tk}", style="danger"),
            StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_tiers", style="primary"),
        )
        b.edit_message_text(
            f"🏅 <b>{html.escape(tg['slot'])}</b>\n\n"
            f"📢 Channel: <b>{html.escape(tg.get('title') or '-')}</b>\n"
            f"🆔 ID: <code>{tg.get('chat_id') or '-'}</code>\n"
            f"💰 တန်ဖိုး: <b>{fmt_ks(val)}</b>",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=markup,
        )

    def render_pkg_toggles(call):
        markup = InlineKeyboardMarkup(row_width=1)
        for k in get_sorted_pkg_keys():
            pkg = db_data["packages"][k]
            is_on = pkg.get("open", True)
            markup.add(StyledButton(f"{pkg['label']} – {pkg['price']} : {'🟢 ဖွင့်' if is_on else '🔴 ပိတ်'}", callback_data=f"adm:toggle_pkg:{k}", style="success" if is_on else "danger"))
        markup.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
        b.edit_message_text(
            "📦 <b>Package နှင့် Ready-Made Upgrade အဖွင့် / အပိတ်</b>\n<i>(နှိပ်လိုက်ရုံဖြင့် ချက်ချင်း အဖွင့်/အပိတ် ပြောင်းလဲမည်)</i>",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=markup,
        )

    def render_prices_menu(call):
        markup = InlineKeyboardMarkup(row_width=1)
        for k in get_sorted_pkg_keys():
            pkg = db_data["packages"][k]
            markup.add(StyledButton(f"✏️ {pkg['label']} ({pkg['price']})", callback_data=f"adm:edit_price:{k}", style="primary"))
        markup.add(
            StyledButton(f"⭐ အထူးကားဈေး ပြင်ရန် ({db_data.get('special_price', '2,000 Ks')})", callback_data="adm:edit_special", style="primary"),
            StyledButton("➕ ပုံမှန် Package အသစ်ထည့်ရန်", callback_data="adm:add_pkg", style="success"),
            StyledButton("⬆️ Upgrade အသစ်ထည့်ရန် (Auto Emoji)", callback_data="adm:add_upgrade", style="success"),
            StyledButton("🗑️ Package / Upgrade ဖျက်ရန်", callback_data="adm:del_pkg_list", style="danger"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"),
        )
        b.edit_message_text("🏷️ <b>ဈေးနှုန်းနှင့် Package / Upgrade စီမံခန်း</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup)

    def render_links_menu(call):
        markup = InlineKeyboardMarkup(row_width=1)
        for k in get_sorted_pkg_keys():
            pkg = db_data["packages"][k]
            markup.add(StyledButton(f"🔗 {pkg['label']} Links ({len(pkg.get('links', []))} ခု)", callback_data=f"adm:link_pkg:{k}", style="primary"))
        markup.add(
            StyledButton("🎬 Poster Channel Link ပြင်ရန်", callback_data="adm:edit_poster_link", style="success"),
            StyledButton("📩 ဆက်သွယ်ရန် Contact ပြင်ရန်", callback_data="adm:edit_contacts", style="success"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
        )
        b.edit_message_text("🔗 <b>Channel Link, Poster Link နှင့် Contact စီမံခန်း</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup)

    def render_pkg_links_detail(call, pkg_key: str):
        pkg = db_data["packages"].get(pkg_key)
        if not pkg:
            return render_links_menu(call)
        links = pkg.get("links", [])
        lines = []
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(StyledButton(f"➕ {pkg['label']} ထဲ Link အသစ်ထည့်ရန်", callback_data=f"adm:add_link:{pkg_key}", style="success"))
        for i, item in enumerate(links):
            nm = item.get("name") or f"Link {i + 1}"
            lines.append(f"{i + 1}. <b>{html.escape(nm)}</b>: {item['url']}")
            markup.add(StyledButton(f"🗑️ ဖျက်ရန် – {i + 1}. {nm[:24]}", callback_data=f"adm:del_link:{pkg_key}:{i}", style="danger"))
        markup.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_links", style="primary"))
        b.edit_message_text(f"🔗 <b>{html.escape(pkg['label'])} – Links</b>\n\n" + ("\n".join(lines) if lines else "Link မထည့်ရသေးပါ။"), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)

    def render_pays_menu(call):
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(
            StyledButton("➕ ငွေလွှဲအကောင့် အသစ်ထည့်ရန်", callback_data="adm:add_pay", style="success"),
            StyledButton("🗑️ ရှိပြီးသားအကောင့် ဖျက်ရန်", callback_data="adm:del_pay_list", style="danger"),
            StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"),
        )
        b.edit_message_text(f"💳 <b>ငွေလွှဲအကောင့် စီမံခန်း</b>\n\n<blockquote>{format_payments_block()}</blockquote>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=markup)

    def render_video_menu(call):
        tv = db_data.get("tutorial_video") or {}
        has_v = has_tutorial_video()
        status_txt = (
            f"✅ <b>Video ထည့်ပြီးသား</b> (Updated: {html.escape(tv.get('updated_at') or '-')})\n"
            f"🤖 Bot {len(bots)} ကောင်လုံးတွင် အလိုအလျောက် Sync လုပ်၍ ပြသပေးပါမည်။"
            if has_v
            else "⚠️ <b>Video မထည့်ရသေးပါ</b>\nVideo ထည့်လိုက်သည်နှင့် Customer များ၏ /start နှင့် /guide တွင် အလိုအလျောက် ပေါ်လာပါမည်။"
        )
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(StyledButton("➕ Video အသစ်တင် / ပြောင်းမည်", callback_data="adm:upload_video", style="success"))
        if has_v:
            markup.add(
                StyledButton("▶️ လက်ရှိ Video စမ်းကြည့်မည်", callback_data="adm:preview_video", style="primary"),
                StyledButton("🗑️ လက်ရှိ Video ဖျက်မည်", callback_data="adm:del_video", style="danger"),
            )
        markup.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
        b.edit_message_text(
            f"🎥 <b>အသုံးပြုနည်း Video စီမံခန်း</b>\n\n{status_txt}",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            parse_mode="HTML",
            reply_markup=markup,
        )

    @b.callback_query_handler(func=lambda call: True)
    def handle_callbacks(call):
        data = call.data
        user = call.from_user
        uid = user.id
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

        # --- Customer Navigation & Video Callbacks ---
        if data == "menu_main":
            b.answer_callback_query(call.id)
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.edit_message_text(build_closed_message(bot_key), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=get_closed_buttons())
                return
            try:
                b.edit_message_text(
                    build_price_list_message(bot_key),
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=get_main_buttons(bot_key, uid, full_name),
                    disable_web_page_preview=True,
                )
            except Exception:
                send_customer_menu(call.message.chat.id, user, with_reply_kb=False)
            return

        if data == "menu_upgrades":
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.answer_callback_query(call.id, "⚠️ VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return
            b.answer_callback_query(call.id)
            try:
                b.edit_message_text(
                    build_upgrade_list_message(bot_key),
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=get_upgrade_menu_buttons(bot_key, uid, full_name),
                    disable_web_page_preview=True,
                )
            except Exception:
                b.send_message(
                    call.message.chat.id,
                    build_upgrade_list_message(bot_key),
                    parse_mode="HTML",
                    reply_markup=get_upgrade_menu_buttons(bot_key, uid, full_name),
                    disable_web_page_preview=True,
                )
            return

        if data == "show_guide_video":
            b.answer_callback_query(call.id, "🎥 အသုံးပြုနည်း Video ပို့ပေးနေပါသည်...")
            send_guide_screen(call.message.chat.id, user)
            return

        # --- Customer Package & Upgrade Buttons ---
        if data.startswith("pkg_"):
            if not is_bot_open(bot_key) and not is_admin(uid):
                b.answer_callback_query(call.id, "⚠️ VIP Member လက်ခံခြင်း ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                b.send_message(call.message.chat.id, build_closed_message(bot_key), parse_mode="HTML", reply_markup=get_closed_buttons())
                return

            pkg_key = data.split("_", 1)[1]
            pkg = db_data["packages"].get(pkg_key)
            if not pkg:
                b.answer_callback_query(call.id, "Package မတွေ့ပါ။")
                return
            if not pkg.get("open", True) and not is_admin(uid):
                b.answer_callback_query(call.id, f"🔴 {pkg.get('label')} ကို ခေတ္တယာယီပိတ်ထားပါသည်။", show_alert=True)
                return

            b.answer_callback_query(call.id)
            label = pkg.get("label", f"{pkg_key} Movies")
            price = pkg.get("price", "")
            links = pkg.get("links", [])
            is_up = bool(pkg.get("is_upgrade") or pkg_key.startswith("up_"))
            pay_block = format_payments_block()

            markup = InlineKeyboardMarkup(row_width=1)
            link_lines = []
            for i, item in enumerate(links, 1):
                url = item["url"]
                nm = item.get("name") or (f"Channel {i}" if len(links) > 1 else label)
                link_lines.append(f"🔗 <b>{html.escape(nm)}:</b> {url}")
                if url.startswith("http"):
                    btn_text = f"🎬 {nm} ဝင်ကြည့်ရန်" if pkg_key == "1" else f"🔗 {nm} Join Request ရန်"
                    markup.add(StyledButton(btn_text, url=url, style="primary"))

            upload_btn = make_upload_button(bot_key, uid, full_name, pkg_key)
            if upload_btn:
                markup.add(upload_btn)

            links_block = ("\n📢 <b>Channel Link များ</b>\n" + "\n".join(link_lines) + "\n") if link_lines else ""
            qty_tip = "\n💡 <i>(ပြေစာတင်သည့်နေရာတွင် ၂ ကား / ၃ ကားနှင့်အထက် တိုးရွေးနိုင်ပါသည်)</i>" if pkg_key == "1" else ""
            warn_prefix = "သက်တမ်းတိုး / Upgrade ငွေလွှဲပြီးပါက" if is_up else "မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ သက်တမ်းတိုးဖြစ်စေ ငွေလွှဲပြီးပါက"
            msg_text = (
                f"🎬 <b>Package:</b> {html.escape(label)}\n"
                f"💰 <b>ကျသင့်ငွေ:</b> <b>{html.escape(price)}</b>{qty_tip}\n\n"
                f"<blockquote>{pay_block}</blockquote>\n"
                f"{links_block}\n"
                f"⚠️ <b>သတိပေးချက်:</b> {warn_prefix} Chat ထဲ ပုံတိုက်ရိုက်မပို့ဘဲ "
                f"အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှတစ်ဆင့်သာ မဖြစ်မနေ ထည့်ပေးပါဗျ 🙏"
            )
            b.send_message(call.message.chat.id, msg_text, parse_mode="HTML", reply_markup=markup if markup.keyboard else None, disable_web_page_preview=True)
            return

        # --- Admin-Only Callbacks ---
        if not is_admin(uid):
            b.answer_callback_query(call.id, "⛔ Admin သီးသန့်ဖြစ်ပါသည်။", show_alert=True)
            return

        # --- Order Approve / Edit Amount / Reject ---
        if data.startswith("ord:"):
            parts = data.split(":")
            action = parts[1]
            order_id = parts[2]
            order = find_order(order_id)
            if not order:
                b.answer_callback_query(call.id, "❌ Order မှတ်တမ်း မတွေ့ပါ။", show_alert=True)
                return

            if action == "acc":
                finalize_order_approve(order, order.get("amount", 0), user, call, b)
                return

            if action == "edit":
                if order.get("status") != "pending":
                    b.answer_callback_query(call.id, f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                    return
                b.answer_callback_query(call.id, "ငွေပမာဏအမှန်ကို ရွေးချယ်ပါ")
                b.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=get_edit_amount_buttons(order_id))
                return

            if action == "back":
                b.answer_callback_query(call.id)
                b.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=get_order_action_buttons(order_id, order.get("amount", 0)))
                return

            if action == "setamt":
                finalize_order_approve(order, int(parts[3]), user, call, b)
                return

            if action == "custom":
                if order.get("status") != "pending":
                    b.answer_callback_query(call.id, f"⚠️ ဤ Order ကို {order.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                    return
                admin_states[(bot_key, uid)] = {"action": "approve_custom_amt", "order_id": order_id}
                b.answer_callback_query(call.id)
                b.send_message(
                    uid,
                    f"✍️ Order <code>{order_id}</code> အတွက် အတည်ပြုမည့် <b>ငွေပမာဏ (ဂဏန်းသီးသန့်)</b> ရိုက်ထည့်ပေးပါ။\n\nဥပမာ – <code>3000</code>",
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            if action == "rej":
                finalize_order_reject(order, user, call, b)
                return

        # --- Join Request Info Popup / Accept / Decline (Multi-Bot Sync) ---
        if data.startswith("jr:"):
            _, action, cid_s, tid_s = data.split(":")
            chat_id, target_id = int(cid_s), int(tid_s)

            if action == "info":
                pay_state = build_jr_payment_state(target_id)
                b.answer_callback_query(call.id, pay_state["alert_text"], show_alert=True)
                return

            jr_key = f"{chat_id}:{target_id}"
            handled_bot_name = bot_usernames.get(bot_key, bot_key)

            with jr_lock:
                jr_entry = join_requests.get(jr_key)
                if jr_entry and jr_entry.get("status") != "pending":
                    b.answer_callback_query(call.id, "⚠️ ဤ Join Request ကို လုပ်ဆောင်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
                    return

            try:
                if action == "acc":
                    b.approve_chat_join_request(chat_id, target_id)
                    status_val = "approved"
                    status_line = f"✅ <b>[Admin ({html.escape(full_name)}) မှ @{html.escape(handled_bot_name)} တွင် လက်ခံပြီးပါပြီ]</b>"
                    cust_msg = (
                        "🎉 <b>ဂုဏ်ယူပါတယ်ခင်ဗျာ!</b>\n\n"
                        "✅ လူကြီးမင်း၏ VIP Channel Join Request ကို Admin မှ လက်ခံ (Accept) ပေးလိုက်ပါပြီ။ ဝင်ရောက်ကြည့်ရှုနိုင်ပါပြီဗျ 🙏"
                    )
                    toast = "✅ Channel ထဲ လက်ခံပြီးပါပြီ! (ကျန် Bot များတွင် ခလုတ်ဖျောက်ပြီး)"
                else:
                    b.decline_chat_join_request(chat_id, target_id)
                    status_val = "declined"
                    status_line = f"❌ <b>[Admin ({html.escape(full_name)}) မှ @{html.escape(handled_bot_name)} တွင် ငြင်းပယ်ပြီးပါပြီ]</b>"
                    cust_msg = (
                        "⚠️ <b>Admin မှ အကြောင်းကြားစာ</b>\n\n"
                        "လူကြီးမင်း၏ Channel Join Request ကို ငြင်းပယ်ထားပါသည်။ "
                        "<b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်မှတစ်ဆင့် ပြေစာပေးပို့ပြီးမှ ပြန်လည် Join Request နှိပ်ပေးပါခင်ဗျာ 🙏"
                    )
                    toast = "❌ ငြင်းပယ်ပြီးပါပြီ! (ကျန် Bot များတွင် ခလုတ်ဖျောက်ပြီး)"

                with jr_lock:
                    if jr_entry:
                        jr_entry["status"] = status_val
                        jr_entry["status_line"] = status_line
                        tracked = copy.deepcopy(jr_entry)
                    else:
                        tracked = None

                if tracked:
                    sync_join_request_messages(tracked, status_line)
                    dm_bot = bots.get(tracked.get("dm_bot_key")) or b
                else:
                    dm_bot = b
                    try:
                        b.edit_message_text((call.message.text or "") + f"\n\n{status_line}", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=None)
                    except Exception:
                        pass

                try:
                    dm_bot.send_message(target_id, cust_msg, parse_mode="HTML")
                except Exception:
                    pass

                b.answer_callback_query(call.id, toast)
            except Exception as e:
                b.answer_callback_query(call.id, f"လုပ်ဆောင်မရပါ: {e}", show_alert=True)
            return

        # --- Admin Panel ---
        if data.startswith("adm:"):
            if data in ("adm:main", "adm:cancel"):
                admin_states.pop((bot_key, uid), None)
                b.answer_callback_query(call.id)
                b.edit_message_text(f"🛠️ <b>Admin ထိန်းချုပ်ခန်း (@{html.escape(bot_usernames.get(bot_key, bot_key))})</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_admin_main_kb())
                return

            if data == "adm:menu_tiers":
                b.answer_callback_query(call.id)
                return render_tiers_menu(call)

            if data.startswith("adm:tier_detail:"):
                b.answer_callback_query(call.id)
                return render_tier_detail(call, data.split(":", 2)[2])

            if data.startswith("adm:set_tier:"):
                tk = data.split(":", 2)[2]
                tg = db_data.get("tier_groups", {}).get(tk)
                if not tg:
                    return render_tiers_menu(call)
                admin_states[(bot_key, uid)] = {"action": "set_tier_group", "tier_key": tk}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    f"🏅 <b>{html.escape(tg['slot'])} ချိတ်ဆက်ရန်</b>\n\n"
                    f"ထို <b>{html.escape(tg['slot'])}</b> Channel/Group ထဲမှ စာ (သို့) ပုံတစ်ခုကို ဤ Bot ထံ <b>Forward</b> ပို့ပေးပါ။\n\n"
                    f"<i>(သို့မဟုတ် <code>-100xxxxxxxxxx</code> Channel ID ကို တိုက်ရိုက်ရိုက်ပို့နိုင်ပါသည်)</i>",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            if data.startswith("adm:clear_tier:"):
                tk = data.split(":", 2)[2]
                tg = db_data.get("tier_groups", {}).get(tk)
                if tg:
                    tg["chat_id"] = None
                    tg["title"] = ""
                    save_db()
                    b.answer_callback_query(call.id, "🗑️ ချိတ်ဆက်မှု ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_tiers_menu(call)

            if data == "adm:add_ext_slip":
                admin_states[(bot_key, uid)] = {"action": "ext_slip_wait_photo"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "📸 <b>အပြင်ပြေစာ ထည့်သွင်းရန် (အဆင့် ၁/၂)</b>\n\n"
                    "Customer က Personal Chat / Facebook မှ ပို့လာသော <b>ငွေလွှဲပြေစာပုံ</b> ကို ဤနေရာသို့ ပေးပို့ (သို့မဟုတ် Forward) လုပ်ပေးပါ။\n\n"
                    "<i>(Slip Channel ထဲ စုသိမ်းပေးပြီး Duplicate Lock နှင့် ဝင်ငွေစာရင်းထဲပါ တစ်ခါတည်း ပေါင်းပေးပါမည်)</i>",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            if data == "adm:menu_video":
                b.answer_callback_query(call.id)
                return render_video_menu(call)

            if data == "adm:upload_video":
                admin_states[(bot_key, uid)] = {"action": "wait_tutorial_video"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "🎥 <b>အသုံးပြုနည်း Video တင်ရန်</b>\n\n"
                    "Customer များကို ပြသမည့် အသုံးပြုနည်း Video အတိုလေးကို ဤနေရာသို့ ပေးပို့ပေးပါ။\n\n"
                    "💡 <i>(Bot ၃ ကောင်လုံး အလိုအလျောက် Sync ဖြစ်ရန် Video ဖိုင်ဆိုဒ်ကို <b>15 MB အောက်</b> ထားပေးပါ)</i>",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            if data == "adm:preview_video":
                b.answer_callback_query(call.id, "▶️ Video စမ်းပြပေးနေပါသည်...")
                ok = send_tutorial_video(bot_key, b, call.message.chat.id, build_guide_message(bot_key, compact=True))
                if not ok:
                    b.send_message(call.message.chat.id, "⚠️ Video ဖိုင် ဆွဲယူမရပါ။ ကျေးဇူးပြု၍ Video အသစ် ပြန်တင်ပေးပါ။")
                return

            if data == "adm:del_video":
                db_data["tutorial_video"] = {"file_ids": {}, "updated_at": ""}
                if LOCAL_VIDEO_FILE.exists():
                    try:
                        LOCAL_VIDEO_FILE.unlink()
                    except Exception:
                        pass
                save_db()
                b.answer_callback_query(call.id, "🗑️ Video ဖျက်ပြီးပါပြီ!", show_alert=True)
                return render_video_menu(call)

            if data == "adm:report":
                b.answer_callback_query(call.id)
                kb = InlineKeyboardMarkup(row_width=1)
                kb.add(
                    StyledButton("📥 ယခုလစာ Excel/CSV ဖိုင်ထုတ်မည်", callback_data="adm:export_month", style="success"),
                    StyledButton("📥 စုစုပေါင်း (All Time) CSV ဖိုင်ထုတ်မည်", callback_data="adm:export_all", style="primary"),
                    StyledButton("🔄 Refresh", callback_data="adm:report", style="primary"),
                    StyledButton("🔙 Admin Menu", callback_data="adm:main", style="danger"),
                )
                try:
                    b.edit_message_text(build_revenue_report_text(), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                except Exception:
                    pass
                return

            if data in ("adm:export_month", "adm:export_all"):
                b.answer_callback_query(call.id, "📥 CSV ဖိုင် ထုတ်ပေးနေပါသည်...")
                period = "all" if data == "adm:export_all" else ""
                csv_bytes, filename, count, total_amt = build_csv_export(period)
                bio = io.BytesIO(csv_bytes)
                bio.name = filename
                label = "All Time" if period == "all" else month_mm_str()
                b.send_document(
                    call.message.chat.id,
                    bio,
                    caption=f"📥 <b>VIP ဝင်ငွေစာရင်း Excel/CSV ({html.escape(label)})</b>\n🧾 Orders: <b>{count}</b> | 💰 စုစုပေါင်း: <b>{fmt_ks(total_amt)}</b>",
                    parse_mode="HTML",
                )
                return

            if data == "adm:toggle_bot":
                db_data["bot_open"] = not db_data.get("bot_open", True)
                save_db()
                b.answer_callback_query(call.id, "🟢 Bot အားလုံး ဖွင့်လိုက်ပါပြီ" if db_data["bot_open"] else "🔴 Bot အားလုံး ယာယီပိတ်လိုက်ပါပြီ")
                b.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=build_admin_main_kb())
                return

            if data == "adm:menu_bot_toggles":
                b.answer_callback_query(call.id)
                return render_bot_toggles(call)

            if data.startswith("adm:toggle_single_bot:"):
                target_bk = data.split(":", 2)[2]
                if target_bk in bots:
                    cur = bool(db_data.setdefault("bot_states", {}).get(target_bk, True))
                    db_data["bot_states"][target_bk] = not cur
                    save_db()
                    b.answer_callback_query(call.id, f"@{bot_usernames.get(target_bk, target_bk)}: {'🟢 ဖွင့်လိုက်ပါပြီ' if not cur else '🔴 ယာယီပိတ်လိုက်ပါပြီ'}")
                    render_bot_toggles(call)
                return

            if data == "adm:menu_pkg_toggles":
                b.answer_callback_query(call.id)
                return render_pkg_toggles(call)

            if data.startswith("adm:toggle_pkg:"):
                k = data.split(":", 2)[2]
                if k in db_data["packages"]:
                    db_data["packages"][k]["open"] = not db_data["packages"][k].get("open", True)
                    save_db()
                    b.answer_callback_query(call.id, "✅ ပြောင်းလဲပြီးပါပြီ")
                    render_pkg_toggles(call)
                return

            if data == "adm:menu_prices":
                b.answer_callback_query(call.id)
                return render_prices_menu(call)

            if data.startswith("adm:edit_price:"):
                k = data.split(":", 2)[2]
                admin_states[(bot_key, uid)] = {"action": "edit_price", "key": k}
                b.answer_callback_query(call.id)
                b.edit_message_text(f"✏️ <b>{html.escape(db_data['packages'][k]['label'])}</b> ဈေးနှုန်းအသစ် ရိုက်ထည့်ပါ (ဥပမာ – <code>5,000 Ks</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:edit_special":
                admin_states[(bot_key, uid)] = {"action": "edit_special"}
                b.answer_callback_query(call.id)
                b.edit_message_text("⭐ <b>အထူးကားဈေးနှုန်း</b> အသစ် ရိုက်ထည့်ပါ (ဥပမာ – <code>2,000 Ks</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:add_pkg":
                admin_states[(bot_key, uid)] = {"action": "add_pkg"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "➕ <b>ပုံမှန် Package အသစ်ထည့်ရန်</b>\n\n"
                    "ကားအရေအတွက်နှင့် ဈေးနှုန်းကို <code>|</code> ခံပြီး ပို့ပါ-\n"
                    "ဥပမာ – <code>40 | 10,000 Ks</code> (သို့) <code>50 | 12,000 Ks</code>",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            if data == "adm:add_upgrade":
                admin_states[(bot_key, uid)] = {"action": "add_upgrade"}
                b.answer_callback_query(call.id)
                b.edit_message_text(
                    "⬆️ <b>Upgrade အသစ်ထည့်ရန် (Emoji ရိုက်စရာမလို)</b>\n\n"
                    "ဂဏန်း ၃ ခုပဲ <code>|</code> ခံပြီး ပို့ပေးပါ-\n"
                    "<code>မူလကားအရေအတွက် | တိုးမည့်ကားအရေအတွက် | ဈေးနှုန်း</code>\n\n"
                    "ဥပမာ – <code>50 | 60 | 2,000 Ks</code>\n"
                    "<i>(Bot က ⬆️ Upgrade (50 → 60) အဖြစ် အလိုအလျောက် တပ်ပေးပါမည်)</i>",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id,
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            if data == "adm:del_pkg_list":
                b.answer_callback_query(call.id)
                kb = InlineKeyboardMarkup(row_width=1)
                for k in get_sorted_pkg_keys():
                    pkg = db_data["packages"][k]
                    kb.add(StyledButton(f"🗑️ {pkg['label']} ({pkg['price']})", callback_data=f"adm:del_pkg:{k}", style="danger"))
                kb.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_prices", style="primary"))
                b.edit_message_text("🗑️ <b>ဖျက်လိုသော Package / Upgrade ကို နှိပ်ပါ</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                return

            if data.startswith("adm:del_pkg:"):
                k = data.split(":", 2)[2]
                if k in db_data["packages"]:
                    del db_data["packages"][k]
                    save_db()
                    b.answer_callback_query(call.id, "✅ ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_prices_menu(call)

            if data == "adm:menu_links":
                b.answer_callback_query(call.id)
                return render_links_menu(call)

            if data.startswith("adm:link_pkg:"):
                b.answer_callback_query(call.id)
                return render_pkg_links_detail(call, data.split(":", 2)[2])

            if data.startswith("adm:add_link:"):
                k = data.split(":", 2)[2]
                admin_states[(bot_key, uid)] = {"action": "add_link", "key": k}
                b.answer_callback_query(call.id)
                b.edit_message_text(f"➕ <b>{html.escape(db_data['packages'][k]['label'])}</b> ထဲ Link ပို့ပါ (<code>https://t.me/+xxx</code> သို့ <code>Channel 1 | https://t.me/+xxx</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data.startswith("adm:del_link:"):
                _, _, k, idx_s = data.split(":")
                links = db_data["packages"].get(k, {}).get("links", [])
                if 0 <= int(idx_s) < len(links):
                    links.pop(int(idx_s))
                    save_db()
                    b.answer_callback_query(call.id, "✅ Link ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_pkg_links_detail(call, k)

            if data == "adm:edit_poster_link":
                admin_states[(bot_key, uid)] = {"action": "edit_poster_link"}
                b.answer_callback_query(call.id)
                b.edit_message_text("🎬 Poster Channel Link အသစ် ပို့ပေးပါ (<code>https://t.me/+xxx</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:edit_contacts":
                admin_states[(bot_key, uid)] = {"action": "edit_contacts"}
                b.answer_callback_query(call.id)
                b.edit_message_text("📩 Contact များကို ကော်မာခံပြီး ပို့ပါ (<code>@moon_translate25, @beststoryken</code>)", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:menu_pays":
                b.answer_callback_query(call.id)
                return render_pays_menu(call)

            if data == "adm:add_pay":
                admin_states[(bot_key, uid)] = {"action": "add_pay"}
                b.answer_callback_query(call.id)
                b.edit_message_text("➕ <code>Wave | 09123456789 | Min Zayar Oo</code> ပုံစံပို့ပါ", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=build_cancel_kb())
                return

            if data == "adm:del_pay_list":
                b.answer_callback_query(call.id)
                kb = InlineKeyboardMarkup(row_width=1)
                for i, p in enumerate(db_data.get("payments", [])):
                    kb.add(StyledButton(f"🗑️ {p['type']} – {p['number']}", callback_data=f"adm:del_pay:{i}", style="danger"))
                kb.add(StyledButton("🔙 နောက်ပြန်သွားမည်", callback_data="adm:menu_pays", style="primary"))
                b.edit_message_text("🗑️ <b>ဖျက်လိုသော ငွေလွှဲအကောင့် နှိပ်ပါ</b>", chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb)
                return

            if data.startswith("adm:del_pay:"):
                idx = int(data.split(":", 2)[2])
                if 0 <= idx < len(db_data.get("payments", [])):
                    db_data["payments"].pop(idx)
                    save_db()
                    b.answer_callback_query(call.id, "✅ ဖျက်ပြီးပါပြီ", show_alert=True)
                return render_pays_menu(call)

            if data == "adm:status":
                b.answer_callback_query(call.id)
                kb = InlineKeyboardMarkup(row_width=1)
                kb.add(StyledButton("🔙 Admin Menu", callback_data="adm:main", style="primary"))
                b.edit_message_text(build_settings_summary_text(bot_key), chat_id=call.message.chat.id, message_id=call.message.message_id, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
                return

    @b.message_handler(content_types=["photo", "document", "video"])
    def handle_media(message):
        user = message.from_user
        uid = message.chat.id
        full_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Customer"

        if is_admin(uid):
            state = admin_states.get((bot_key, uid))

            # Forwarded photo/video/doc from VIP Tier Channel
            if state and state.get("action") == "set_tier_group":
                process_set_tier_group_msg(message, state)
                return

            # --- Tutorial Video Upload ---
            if state and state.get("action") == "wait_tutorial_video":
                vid_obj = None
                if message.video:
                    vid_obj = message.video
                elif message.document and (message.document.mime_type or "").startswith("video/"):
                    vid_obj = message.document

                if not vid_obj:
                    b.reply_to(message, "⚠️ ကျေးဇူးပြု၍ Video ဖိုင်ကိုသာ ပေးပို့ပေးပါ။", reply_markup=build_cancel_kb())
                    return

                if (vid_obj.file_size or 0) > 19 * 1024 * 1024:
                    b.reply_to(
                        message,
                        "⚠️ <b>Video ဖိုင်ဆိုဒ် ကြီးလွန်းနေပါသည်!</b>\n"
                        "Bot ၃ ကောင်လုံး Sync လုပ်နိုင်ရန် <b>15 MB အောက်</b> Video အတိုလေးသာ ပေးပို့ပေးပါ။",
                        parse_mode="HTML",
                        reply_markup=build_cancel_kb(),
                    )
                    return

                try:
                    finfo = b.get_file(vid_obj.file_id)
                    v_bytes = b.download_file(finfo.file_path)
                    LOCAL_VIDEO_FILE.write_bytes(v_bytes)
                except Exception as e:
                    b.reply_to(message, f"❌ Video ဖတ်မရပါ (15 MB အောက် ဖြစ်မဖြစ် စစ်ပါ): {e}", reply_markup=build_cancel_kb())
                    return

                new_file_ids = {bot_key: vid_obj.file_id}

                if DB_CHANNEL_ID:
                    try:
                        bio = io.BytesIO(v_bytes)
                        bio.name = "vip_guide.mp4"
                        sent_v = primary_bot.send_video(
                            DB_CHANNEL_ID,
                            bio,
                            caption=f"🎥 <b>VIP Tutorial Video Backup</b> ({now_mm_str()})",
                            parse_mode="HTML",
                            disable_notification=True,
                        )
                        if sent_v and sent_v.video:
                            new_file_ids[PRIMARY_BOT_KEY] = sent_v.video.file_id
                    except Exception as e:
                        print(f"Backup tutorial video to DB channel failed: {e}", flush=True)

                db_data["tutorial_video"] = {
                    "file_ids": new_file_ids,
                    "updated_at": now_mm_str(),
                }
                save_db()
                admin_states.pop((bot_key, uid), None)

                b.reply_to(
                    message,
                    f"✅ <b>အသုံးပြုနည်း Video သိမ်းဆည်းပြီးပါပြီ!</b>\n\n"
                    f"🤖 Bot {len(bots)} ကောင်လုံး၏ <b>/start</b> နှင့် <b>/guide</b> တွင် Customer များ ချက်ချင်းကြည့်ရှုနိုင်ပါပြီ။",
                    parse_mode="HTML",
                    reply_markup=build_admin_main_kb(),
                )
                return

            # --- External Slip Upload ---
            if state and state.get("action") == "ext_slip_wait_photo":
                fid = None
                if message.photo:
                    fid = message.photo[-1].file_id
                elif message.document and (message.document.mime_type or "").startswith("image/"):
                    fid = message.document.file_id

                if not fid:
                    b.reply_to(message, "⚠️ ကျေးဇူးပြု၍ ပုံဖိုင် (Image) ကိုသာ ပေးပို့ပေးပါ။", reply_markup=build_cancel_kb())
                    return

                try:
                    file_info = b.get_file(fid)
                    img_bytes = b.download_file(file_info.file_path)
                except Exception as e:
                    b.reply_to(message, f"❌ ပုံဖတ်မရပါ: {e}", reply_markup=build_cancel_kb())
                    return

                slip_hash = hashlib.sha256(img_bytes).hexdigest()
                prev = db_data.get("used_slips", {}).get(slip_hash)
                if prev:
                    b.reply_to(
                        message,
                        f"🚨 <b>ဤပြေစာပုံသည် ယခင်က အသုံးပြုပြီးသား ဖြစ်နေပါသည်!</b>\n\n"
                        f"🧾 Order: <code>{html.escape(str(prev.get('order_id', '-')))}</code>\n"
                        f"👤 Customer: {html.escape(str(prev.get('user', '-')))}\n"
                        f"🕒 အချိန်: {html.escape(str(prev.get('time', '-')))}\n\n"
                        f"တခြားပြေစာပုံအသစ် ပေးပို့ပါ (သို့) ပယ်ဖျက်မည် နှိပ်ပါ။",
                        parse_mode="HTML",
                        reply_markup=build_cancel_kb(),
                    )
                    return

                admin_states[(bot_key, uid)] = {
                    "action": "ext_slip_wait_info",
                    "image_bytes": img_bytes,
                    "slip_hash": slip_hash,
                }
                b.reply_to(
                    message,
                    "✅ <b>ပြေစာပုံ စစ်ဆေးပြီးပါပြီ (ပုံအသစ် မှန်ကန်သည်)</b>\n\n"
                    "📝 <b>အဆင့် ၂/၂:</b> ငွေပမာဏ၊ Package နှင့် Customer နာမည်ကို <code>|</code> ခံပြီး ၁ ကြောင်းတည်း ပို့ပေးပါ-\n\n"
                    "<code>ငွေပမာဏ | Package | Customerနာမည်</code>\n"
                    "ဥပမာ – <code>3000 | 1 Movie x3 | Mg Mg</code>",
                    parse_mode="HTML",
                    reply_markup=build_cancel_kb(),
                )
                return

            # --- Admin Reply Media to Customer ---
            if message.reply_to_message:
                target_id = extract_target_user_id(message.reply_to_message)
                if target_id:
                    cap = html.escape(message.caption or "")
                    cap_text = f"📩 <b>Admin မှ အကြောင်းကြားစာ</b>\n\n{cap}" if cap else "📩 <b>Admin မှ အကြောင်းကြားစာ</b>"
                    try:
                        if message.photo:
                            b.send_photo(target_id, message.photo[-1].file_id, caption=cap_text, parse_mode="HTML")
                        elif message.video:
                            b.send_video(target_id, message.video.file_id, caption=cap_text, parse_mode="HTML")
                        else:
                            b.send_document(target_id, message.document.file_id, caption=cap_text, parse_mode="HTML")
                        b.reply_to(message, f"✅ Customer (<code>{target_id}</code>) ဆီ ပို့ပြီးပါပြီ။", parse_mode="HTML")
                    except Exception as e:
                        b.reply_to(message, f"❌ Customer ဆီ ပို့မရပါ (Bot ကို Block ထားခြင်း ဖြစ်နိုင်သည်): {e}")
                else:
                    b.reply_to(message, "⚠️ Reply ထောက်ထားသောစာထဲတွင် Customer User ID မတွေ့ပါ။")
            return

        if not is_bot_open(bot_key):
            b.reply_to(message, build_closed_message(bot_key), parse_mode="HTML", reply_markup=get_closed_buttons())
            return

        upload_btn = make_upload_button(bot_key, uid, full_name)
        kb = InlineKeyboardMarkup(row_width=1)
        if upload_btn:
            kb.add(upload_btn)
        b.reply_to(
            message,
            "⚠️ <b>ပြေစာတင်ရန် သတိပေးချက်</b>\n\n"
            "<blockquote>မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ <b>သက်တမ်းတိုး / Upgrade</b> လုပ်သူဖြစ်စေ ငွေလွှဲပြေစာပုံကို Chat ထဲ တိုက်ရိုက်မပို့ဘဲ "
            "အောက်ပါ <b>«🧾 ငွေလွှဲပြေစာ ပို့ရန်»</b> ခလုတ်ထဲတွင်သာ ရွေးချယ်ထည့်သွင်းပေးပါရန် မေတ္တာရပ်ခံအပ်ပါသည် 🙏</blockquote>",
            parse_mode="HTML",
            reply_markup=kb if kb.keyboard else None,
        )

    @b.message_handler(func=lambda message: True)
    def handle_text(message):
        user = message.from_user
        uid = message.chat.id
        text = (message.text or "").strip()

        if is_admin(uid):
            state = admin_states.get((bot_key, uid))
            if state:
                action = state["action"]
                if action == "set_tier_group":
                    process_set_tier_group_msg(message, state)
                    return
                if action == "wait_tutorial_video":
                    b.reply_to(message, "🎥 ကျေးဇူးပြု၍ <b>Video ဖိုင်</b> ကို ပေးပို့ပေးပါ (သို့) ပယ်ဖျက်မည် နှိပ်ပါ။", parse_mode="HTML", reply_markup=build_cancel_kb())
                    return
                if action == "ext_slip_wait_photo":
                    b.reply_to(message, "📸 ကျေးဇူးပြု၍ ငွေလွှဲပြေစာ <b>ပုံ</b> ကို အရင်ပေးပို့ပေးပါ။", parse_mode="HTML", reply_markup=build_cancel_kb())
                    return
                if action == "ext_slip_wait_info":
                    parts = [x.strip() for x in text.split("|")]
                    amt = parse_ks(parts[0]) if parts else 0
                    if amt <= 0 or len(parts) < 2 or not parts[1]:
                        b.reply_to(message, "⚠️ ပုံစံမှားနေပါသည်။\nဥပမာ – <code>3000 | 1 Movie x3 | Mg Mg</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return

                    pkg_label = parts[1]
                    cust_name = parts[2] if len(parts) >= 3 and parts[2] else "Direct Customer"
                    img_bytes = state["image_bytes"]
                    slip_hash = state["slip_hash"]
                    now_str = now_mm_str()
                    today_s = today_mm_str()
                    admin_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or "Admin"

                    with order_lock:
                        if slip_hash in db_data.get("used_slips", {}):
                            admin_states.pop((bot_key, uid), None)
                            b.reply_to(message, "🚨 ဤပြေစာပုံကို ယခင်က သိမ်းပြီးသား ဖြစ်နေပါသည်။", reply_markup=build_admin_main_kb())
                            return

                        order_id = f"EXT-{now_mm().strftime('%m%d')}-{secrets.token_hex(2).upper()}"
                        base_caption = (
                            f"🧾 <b>External Slip – #{order_id}</b>\n"
                            f"🤖 <b>Source:</b> External/Direct\n\n"
                            f"<blockquote>"
                            f"👤 <b>Customer:</b> {html.escape(cust_name)}\n"
                            f"🎬 <b>Package:</b> {html.escape(pkg_label)}\n"
                            f"💰 <b>ငွေပမာဏ:</b> <b>{fmt_ks(amt)}</b>\n"
                            f"🕒 <b>အချိန်:</b> {now_str}"
                            f"</blockquote>"
                        )
                        final_caption = f"{base_caption}\n\n✅ <b>APPROVED (External/Direct)</b> by {html.escape(admin_name)} <i>[Slip Locked]</i>"

                        tracked_msgs = []
                        if SLIP_ARCHIVE_CHANNEL_ID:
                            try:
                                bio = io.BytesIO(img_bytes)
                                bio.name = f"{order_id}.jpg"
                                sent_ch = primary_bot.send_photo(SLIP_ARCHIVE_CHANNEL_ID, bio, caption=final_caption, parse_mode="HTML")
                                tracked_msgs.append({
                                    "bot_key": PRIMARY_BOT_KEY,
                                    "chat_id": SLIP_ARCHIVE_CHANNEL_ID,
                                    "message_id": sent_ch.message_id,
                                })
                            except Exception as e:
                                print(f"External slip channel send error: {e}", flush=True)

                        db_data.setdefault("used_slips", {})[slip_hash] = {
                            "order_id": order_id,
                            "bot_key": "external",
                            "user": cust_name,
                            "user_id": 0,
                            "package": pkg_label,
                            "time": now_str,
                        }
                        db_data.setdefault("orders", []).append({
                            "order_id": order_id,
                            "bot_key": "external",
                            "bot_username": "External/Direct",
                            "user_id": 0,
                            "user_name": cust_name,
                            "username": "",
                            "package_key": "external",
                            "package_label": pkg_label,
                            "amount": amt,
                            "note": "Admin External Slip",
                            "slip_hash": slip_hash,
                            "status": "approved",
                            "date": today_s,
                            "approved_date": today_s,
                            "created_at_str": now_str,
                            "handled_by": uid,
                            "handled_at": now_str,
                            "base_caption": base_caption,
                            "tracked_msgs": tracked_msgs,
                        })
                        if len(db_data["orders"]) > 3000:
                            db_data["orders"] = db_data["orders"][-3000:]
                    save_db()
                    admin_states.pop((bot_key, uid), None)

                    b.reply_to(
                        message,
                        f"✅ <b>အပြင်ပြေစာ သိမ်းဆည်းပြီးပါပြီ!</b>\n\n"
                        f"🧾 Order ID: <code>{order_id}</code>\n"
                        f"👤 Customer: {html.escape(cust_name)}\n"
                        f"🎬 Package: {html.escape(pkg_label)}\n"
                        f"💰 ငွေပမာဏ: <b>{fmt_ks(amt)}</b>\n\n"
                        f"📸 Slip Channel ထဲ ပို့ပြီး | 🔒 Duplicate Lock ချပြီး | 📊 ဝင်ငွေစာရင်း ပေါင်းပြီး",
                        parse_mode="HTML",
                        reply_markup=build_admin_main_kb(),
                    )
                    return
                if action == "approve_custom_amt":
                    amt = parse_ks(text)
                    if amt <= 0:
                        b.reply_to(message, "⚠️ ဂဏန်းသီးသန့် ရိုက်ထည့်ပါ (ဥပမာ – <code>3000</code>)", parse_mode="HTML")
                        return
                    order = find_order(state["order_id"])
                    admin_states.pop((bot_key, uid), None)
                    if order and finalize_order_approve(order, amt, user):
                        b.reply_to(message, f"✅ Order <code>{order['order_id']}</code> ကို <b>{fmt_ks(amt)}</b> ဖြင့် Approve ပြီးပါပြီ!", parse_mode="HTML")
                    else:
                        b.reply_to(message, "⚠️ Order မတွေ့ပါ သို့မဟုတ် လုပ်ဆောင်ပြီးသားဖြစ်နေပါသည်။")
                    return
                if action == "edit_price":
                    k = state["key"]
                    db_data["packages"][k]["price"] = text
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ ဈေးနှုန်းပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "edit_special":
                    db_data["special_price"] = text
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ အထူးကားဈေး ပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "add_pkg":
                    parts = [x.strip() for x in text.split("|")]
                    if len(parts) == 2 and parts[0].isdigit() and parts[1]:
                        k, price = parts[0], parts[1]
                        db_data["packages"][k] = {"label": "1 Movie" if k == "1" else f"{k} Movies", "price": price, "links": [], "open": True, "is_upgrade": False}
                    else:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>40 | 10,000 Ks</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ Package အသစ်ထည့်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "add_upgrade":
                    parts = [x.strip() for x in text.split("|")]
                    if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit() or not parts[2]:
                        b.reply_to(message, "⚠️ ဂဏန်း ၃ ခု <code>|</code> ခံပြီး ပို့ပေးပါ\nဥပမာ – <code>50 | 60 | 2,000 Ks</code>", parse_mode="HTML", reply_markup=build_cancel_kb())
                        return
                    from_n, to_n, price_s = parts[0], parts[1], parts[2]
                    if price_s.isdigit():
                        price_s = fmt_ks(int(price_s))
                    ukey = f"up_{from_n}_{to_n}"
                    ulabel = f"⬆️ Upgrade ({from_n} → {to_n})"
                    db_data["packages"][ukey] = {
                        "label": ulabel,
                        "price": price_s,
                        "links": db_data["packages"].get(ukey, {}).get("links", []),
                        "open": True,
                        "is_upgrade": True,
                    }
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(
                        message,
                        f"✅ <b>{html.escape(ulabel)} – {html.escape(price_s)}</b> ကို Emoji အပြည့်အစုံဖြင့် ထည့်သွင်းပြီးပါပြီ!",
                        parse_mode="HTML",
                        reply_markup=build_admin_main_kb(),
                    )
                    return
                if action == "add_link":
                    k = state["key"]
                    name_p, url_p = ([x.strip() for x in text.split("|", 1)] if "|" in text else ("", text))
                    db_data["packages"][k]["links"].append({"name": name_p, "url": url_p})
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ Link အသစ်ထည့်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "edit_poster_link":
                    if not text.startswith("http"):
                        b.reply_to(message, "⚠️ https://t.me/... Link အမှန်ပို့ပါ။")
                        return
                    db_data["poster_link"] = text
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ Poster Link ပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "edit_contacts":
                    db_data["contacts"] = [x.strip() for x in text.split(",") if x.strip()]
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ Contact ပြောင်းလဲပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return
                if action == "add_pay":
                    parts = [x.strip() for x in text.split("|")]
                    if len(parts) < 3:
                        b.reply_to(message, "⚠️ ဥပမာ – <code>Wave | 09123456789 | Min Zayar Oo</code>", parse_mode="HTML")
                        return
                    db_data.setdefault("payments", []).append({"type": parts[0], "number": parts[1], "name": parts[2]})
                    admin_states.pop((bot_key, uid), None)
                    save_db()
                    b.reply_to(message, "✅ ငွေလွှဲအကောင့် အသစ်ထည့်ပြီးပါပြီ။", reply_markup=build_admin_main_kb())
                    return

            # --- Admin Reply Text to Customer ---
            if message.reply_to_message:
                target_id = extract_target_user_id(message.reply_to_message)
                if target_id:
                    try:
                        b.send_message(target_id, f"📩 <b>Admin မှ အကြောင်းကြားစာ</b>\n\n<blockquote>{html.escape(text)}</blockquote>", parse_mode="HTML")
                        b.reply_to(message, f"✅ Customer (<code>{target_id}</code>) ဆီ စာပို့ပြီးပါပြီ။", parse_mode="HTML")
                    except Exception as e:
                        b.reply_to(message, f"❌ Customer ဆီ ပို့မရပါ (Bot ကို Block ထားခြင်း ဖြစ်နိုင်သည်): {e}")
                else:
                    b.reply_to(message, "⚠️ Reply ထောက်ထားသောစာထဲတွင် Customer User ID မတွေ့ပါ။")
                return

            send_customer_menu(uid, user, with_reply_kb=False)
            return

        # --- Customer Bottom Keyboard Buttons ---
        if text == BTN_POSTER:
            send_poster_screen(uid)
            return

        if text == BTN_GUIDE:
            send_guide_screen(uid, user)
            return

        if not is_bot_open(bot_key):
            b.reply_to(message, build_closed_message(bot_key), parse_mode="HTML", reply_markup=get_closed_buttons())
            return

        if text == BTN_PRICES:
            send_customer_menu(uid, user, with_reply_kb=False)
            return

        if text == BTN_UPLOAD:
            send_pay_screen(uid, user)
            return

        notify_admins(
            b,
            f"💬 <b>Customer စာအသစ်</b> (@{html.escape(bot_usernames.get(bot_key, bot_key))})\n"
            f"👤 Customer: {get_user_display(user)}\n"
            f"🆔 User ID: <code>{user.id}</code>\n"
            f"✉️ စာသား: {html.escape(text)}\n\n"
            f"💡 <i>(ဤစာကို Reply ထောက်ပြီး စာ/ပုံ ပြန်ပို့နိုင်သည်)</i>",
        )
        send_customer_menu(uid, user, with_reply_kb=False)


# ====================================================
# 13. POLLING LOOP PER BOT
# ====================================================
def poll_single_bot(bot_key: str, b: telebot.TeleBot):
    try:
        bot_usernames[bot_key] = b.get_me().username or bot_key
    except Exception:
        bot_usernames[bot_key] = bot_key

    try:
        b.set_my_commands(CUSTOMER_COMMANDS, scope=BotCommandScopeDefault())
    except Exception as e:
        print(f"[{bot_key}] Set customer commands error: {e}", flush=True)

    for aid in ADMIN_IDS:
        ensure_admin_menu(bot_key, b, aid)

    while True:
        try:
            b.remove_webhook()
            time.sleep(2)
            print(f"✅ @{bot_usernames[bot_key]} ({bot_key}) စတင်အလုပ်လုပ်နေပါပြီ...", flush=True)
            b.polling(
                non_stop=True,
                interval=1,
                timeout=20,
                allowed_updates=["message", "callback_query", "chat_join_request"],
            )
        except Exception as e:
            print(f"[{bot_key}] Polling error (restarting in 5s): {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    load_db()
    for bk, bot_instance in bots.items():
        register_handlers(bk, bot_instance)

    threading.Thread(target=run_web, daemon=True).start()
    threading.Thread(target=keep_awake_loop, daemon=True).start()

    for bk, bot_instance in bots.items():
        threading.Thread(target=poll_single_bot, args=(bk, bot_instance), daemon=True).start()

    while True:
        time.sleep(60)
