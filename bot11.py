import asyncio
import hashlib
import html
import io
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Dict, List, Optional, Tuple

import httpx
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==========================================
# 1. CONFIGURATION & LOGGING
# ==========================================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("VIPBot")

MMT = timezone(timedelta(hours=6, minutes=30))

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Optional: comma-separated tokens of your other bots for live cross-bot sync
SYNC_BOT_TOKENS = [
    t.strip() for t in os.getenv("SYNC_BOT_TOKENS", "").split(",") if t.strip()
]
ADMIN_IDS = [
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().lstrip("-").isdigit()
]
DB_CHANNEL_ID = int(os.getenv("DB_CHANNEL_ID", "0") or "0")
SLIP_ARCHIVE_CHANNEL_ID = int(os.getenv("SLIP_ARCHIVE_CHANNEL_ID", "0") or "0")
PORT = int(os.getenv("PORT", "10000"))

LOCAL_DB_FILE = "kenbs_multi_db.json"
LEGACY_VALUES = {
    "p1": ("P.1", "10 Movies", 5000),
    "p2": ("P.2", "20 Movies", 6000),
    "p3": ("P.3", "30 Movies", 8000),
}


def now_mmt_str() -> str:
    return datetime.now(MMT).strftime("%Y-%m-%d %H:%M")


def today_mmt_str() -> str:
    return datetime.now(MMT).strftime("%Y-%m-%d")


def month_mmt_str() -> str:
    return datetime.now(MMT).strftime("%Y-%m")


def fmt_ks(amount: int) -> str:
    return f"{int(amount):,} Ks"


def esc(text: Any) -> str:
    return html.escape(str(text or ""))


# ==========================================
# 2. COLORED BUTTON HELPER (Telegram Bot API style)
# ==========================================
def styled_button(
    text: str,
    callback_data: Optional[str] = None,
    url: Optional[str] = None,
    style: Optional[str] = None,  # "success" (green), "danger" (red), "primary" (blue)
) -> InlineKeyboardButton:
    kwargs: Dict[str, Any] = {}
    if callback_data is not None:
        kwargs["callback_data"] = callback_data
    if url is not None:
        kwargs["url"] = url
    if style:
        kwargs["api_kwargs"] = {"style": style}
    return InlineKeyboardButton(text, **kwargs)


def strip_keyboard_styles(markup: Optional[InlineKeyboardMarkup]) -> Optional[InlineKeyboardMarkup]:
    if not markup:
        return None
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for btn in row:
            kwargs: Dict[str, Any] = {}
            if btn.callback_data is not None:
                kwargs["callback_data"] = btn.callback_data
            if btn.url is not None:
                kwargs["url"] = btn.url
            new_row.append(InlineKeyboardButton(btn.text, **kwargs))
        rows.append(new_row)
    return InlineKeyboardMarkup(rows)


def markup_to_raw_dict(markup: Optional[InlineKeyboardMarkup]) -> Optional[Dict[str, Any]]:
    if not markup:
        return None
    rows = []
    for row in markup.inline_keyboard:
        r = []
        for btn in row:
            item = btn.to_dict()
            rows_btn = dict(item)
            r.append(rows_btn)
        rows.append(r)
    return {"inline_keyboard": rows}


async def safe_send_message(
    bot,
    chat_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: str = ParseMode.HTML,
    disable_web_page_preview: bool = True,
):
    try:
        return await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
        )
    except BadRequest as e:
        if "style" in str(e).lower() and reply_markup:
            return await bot.send_message(
                chat_id=chat_id,
                text=text,
                reply_markup=strip_keyboard_styles(reply_markup),
                parse_mode=parse_mode,
                disable_web_page_preview=disable_web_page_preview,
            )
        raise


async def safe_edit_message_text(
    bot,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: str = ParseMode.HTML,
    disable_web_page_preview: bool = True,
):
    try:
        return await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
        )
    except BadRequest as e:
        msg = str(e).lower()
        if "message is not modified" in msg:
            return None
        if "style" in msg and reply_markup:
            return await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=strip_keyboard_styles(reply_markup),
                parse_mode=parse_mode,
                disable_web_page_preview=disable_web_page_preview,
            )
        raise


# ==========================================
# 3. CENTRALIZED CHANNEL JSON DATABASE
# ==========================================
def default_db() -> Dict[str, Any]:
    return {
        "settings": {
            "payment_info": (
                "💳 <b>ငွေလွှဲရန် အကောင့်များ</b>\n\n"
                "• <b>KBZPay / WavePay</b>\n"
                "• Account Name: <code>Min Zayar Oo</code>\n"
                "• Phone: <code>09xxxxxxxxx</code>\n\n"
                "📌 ငွေလွှဲပြီးပါက ပြေစာ (Screenshot) ပုံကို ဤနေရာတွင် တိုက်ရိုက်ပေးပို့ပါ။"
            ),
            "poster_channel_url": "",
            "welcome_text": (
                "🎬 <b>VIP Member ဝန်ဆောင်မှုမှ ကြိုဆိုပါတယ်</b>\n\n"
                "မိမိဝယ်ယူလိုသော Package ကို အောက်တွင် ရွေးချယ်ပေးပါ။"
            ),
        },
        "vip_groups": {
            "p1": {"id": 0, "title": ""},
            "p2": {"id": 0, "title": ""},
            "p3": {"id": 0, "title": ""},
        },
        "packages": [
            {
                "id": "pkg_1m_1000",
                "name": "🎬 1 Movie (1,000 Ks)",
                "price": 1000,
                "category": "1movie",
                "links": [],
            },
            {
                "id": "pkg_1m_2000",
                "name": "🎬 1 Movie Special (2,000 Ks)",
                "price": 2000,
                "category": "1movie",
                "links": [],
            },
            {
                "id": "pkg_10m",
                "name": "🍿 10 Movies VIP (5,000 Ks)",
                "price": 5000,
                "category": "vip_package",
                "links": [],
            },
            {
                "id": "pkg_20m",
                "name": "🍿 20 Movies VIP (6,000 Ks)",
                "price": 6000,
                "category": "vip_package",
                "links": [],
            },
            {
                "id": "pkg_30m",
                "name": "🍿 30 Movies VIP (8,000 Ks)",
                "price": 8000,
                "category": "vip_package",
                "links": [],
            },
            {
                "id": "pkg_up_10_20",
                "name": "⬆️ Upgrade 10 → 20 (2,000 Ks)",
                "price": 2000,
                "category": "upgrade",
                "links": [],
            },
            {
                "id": "pkg_up_20_30",
                "name": "⬆️ Upgrade 20 → 30 (2,000 Ks)",
                "price": 2000,
                "category": "upgrade",
                "links": [],
            },
            {
                "id": "pkg_up_10_30",
                "name": "⬆️ Upgrade 10 → 30 (3,000 Ks)",
                "price": 3000,
                "category": "upgrade",
                "links": [],
            },
        ],
        "payments": {},       # pay_id -> payment dict
        "slip_hashes": {},    # sha256 -> pay_id
        "join_requests": {},  # "{chat_id}_{user_id}" -> join request dict
        "users": {},          # str(user_id) -> basic user info
        "meta": {"last_db_msg_id": 0},
    }


def merge_defaults(loaded: Dict[str, Any]) -> Dict[str, Any]:
    base = default_db()
    if not isinstance(loaded, dict):
        return base
    for k, v in base.items():
        if k not in loaded:
            loaded[k] = v
        elif isinstance(v, dict) and isinstance(loaded[k], dict):
            for sk, sv in v.items():
                if sk not in loaded[k]:
                    loaded[k][sk] = sv
    return loaded


class ChannelDB:
    def __init__(self):
        self.data: Dict[str, Any] = default_db()
        self.lock = asyncio.Lock()
        self.last_pull_ts: float = 0.0

    def _extract_file_id(self, description: Optional[str]) -> Optional[str]:
        if not description:
            return None
        for line in description.splitlines():
            line = line.strip()
            if line.startswith("DB_FILE_ID:"):
                return line.split("DB_FILE_ID:", 1)[1].strip()
        return None

    async def load(self, bot, force: bool = False) -> Dict[str, Any]:
        async with self.lock:
            now = time.time()
            if not force and (now - self.last_pull_ts) < 5:
                return self.data

            loaded_ok = False
            if DB_CHANNEL_ID:
                try:
                    chat = await bot.get_chat(DB_CHANNEL_ID)
                    file_id = self._extract_file_id(chat.description)
                    if file_id:
                        tg_file = await bot.get_file(file_id)
                        raw = await tg_file.download_as_bytearray()
                        parsed = json.loads(raw.decode("utf-8"))
                        self.data = merge_defaults(parsed)
                        loaded_ok = True
                except Exception as e:
                    logger.warning(f"DB Channel load skipped/failed: {e}")

            if not loaded_ok and os.path.exists(LOCAL_DB_FILE):
                try:
                    with open(LOCAL_DB_FILE, "r", encoding="utf-8") as f:
                        self.data = merge_defaults(json.load(f))
                except Exception as e:
                    logger.warning(f"Local DB load failed: {e}")

            self.last_pull_ts = now
            return self.data

    async def save(self, bot) -> None:
        async with self.lock:
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
            with open(LOCAL_DB_FILE, "w", encoding="utf-8") as f:
                f.write(payload)

            if DB_CHANNEL_ID:
                try:
                    bio = io.BytesIO(payload.encode("utf-8"))
                    bio.name = LOCAL_DB_FILE
                    old_msg_id = self.data.get("meta", {}).get("last_db_msg_id", 0)
                    msg = await bot.send_document(
                        chat_id=DB_CHANNEL_ID,
                        document=bio,
                        caption=f"DB Sync: {now_mmt_str()}",
                    )
                    new_file_id = msg.document.file_id
                    self.data.setdefault("meta", {})["last_db_msg_id"] = msg.message_id
                    await bot.set_chat_description(
                        chat_id=DB_CHANNEL_ID,
                        description=f"DB_FILE_ID:{new_file_id}\nUPDATED:{now_mmt_str()}",
                    )
                    if old_msg_id and old_msg_id != msg.message_id:
                        try:
                            await bot.delete_message(DB_CHANNEL_ID, old_msg_id)
                        except Exception:
                            pass
                except Exception as e:
                    logger.error(f"Failed saving DB to DB_CHANNEL_ID: {e}")
            self.last_pull_ts = time.time()


DB = ChannelDB()

# ==========================================
# 4. CROSS-BOT SYNC HELPER
# ==========================================
def get_all_sync_tokens() -> Dict[str, str]:
    """Map bot_id (str) -> token for current bot + SYNC_BOT_TOKENS."""
    tokens: Dict[str, str] = {}
    for tok in [BOT_TOKEN] + SYNC_BOT_TOKENS:
        if tok and ":" in tok:
            bot_id = tok.split(":", 1)[0]
            tokens[bot_id] = tok
    return tokens


async def edit_message_via_token(
    token: str,
    chat_id: int,
    message_id: int,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup],
) -> None:
    url = f"https://api.telegram.org/bot{token}/editMessageText"
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = markup_to_raw_dict(reply_markup)

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json=payload)
        if resp.status_code != 200 and "style" in resp.text.lower() and reply_markup:
            payload["reply_markup"] = markup_to_raw_dict(strip_keyboard_styles(reply_markup))
            await client.post(url, json=payload)


# ==========================================
# 5. CORE LOGIC: LEGACY CHECK + STATUS CALCULATION
# ==========================================
async def check_user_legacy_vip_groups(bot, user_id: int) -> Tuple[List[str], int]:
    """
    Returns (joined_labels, legacy_value_ks).
    Checks P.1 (5,000), P.2 (6,000), P.3 (8,000).
    Highest joined tier determines legacy value.
    """
    vip_groups = DB.data.get("vip_groups", {})
    joined_keys: List[str] = []

    for key in ("p1", "p2", "p3"):
        gid = int(vip_groups.get(key, {}).get("id") or 0)
        if not gid:
            continue
        try:
            member = await bot.get_chat_member(gid, user_id)
            st = str(member.status)
            is_in = st in ("member", "administrator", "creator") or (
                st == "restricted" and bool(getattr(member, "is_member", False))
            )
            if is_in:
                joined_keys.append(key)
        except Exception as e:
            logger.debug(f"get_chat_member failed for {key} ({gid}) user {user_id}: {e}")

    labels = [LEGACY_VALUES[k][0] for k in joined_keys]
    legacy_val = 0
    if "p3" in joined_keys:
        legacy_val = 8000
    elif "p2" in joined_keys:
        legacy_val = 6000
    elif "p1" in joined_keys:
        legacy_val = 5000

    return labels, legacy_val


def get_vip_group_ids() -> set:
    vip_groups = DB.data.get("vip_groups", {})
    ids = set()
    for k in ("p1", "p2", "p3"):
        gid = int(vip_groups.get(k, {}).get("id") or 0)
        if gid:
            ids.add(gid)
    return ids


async def evaluate_join_request(
    bot,
    target_chat_id: int,
    user_id: int,
) -> Dict[str, Any]:
    """
    Evaluates all 5 scenarios:
    1. No payment + not legacy -> Red: ငွေမလွှဲရသေးပါ (0 Ks)
    2. New member paid VIP package in Bot -> Green: ငွေလွှဲပြီး: X Ks (no double counting!)
    3. Legacy member (P.1/P.2/P.3) + 0 new paid -> Red: အသစ်မလွှဲရသေး (0 Ks) | ဟောင်း Y Ks
    4. Legacy member + new Upgrade/Bot paid -> Green: ဟောင်း Y + အသစ် X = Total Ks
    5. 1 Movie channel (not P.1/P.2/P.3) -> Only checks Bot payment (1,000 / 2,000 Ks), never mixes legacy 5,000 Ks
    """
    vip_ids = get_vip_group_ids()
    is_1movie_channel = (len(vip_ids) > 0 and target_chat_id not in vip_ids)

    all_payments = [
        p for p in DB.data.get("payments", {}).values()
        if int(p.get("user_id", 0)) == int(user_id)
    ]
    approved = [p for p in all_payments if p.get("status") == "approved"]
    pending = [p for p in all_payments if p.get("status") == "pending"]
    approved.sort(key=lambda x: x.get("approved_at", x.get("created_at", "")))

    approved_1movie = [p for p in approved if p.get("category") == "1movie"]
    approved_vip_pkg = [p for p in approved if p.get("category") == "vip_package"]
    approved_upgrade = [p for p in approved if p.get("category") == "upgrade"]

    has_full_vip_pkg = len(approved_vip_pkg) > 0
    total_bot_paid = sum(int(p.get("amount", 0)) for p in approved)
    total_1movie_paid = sum(int(p.get("amount", 0)) for p in approved_1movie)
    total_vip_and_upgrade = sum(
        int(p.get("amount", 0)) for p in (approved_vip_pkg + approved_upgrade)
    )

    last_approved = approved[-1] if approved else None
    last_1movie = approved_1movie[-1] if approved_1movie else None

    legacy_labels: List[str] = []
    legacy_val = 0
    if not is_1movie_channel:
        legacy_labels, legacy_val = await check_user_legacy_vip_groups(bot, user_id)

    legacy_str = ", ".join(legacy_labels) if legacy_labels else "မရှိပါ"

    # Build result per scenario
    if is_1movie_channel:
        # Scenario 5: 1 Movie channel
        if approved_1movie:
            amt = int(last_1movie.get("amount", 0))
            cnt = len(approved_1movie)
            btn_text = (
                f"🟢 ငွေလွှဲပြီး: {fmt_ks(amt)}"
                if cnt == 1
                else f"🟢 ငွေလွှဲပြီး: {fmt_ks(amt)} ({cnt} ကြိမ်)"
            )
            btn_style = "success"
            detail_lines = [
                f"💰 <b>အတည်ပြုပြီးငွေ:</b> <b>{fmt_ks(amt)}</b> "
                f"({esc(last_1movie.get('package_name', '1 Movie'))} – {esc(last_1movie.get('approved_date', ''))})"
            ]
            if cnt > 1:
                detail_lines.append(f"💵 <b>1 Movie စုစုပေါင်း:</b> {fmt_ks(total_1movie_paid)} ({cnt} ကြိမ်)")
            popup = (
                f"ℹ️ ငွေလွှဲမှတ်တမ်း (1 Movie)\n"
                f"• နောက်ဆုံးလွှဲငွေ: {fmt_ks(amt)}\n"
                f"• 1 Movie စုစုပေါင်း: {fmt_ks(total_1movie_paid)} ({cnt} ကြိမ်)\n"
                f"• Pending: {len(pending)} ခု"
            )
        elif approved:
            btn_text = f"🟢 ငွေလွှဲပြီး: {fmt_ks(total_bot_paid)}"
            btn_style = "success"
            detail_lines = [
                f"💰 <b>အတည်ပြုပြီးငွေ:</b> <b>{fmt_ks(total_bot_paid)}</b> "
                f"({esc(last_approved.get('package_name', ''))} – {esc(last_approved.get('approved_date', ''))})"
            ]
            popup = (
                f"ℹ️ ငွေလွှဲမှတ်တမ်း\n"
                f"• Bot ငွေစုစုပေါင်း: {fmt_ks(total_bot_paid)} ({len(approved)} ကြိမ်)\n"
                f"• နောက်ဆုံး Package: {last_approved.get('package_name', '')}"
            )
        else:
            btn_text = "🔴 ငွေမလွှဲရသေးပါ (0 Ks)"
            btn_style = "danger"
            pend_note = " (ပြေစာစစ်ဆေးဆဲ Pending ရှိ)" if pending else ""
            detail_lines = [f"💳 <b>ငွေလွှဲအခြေအနေ:</b> မလွှဲရသေးပါ (0 Ks){pend_note}"]
            popup = (
                f"ℹ️ ငွေလွှဲမှတ်တမ်း (1 Movie)\n"
                f"• အတည်ပြုငွေ: 0 Ks\n"
                f"• စစ်ဆေးဆဲ Pending: {len(pending)} ခု"
            )
        return {
            "is_1movie": True,
            "btn_text": btn_text,
            "btn_style": btn_style,
            "detail_lines": detail_lines,
            "popup": popup,
        }

    # VIP Channels (P.1 / P.2 / P.3 or unconfigured VIP groups)
    if has_full_vip_pkg:
        # Scenario 2: New Member bought VIP package via Bot -> Do NOT double-count legacy
        paid = total_vip_and_upgrade if total_vip_and_upgrade > 0 else total_bot_paid
        btn_text = f"🟢 ငွေလွှဲပြီး: {fmt_ks(paid)}"
        btn_style = "success"
        detail_lines = [
            f"💰 <b>အတည်ပြုပြီးငွေ:</b> <b>{fmt_ks(paid)}</b> "
            f"({esc(last_approved.get('package_name', ''))} – {esc(last_approved.get('approved_date', ''))})"
        ]
        popup = (
            f"ℹ️ ငွေလွှဲမှတ်တမ်း (Member အသစ်)\n"
            f"• Bot မှ အတည်ပြုငွေ: {fmt_ks(paid)} ({len(approved)} ကြိမ်)\n"
            f"• Package: {last_approved.get('package_name', '')}\n"
            f"• (Bot မှ ဝယ်ပြီးသားမို့ ဟောင်းငွေ ထပ်မပေါင်းပါ)"
        )
    elif legacy_val > 0 and total_bot_paid == 0:
        # Scenario 3: Legacy Member + NO new Bot payment -> RED button!
        btn_text = f"🔴 အသစ်မလွှဲရသေး (0 Ks) | ဟောင်း {legacy_val:,}"
        btn_style = "danger"
        pend_note = " (ပြေစာ Pending ရှိ)" if pending else ""
        detail_lines = [
            f"📂 <b>ဝင်ပြီးသား Group (ဟောင်း):</b> {esc(legacy_str)} ({fmt_ks(legacy_val)})",
            f"💳 <b>အသစ်လွှဲငွေ:</b> မလွှဲရသေးပါ (0 Ks){pend_note}",
        ]
        popup = (
            f"ℹ️ ငွေလွှဲမှတ်တမ်း (Member ဟောင်း)\n"
            f"• ဟောင်း Group: {legacy_str} ({fmt_ks(legacy_val)})\n"
            f"• အသစ် Bot ငွေ: 0 Ks\n"
            f"• စစ်ဆေးဆဲ Pending: {len(pending)} ခု\n"
            f"⚠️ အသစ်ငွေမလွှဲရသေးပါ"
        )
    elif legacy_val > 0 and total_bot_paid > 0:
        # Scenario 4: Legacy Member + New Upgrade/Bot payment -> GREEN combined!
        new_paid = total_vip_and_upgrade if total_vip_and_upgrade > 0 else total_bot_paid
        total_combined = legacy_val + new_paid
        btn_text = f"🟢 ဟောင်း {legacy_val:,} + အသစ် {new_paid:,} = {fmt_ks(total_combined)}"
        btn_style = "success"
        detail_lines = [
            f"📂 <b>ဝင်ပြီးသား Group (ဟောင်း):</b> {esc(legacy_str)} ({fmt_ks(legacy_val)})",
            f"💰 <b>အသစ်အတည်ပြုငွေ:</b> <b>{fmt_ks(new_paid)}</b> "
            f"({esc(last_approved.get('package_name', ''))} – {esc(last_approved.get('approved_date', ''))})",
            f"💵 <b>စုစုပေါင်းတန်ဖိုး:</b> <b>{fmt_ks(total_combined)}</b> "
            f"<i>(ဟောင်း {legacy_val:,} + အသစ် {new_paid:,})</i>",
        ]
        popup = (
            f"ℹ️ ငွေလွှဲမှတ်တမ်း အသေးစိတ်\n"
            f"• ဟောင်း Group: {legacy_str} ({fmt_ks(legacy_val)})\n"
            f"• အသစ် Bot ငွေ: {fmt_ks(new_paid)} ({len(approved)} ကြိမ်)\n"
            f"• စုစုပေါင်း: {fmt_ks(total_combined)}"
        )
    elif total_bot_paid > 0:
        # Paid via Bot (e.g. upgrade or 1movie) without being in legacy groups
        btn_text = f"🟢 ငွေလွှဲပြီး: {fmt_ks(total_bot_paid)}"
        btn_style = "success"
        detail_lines = [
            f"💰 <b>အတည်ပြုပြီးငွေ:</b> <b>{fmt_ks(total_bot_paid)}</b> "
            f"({esc(last_approved.get('package_name', ''))} – {esc(last_approved.get('approved_date', ''))})"
        ]
        popup = (
            f"ℹ️ ငွေလွှဲမှတ်တမ်း\n"
            f"• အသစ် Bot ငွေ: {fmt_ks(total_bot_paid)} ({len(approved)} ကြိမ်)\n"
            f"• Package: {last_approved.get('package_name', '')}"
        )
    else:
        # Scenario 1: Totally unpaid
        btn_text = "🔴 ငွေမလွှဲရသေးပါ (0 Ks)"
        btn_style = "danger"
        pend_note = " (ပြေစာစစ်ဆေးဆဲ Pending ရှိ)" if pending else ""
        detail_lines = [f"💳 <b>ငွေလွှဲအခြေအနေ:</b> မလွှဲရသေးပါ (0 Ks){pend_note}"]
        popup = (
            f"ℹ️ ငွေလွှဲမှတ်တမ်း\n"
            f"• ဟောင်း Group: မရှိပါ\n"
            f"• အသစ် Bot ငွေ: 0 Ks\n"
            f"• စစ်ဆေးဆဲ Pending: {len(pending)} ခု"
        )

    return {
        "is_1movie": False,
        "btn_text": btn_text,
        "btn_style": btn_style,
        "detail_lines": detail_lines,
        "popup": popup,
    }


def build_join_request_card(
    req: Dict[str, Any],
    eval_res: Dict[str, Any],
    final_status_line: Optional[str] = None,
) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    bot_uname = req.get("bot_username", "")
    bot_tag = f" (@{esc(bot_uname)})" if bot_uname else ""
    ch_title = esc(req.get("chat_title", "Channel"))
    if eval_res.get("is_1movie"):
        ch_title += " <i>(1 Movie)</i>"

    uname = req.get("username")
    user_disp = esc(req.get("user_name", "Customer"))
    if uname:
        user_disp += f" (@{esc(uname)})"

    lines = [
        f"🚪 <b>Channel Join Request အသစ်!</b>{bot_tag}",
        "",
        f"📢 Channel: <b>{ch_title}</b>",
        f"👤 Customer: {user_disp}",
        f"🆔 User ID: <code>{req['user_id']}</code>",
    ]
    lines.extend(eval_res["detail_lines"])
    if final_status_line:
        lines.append("")
        lines.append(final_status_line)

    text = "\n".join(lines)

    if final_status_line:
        return text, None

    cid = req["chat_id"]
    uid = req["user_id"]
    kb = InlineKeyboardMarkup([
        [styled_button(eval_res["btn_text"], callback_data=f"jr_st:{cid}:{uid}", style=eval_res["btn_style"])],
        [
            styled_button("✅ Accept (လက်ခံမည်)", callback_data=f"jr_ok:{cid}:{uid}", style="success"),
            styled_button("❌ Decline (ငြင်းမည်)", callback_data=f"jr_no:{cid}:{uid}", style="danger"),
        ],
    ])
    return text, kb


async def sync_update_join_request_messages(
    bot,
    req: Dict[str, Any],
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup],
) -> None:
    my_bot_id = str(bot.id)
    token_map = get_all_sync_tokens()

    for m in req.get("messages", []):
        m_bot_id = str(m.get("bot_id", my_bot_id))
        m_chat_id = int(m["chat_id"])
        m_msg_id = int(m["message_id"])
        try:
            if m_bot_id == my_bot_id:
                await safe_edit_message_text(bot, m_chat_id, m_msg_id, text, reply_markup)
            elif m_bot_id in token_map:
                await edit_message_via_token(
                    token_map[m_bot_id], m_chat_id, m_msg_id, text, reply_markup
                )
        except Exception as e:
            logger.debug(f"Could not edit JR message {m_msg_id} for admin {m_chat_id}: {e}")


async def refresh_pending_join_requests_for_user(bot, user_id: int) -> None:
    """Called when Admin approves a payment slip -> live-flips Red button to Green!"""
    for req in DB.data.get("join_requests", {}).values():
        if int(req.get("user_id", 0)) == int(user_id) and req.get("status") == "pending":
            eval_res = await evaluate_join_request(bot, int(req["chat_id"]), int(user_id))
            text, kb = build_join_request_card(req, eval_res)
            await sync_update_join_request_messages(bot, req, text, kb)


# ==========================================
# 6. JOIN REQUEST HANDLERS
# ==========================================
async def handle_chat_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    jr = update.chat_join_request
    if not jr:
        return

    await DB.load(context.bot, force=True)
    chat = jr.chat
    user = jr.from_user
    req_key = f"{chat.id}_{user.id}"

    me = await context.bot.get_me()
    req = DB.data["join_requests"].get(req_key, {})
    existing_msgs = req.get("messages", []) if req.get("status") == "pending" else []

    req = {
        "chat_id": chat.id,
        "chat_title": chat.title or str(chat.id),
        "user_id": user.id,
        "user_name": user.full_name,
        "username": user.username or "",
        "bot_username": me.username or "",
        "status": "pending",
        "created_at": now_mmt_str(),
        "messages": existing_msgs,
    }

    eval_res = await evaluate_join_request(context.bot, chat.id, user.id)
    text, kb = build_join_request_card(req, eval_res)

    for admin_id in ADMIN_IDS:
        try:
            sent = await safe_send_message(context.bot, admin_id, text, reply_markup=kb)
            req["messages"].append({
                "bot_id": str(context.bot.id),
                "chat_id": admin_id,
                "message_id": sent.message_id,
            })
        except Exception as e:
            logger.error(f"Failed notifying admin {admin_id} for join request: {e}")

    DB.data["join_requests"][req_key] = req
    await DB.save(context.bot)


async def handle_jr_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or query.from_user.id not in ADMIN_IDS:
        if query:
            await query.answer("Admin များသာ အသုံးပြုနိုင်ပါသည်။", show_alert=True)
        return

    parts = query.data.split(":")
    action, chat_id, user_id = parts[0], int(parts[1]), int(parts[2])
    req_key = f"{chat_id}_{user_id}"

    await DB.load(context.bot, force=True)
    req = DB.data.get("join_requests", {}).get(req_key)

    # Clicking the Green/Red status button -> ONLY show details popup!
    if action == "jr_st":
        eval_res = await evaluate_join_request(context.bot, chat_id, user_id)
        await query.answer(eval_res["popup"][:200], show_alert=True)
        return

    if not req:
        await query.answer("Request မှတ်တမ်း မတွေ့တော့ပါ။", show_alert=True)
        return

    if req.get("status") != "pending":
        await query.answer(f"ဤ Request ကို {req.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
        return

    admin_name = esc(query.from_user.full_name)
    eval_res = await evaluate_join_request(context.bot, chat_id, user_id)

    if action == "jr_ok":
        try:
            await context.bot.approve_chat_join_request(chat_id=chat_id, user_id=user_id)
            req["status"] = "approved"
            status_line = f"✅ <b>Accepted</b> by {admin_name} ({now_mmt_str()})"
            await query.answer("✅ လက်ခံပြီးပါပြီ!", show_alert=False)
        except BadRequest as e:
            if "user_already_participant" in str(e).lower():
                req["status"] = "approved"
                status_line = f"✅ <b>Already Joined</b> (Checked by {admin_name})"
                await query.answer("Customer က Group ထဲ ဝင်ပြီးသားဖြစ်နေပါတယ်။", show_alert=True)
            else:
                await query.answer(f"Error: {e}", show_alert=True)
                return
        except Exception as e:
            await query.answer(f"Error: {e}", show_alert=True)
            return
    else:
        try:
            await context.bot.decline_chat_join_request(chat_id=chat_id, user_id=user_id)
        except Exception as e:
            logger.warning(f"Decline warning: {e}")
        req["status"] = "declined"
        status_line = f"❌ <b>Declined</b> by {admin_name} ({now_mmt_str()})"
        await query.answer("❌ ငြင်းပယ်ပြီးပါပြီ!", show_alert=False)

    DB.data["join_requests"][req_key] = req
    await DB.save(context.bot)

    final_text, _ = build_join_request_card(req, eval_res, final_status_line=status_line)
    await sync_update_join_request_messages(context.bot, req, final_text, None)


# ==========================================
# 7. CUSTOMER FLOW (START, PACKAGES, SLIP UPLOAD)
# ==========================================
def build_customer_menu_kb() -> InlineKeyboardMarkup:
    rows = []
    for pkg in DB.data.get("packages", []):
        rows.append([
            styled_button(pkg["name"], callback_data=f"buy:{pkg['id']}", style="primary")
        ])
    poster_url = DB.data.get("settings", {}).get("poster_channel_url", "").strip()
    if poster_url:
        rows.append([styled_button("🎬 ဇာတ်ကား Poster များကြည့်ရန်", url=poster_url)])
    return InlineKeyboardMarkup(rows)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await DB.load(context.bot)
    user = update.effective_user
    DB.data["users"][str(user.id)] = {
        "id": user.id,
        "name": user.full_name,
        "username": user.username or "",
        "last_seen": now_mmt_str(),
    }
    context.user_data.pop("selected_pkg_id", None)
    context.user_data.pop("admin_state", None)

    welcome = DB.data["settings"].get("welcome_text", "VIP Bot မှ ကြိုဆိုပါတယ်")
    await safe_send_message(
        context.bot,
        update.effective_chat.id,
        welcome,
        reply_markup=build_customer_menu_kb(),
    )


async def handle_buy_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    await DB.load(context.bot)

    pkg_id = query.data.split(":", 1)[1]
    pkg = next((p for p in DB.data.get("packages", []) if p["id"] == pkg_id), None)
    if not pkg:
        await query.edit_message_text("Package မတွေ့ပါ။ /start ပြန်နှိပ်ပေးပါ။")
        return

    context.user_data["selected_pkg_id"] = pkg_id
    pay_info = DB.data["settings"].get("payment_info", "")
    text = (
        f"📦 <b>ရွေးချယ်ထားသော Package:</b> {esc(pkg['name'])}\n"
        f"💵 <b>ကျသင့်ငွေ:</b> <b>{fmt_ks(pkg['price'])}</b>\n\n"
        f"{pay_info}"
    )
    kb = InlineKeyboardMarkup([[styled_button("🔙 Package ပြန်ရွေးမည်", callback_data="back_home")]])
    await safe_edit_message_text(context.bot, query.message.chat_id, query.message.message_id, text, kb)


async def handle_back_home(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    context.user_data.pop("selected_pkg_id", None)
    welcome = DB.data["settings"].get("welcome_text", "VIP Bot မှ ကြိုဆိုပါတယ်")
    await safe_edit_message_text(
        context.bot,
        query.message.chat_id,
        query.message.message_id,
        welcome,
        build_customer_menu_kb(),
    )


async def handle_slip_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    if not msg or not user:
        return

    # Ignore if Admin is in an admin setup state
    if user.id in ADMIN_IDS and context.user_data.get("admin_state"):
        await handle_admin_input(update, context)
        return

    await DB.load(context.bot, force=True)
    pkg_id = context.user_data.get("selected_pkg_id")
    pkg = next((p for p in DB.data.get("packages", []) if p["id"] == pkg_id), None)
    if not pkg:
        await safe_send_message(
            context.bot,
            msg.chat_id,
            "⚠️ ကျေးဇူးပြု၍ အရင်ဆုံး Package တစ်ခု ရွေးချယ်ပြီးမှ ပြေစာပုံပို့ပေးပါ။",
            reply_markup=build_customer_menu_kb(),
        )
        return

    file_obj = msg.photo[-1] if msg.photo else msg.document
    if not file_obj:
        return

    tg_file = await context.bot.get_file(file_obj.file_id)
    raw_bytes = await tg_file.download_as_bytearray()
    slip_hash = hashlib.sha256(raw_bytes).hexdigest()

    is_duplicate = slip_hash in DB.data.get("slip_hashes", {})
    dup_warn = "\n🚨 <b>သတိပေးချက်: ဤပြေစာပုံကို ယခင်က ပို့ထားပြီးသားဖြစ်နေပါသည်!</b>" if is_duplicate else ""

    pay_id = uuid.uuid4().hex[:10]
    me = await context.bot.get_me()
    payment_rec = {
        "id": pay_id,
        "user_id": user.id,
        "user_name": user.full_name,
        "username": user.username or "",
        "package_id": pkg["id"],
        "package_name": pkg["name"],
        "category": pkg.get("category", "vip_package"),
        "amount": int(pkg["price"]),
        "status": "pending",
        "slip_hash": slip_hash,
        "bot_username": me.username or "",
        "created_at": now_mmt_str(),
        "approved_at": "",
        "approved_date": "",
        "admin_messages": [],
    }

    if SLIP_ARCHIVE_CHANNEL_ID:
        try:
            await context.bot.send_photo(
                chat_id=SLIP_ARCHIVE_CHANNEL_ID,
                photo=file_obj.file_id,
                caption=(
                    f"🧾 Slip #{pay_id}\n"
                    f"👤 {user.full_name} ({user.id})\n"
                    f"📦 {pkg['name']} - {fmt_ks(pkg['price'])}\n"
                    f"🕒 {now_mmt_str()}"
                ),
            )
        except Exception as e:
            logger.warning(f"Slip archive failed: {e}")

    uname_txt = f" (@{esc(user.username)})" if user.username else ""
    admin_caption = (
        f"💳 <b>ငွေလွှဲပြေစာ အသစ်!</b> (@{esc(me.username or '')})\n\n"
        f"👤 Customer: {esc(user.full_name)}{uname_txt}\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"📦 Package: <b>{esc(pkg['name'])}</b>\n"
        f"💵 Amount: <b>{fmt_ks(pkg['price'])}</b>\n"
        f"🕒 Time: {now_mmt_str()}"
        f"{dup_warn}"
    )
    kb = InlineKeyboardMarkup([[
        styled_button("✅ Approve (အတည်ပြုမည်)", callback_data=f"pay_ok:{pay_id}", style="success"),
        styled_button("❌ Reject (ငြင်းမည်)", callback_data=f"pay_no:{pay_id}", style="danger"),
    ]])

    for admin_id in ADMIN_IDS:
        try:
            sent = await context.bot.send_photo(
                chat_id=admin_id,
                photo=file_obj.file_id,
                caption=admin_caption,
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
            payment_rec["admin_messages"].append({
                "chat_id": admin_id,
                "message_id": sent.message_id,
            })
        except BadRequest as e:
            if "style" in str(e).lower():
                sent = await context.bot.send_photo(
                    chat_id=admin_id,
                    photo=file_obj.file_id,
                    caption=admin_caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=strip_keyboard_styles(kb),
                )
                payment_rec["admin_messages"].append({
                    "chat_id": admin_id,
                    "message_id": sent.message_id,
                })
        except Exception as e:
            logger.error(f"Send slip to admin {admin_id} failed: {e}")

    DB.data["payments"][pay_id] = payment_rec
    if not is_duplicate:
        DB.data["slip_hashes"][slip_hash] = pay_id
    await DB.save(context.bot)

    context.user_data.pop("selected_pkg_id", None)
    await safe_send_message(
        context.bot,
        msg.chat_id,
        "✅ ပြေစာလက်ခံရရှိပါပြီ။ Admin မှ စစ်ဆေးအတည်ပြုပြီးတာနဲ့ VIP Channel Link များ ပေးပို့ပေးပါမယ်နော်။",
    )


async def handle_payment_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or query.from_user.id not in ADMIN_IDS:
        if query:
            await query.answer("Admin များသာ အသုံးပြုနိုင်ပါသည်။", show_alert=True)
        return

    action, pay_id = query.data.split(":", 1)
    await DB.load(context.bot, force=True)
    pay = DB.data.get("payments", {}).get(pay_id)
    if not pay:
        await query.answer("ပြေစာမှတ်တမ်း မတွေ့ပါ။", show_alert=True)
        return

    if pay.get("status") != "pending":
        await query.answer(f"ဤပြေစာကို {pay.get('status')} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
        return

    admin_name = esc(query.from_user.full_name)
    uid = int(pay["user_id"])

    if action == "pay_ok":
        pay["status"] = "approved"
        pay["approved_at"] = now_mmt_str()
        pay["approved_date"] = today_mmt_str()
        pay["approved_by"] = query.from_user.full_name
        DB.data["payments"][pay_id] = pay
        await DB.save(context.bot)

        # Send links to customer
        pkg = next((p for p in DB.data.get("packages", []) if p["id"] == pay["package_id"]), None)
        links = pkg.get("links", []) if pkg else []
        link_rows = [[styled_button(f"🔗 VIP Channel ဝင်ရန် ({i+1})", url=lk, style="success")] for i, lk in enumerate(links)]
        cust_text = (
            f"✅ <b>ငွေလွှဲအတည်ပြုပြီးပါပြီ!</b>\n\n"
            f"📦 Package: <b>{esc(pay['package_name'])}</b>\n"
            f"💵 Amount: <b>{fmt_ks(pay['amount'])}</b>\n\n"
            + ("အောက်ပါခလုတ်များကို နှိပ်၍ Channel ထဲ Join Request ပို့ပေးပါ။" if links else "Admin မှ Channel Link ပေးပို့ပေးပါမည်။")
        )
        try:
            await safe_send_message(
                context.bot,
                uid,
                cust_text,
                reply_markup=InlineKeyboardMarkup(link_rows) if link_rows else None,
            )
        except Exception as e:
            logger.warning(f"Failed notifying customer {uid}: {e}")

        # LIVE-UPDATE any pending Join Request cards (Red -> Green)!
        await refresh_pending_join_requests_for_user(context.bot, uid)

        status_suffix = f"\n\n✅ <b>Approved</b> by {admin_name} ({now_mmt_str()})"
        await query.answer("✅ Approve ပြီးပါပြီ (Join Request ခလုတ်များ Live Update ပြီး)!", show_alert=False)
    else:
        pay["status"] = "rejected"
        pay["approved_at"] = now_mmt_str()
        DB.data["payments"][pay_id] = pay
        await DB.save(context.bot)

        try:
            await safe_send_message(
                context.bot,
                uid,
                "❌ ငွေလွှဲပြေစာ မကိုက်ညီပါသဖြင့် ငြင်းပယ်ခံရပါသည်။ ပြေစာအမှန်ကို ပြန်လည်စစ်ဆေးပေးပို့ပေးပါ။",
            )
        except Exception:
            pass
        status_suffix = f"\n\n❌ <b>Rejected</b> by {admin_name} ({now_mmt_str()})"
        await query.answer("❌ Reject ပြီးပါပြီ!", show_alert=False)

    new_caption = (query.message.caption_html or query.message.caption or "") + status_suffix
    for m in pay.get("admin_messages", []):
        try:
            await context.bot.edit_message_caption(
                chat_id=m["chat_id"],
                message_id=m["message_id"],
                caption=new_caption,
                parse_mode=ParseMode.HTML,
                reply_markup=None,
            )
        except Exception:
            pass


# ==========================================
# 8. ADMIN PANEL (/admin) & VIP GROUP LINKING
# ==========================================
def build_admin_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [styled_button("📂 VIP Group (P.1/P.2/P.3) ID ချိတ်ရန်", callback_data="adm_vip_groups", style="primary")],
        [styled_button("📦 Package & Link များစီမံရန်", callback_data="adm_pkgs")],
        [styled_button("💳 ငွေလွှဲအကောင့်စာသား ပြင်ရန်", callback_data="adm_payinfo")],
        [styled_button("🎬 Poster Channel Link ပြင်ရန်", callback_data="adm_poster")],
        [styled_button("📊 ဝင်ငွေစာရင်း (Report)", callback_data="adm_report", style="success")],
    ])


def build_vip_groups_screen() -> Tuple[str, InlineKeyboardMarkup]:
    vg = DB.data.get("vip_groups", {})
    lines = ["📂 <b>VIP Group (Member ဟောင်း စစ်ရန်)</b>\n"]
    for key in ("p1", "p2", "p3"):
        label, desc, val = LEGACY_VALUES[key]
        gid = int(vg.get(key, {}).get("id") or 0)
        gtitle = vg.get(key, {}).get("title") or ""
        if gid:
            t_str = f" ({esc(gtitle)})" if gtitle else ""
            lines.append(f"• <b>{label} ({desc} – {fmt_ks(val)}):</b> <code>{gid}</code>{t_str} ✅")
        else:
            lines.append(f"• <b>{label} ({desc} – {fmt_ks(val)}):</b> မချိတ်ရသေးပါ ⚠️")

    lines.append("\n<i>(Channel ထဲက စာတစ်ကြောင်းကို Bot ဆီ Forward ပို့လိုက်ရုံဖြင့် ID အလိုအလျောက် မှတ်ပေးပါမည်)</i>")
    kb = InlineKeyboardMarkup([
        [styled_button("📌 P.1 (10 Movies – 5,000) ချိတ်ရန်", callback_data="adm_set_vg:p1", style="primary")],
        [styled_button("📌 P.2 (20 Movies – 6,000) ချိတ်ရန်", callback_data="adm_set_vg:p2", style="primary")],
        [styled_button("📌 P.3 (30 Movies – 8,000) ချိတ်ရန်", callback_data="adm_set_vg:p3", style="primary")],
        [styled_button("🔙 Admin Menu", callback_data="adm_home")],
    ])
    return "\n".join(lines), kb


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id not in ADMIN_IDS:
        return
    await DB.load(context.bot, force=True)
    context.user_data.pop("admin_state", None)
    await safe_send_message(
        context.bot,
        update.effective_chat.id,
        "⚙️ <b>Admin Control Panel</b>\n\nပြုပြင်လိုသော အပိုင်းကို ရွေးချယ်ပါ။",
        reply_markup=build_admin_menu_kb(),
    )


async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or query.from_user.id not in ADMIN_IDS:
        if query:
            await query.answer("Admin only", show_alert=True)
        return
    await query.answer()
    await DB.load(context.bot, force=True)

    data = query.data
    cid = query.message.chat_id
    mid = query.message.message_id

    if data == "adm_home":
        context.user_data.pop("admin_state", None)
        await safe_edit_message_text(
            context.bot, cid, mid,
            "⚙️ <b>Admin Control Panel</b>\n\nပြုပြင်လိုသော အပိုင်းကို ရွေးချယ်ပါ။",
            build_admin_menu_kb(),
        )
    elif data == "adm_vip_groups":
        context.user_data.pop("admin_state", None)
        text, kb = build_vip_groups_screen()
        await safe_edit_message_text(context.bot, cid, mid, text, kb)
    elif data.startswith("adm_set_vg:"):
        key = data.split(":", 1)[1]
        label, desc, val = LEGACY_VALUES[key]
        context.user_data["admin_state"] = f"wait_vg:{key}"
        kb = InlineKeyboardMarkup([[styled_button("❌ Cancel", callback_data="adm_vip_groups", style="danger")]])
        await safe_edit_message_text(
            context.bot, cid, mid,
            f"📌 <b>{label} ({desc} – {fmt_ks(val)})</b> ချိတ်ဆက်ရန်:\n\n"
            f"1️⃣ အဲဒီ Channel ထဲက စာတစ်ကြောင်းကို ဒီ Bot ဆီ <b>Forward</b> ပို့လိုက်ပါ။\n"
            f"<i>(သို့မဟုတ် Channel ID <code>-100xxxxxxxxxx</code> ကို တိုက်ရိုက်ရိုက်ပို့ပါ)</i>",
            kb,
        )
    elif data == "adm_payinfo":
        context.user_data["admin_state"] = "wait_payinfo"
        kb = InlineKeyboardMarkup([[styled_button("❌ Cancel", callback_data="adm_home", style="danger")]])
        await safe_edit_message_text(
            context.bot, cid, mid,
            "💳 <b>ငွေလွှဲအကောင့်စာသား အသစ်ပို့ပေးပါ</b>\n\nလက်ရှိစာသား:\n"
            + DB.data["settings"].get("payment_info", ""),
            kb,
        )
    elif data == "adm_poster":
        context.user_data["admin_state"] = "wait_poster"
        cur = DB.data["settings"].get("poster_channel_url", "") or "မထည့်ရသေးပါ"
        kb = InlineKeyboardMarkup([[styled_button("❌ Cancel", callback_data="adm_home", style="danger")]])
        await safe_edit_message_text(
            context.bot, cid, mid,
            f"🎬 <b>Poster Channel Link</b> ပို့ပေးပါ (ဥပမာ `https://t.me/yourchannel`)\n"
            f"ဖျက်လိုပါက <code>clear</code> ဟု ပို့ပါ။\n\nလက်ရှိ Link: {esc(cur)}",
            kb,
        )
    elif data == "adm_pkgs":
        rows = []
        for p in DB.data.get("packages", []):
            lcnt = len(p.get("links", []))
            rows.append([styled_button(f"{p['name']} ({lcnt} links)", callback_data=f"adm_pkg_edit:{p['id']}")])
        rows.append([styled_button("🔙 Admin Menu", callback_data="adm_home")])
        await safe_edit_message_text(
            context.bot, cid, mid,
            "📦 <b>Package Link များပြင်ရန်</b>\n\nLink ထည့်လိုသော Package ကို နှိပ်ပါ။",
            InlineKeyboardMarkup(rows),
        )
    elif data.startswith("adm_pkg_edit:"):
        pid = data.split(":", 1)[1]
        pkg = next((p for p in DB.data.get("packages", []) if p["id"] == pid), None)
        if not pkg:
            return
        context.user_data["admin_state"] = f"wait_pkg_links:{pid}"
        cur_links = "\n".join(pkg.get("links", [])) or "မရှိသေးပါ"
        kb = InlineKeyboardMarkup([[styled_button("❌ Cancel", callback_data="adm_pkgs", style="danger")]])
        await safe_edit_message_text(
            context.bot, cid, mid,
            f"📦 <b>{esc(pkg['name'])}</b>\n\n"
            f"လက်ရှိ Link များ:\n<code>{esc(cur_links)}</code>\n\n"
            f"🔗 Link အသစ်များကို တစ်ကြောင်းလျှင် Link ၁ ခုစီ ရိုက်ပို့ပေးပါ (20/30 Movies ဆို ၂ ခု/၃ ခု ဆင့်ပို့နိုင်ပါသည်):",
            kb,
        )
    elif data == "adm_report":
        today = today_mmt_str()
        month = month_mmt_str()
        t_sum = m_sum = a_sum = 0
        t_cnt = m_cnt = a_cnt = 0
        for p in DB.data.get("payments", {}).values():
            if p.get("status") != "approved":
                continue
            amt = int(p.get("amount", 0))
            adate = p.get("approved_date", "")
            a_sum += amt
            a_cnt += 1
            if adate.startswith(month):
                m_sum += amt
                m_cnt += 1
            if adate == today:
                t_sum += amt
                t_cnt += 1
        text = (
            f"📊 <b>ဝင်ငွေစာရင်း (Report)</b>\n\n"
            f"📅 <b>ယနေ့ ({today}):</b> {fmt_ks(t_sum)} ({t_cnt} ဦး)\n"
            f"🗓 <b>ယခုလ ({month}):</b> {fmt_ks(m_sum)} ({m_cnt} ဦး)\n"
            f"💰 <b>စုစုပေါင်း:</b> {fmt_ks(a_sum)} ({a_cnt} ဦး)"
        )
        kb = InlineKeyboardMarkup([[styled_button("🔙 Admin Menu", callback_data="adm_home")]])
        await safe_edit_message_text(context.bot, cid, mid, text, kb)


async def handle_admin_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    user = update.effective_user
    if not msg or not user or user.id not in ADMIN_IDS:
        return

    state = context.user_data.get("admin_state")
    if not state:
        return

    await DB.load(context.bot, force=True)

    if state.startswith("wait_vg:"):
        key = state.split(":", 1)[1]
        gid = 0
        gtitle = ""

        # PTB v21+ forward_origin (MessageOriginChannel)
        fwd_origin = getattr(msg, "forward_origin", None)
        if fwd_origin and getattr(fwd_origin, "chat", None):
            gid = fwd_origin.chat.id
            gtitle = fwd_origin.chat.title or ""
        elif getattr(msg, "forward_from_chat", None):
            gid = msg.forward_from_chat.id
            gtitle = msg.forward_from_chat.title or ""
        elif msg.text and msg.text.strip().lstrip("-").isdigit():
            gid = int(msg.text.strip())
            try:
                ch = await context.bot.get_chat(gid)
                gtitle = ch.title or ""
            except Exception:
                gtitle = ""

        if not gid:
            await safe_send_message(
                context.bot,
                msg.chat_id,
                "⚠️ Channel ID မဖတ်နိုင်ပါ။ Channel ထဲက စာ ၁ ကြောင်း Forward ပို့ပေးပါ (သို့) <code>-100...</code> ID ကို တိုက်ရိုက်ပို့ပါ။",
            )
            return

        DB.data.setdefault("vip_groups", {})[key] = {"id": gid, "title": gtitle}
        await DB.save(context.bot)
        context.user_data.pop("admin_state", None)

        text, kb = build_vip_groups_screen()
        await safe_send_message(context.bot, msg.chat_id, f"✅ ချိတ်ဆက်ပြီးပါပြီ!\n\n{text}", reply_markup=kb)

    elif state == "wait_payinfo" and msg.text:
        DB.data["settings"]["payment_info"] = msg.text
        await DB.save(context.bot)
        context.user_data.pop("admin_state", None)
        await safe_send_message(
            context.bot, msg.chat_id, "✅ ငွေလွှဲအကောင့်စာသား ပြင်ဆင်ပြီးပါပြီ။",
            reply_markup=build_admin_menu_kb(),
        )

    elif state == "wait_poster" and msg.text:
        val = "" if msg.text.strip().lower() == "clear" else msg.text.strip()
        DB.data["settings"]["poster_channel_url"] = val
        await DB.save(context.bot)
        context.user_data.pop("admin_state", None)
        await safe_send_message(
            context.bot, msg.chat_id, "✅ Poster Channel Link သိမ်းဆည်းပြီးပါပြီ။",
            reply_markup=build_admin_menu_kb(),
        )

    elif state.startswith("wait_pkg_links:") and msg.text:
        pid = state.split(":", 1)[1]
        links = [ln.strip() for ln in msg.text.splitlines() if ln.strip().startswith("http")]
        for p in DB.data.get("packages", []):
            if p["id"] == pid:
                p["links"] = links
                break
        await DB.save(context.bot)
        context.user_data.pop("admin_state", None)
        await safe_send_message(
            context.bot, msg.chat_id, f"✅ Link {len(links)} ခု သိမ်းဆည်းပြီးပါပြီ။",
            reply_markup=build_admin_menu_kb(),
        )


# ==========================================
# 9. RENDER HEALTHCHECK SERVER & MAIN
# ==========================================
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"VIP Bot is running")

    def log_message(self, format, *args):
        return


def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    logger.info(f"Health server listening on port {PORT}")
    server.serve_forever()


async def post_init(app: Application) -> None:
    await DB.load(app.bot, force=True)
    logger.info("Centralized DB loaded successfully.")


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing!")

    threading.Thread(target=start_health_server, daemon=True).start()

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    # Commands
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("admin", cmd_admin))

    # Join Requests
    app.add_handler(ChatJoinRequestHandler(handle_chat_join_request))

    # Callbacks
    app.add_handler(CallbackQueryHandler(handle_jr_callback, pattern=r"^jr_(ok|no|st):"))
    app.add_handler(CallbackQueryHandler(handle_payment_callback, pattern=r"^pay_(ok|no):"))
    app.add_handler(CallbackQueryHandler(handle_buy_callback, pattern=r"^buy:"))
    app.add_handler(CallbackQueryHandler(handle_back_home, pattern=r"^back_home$"))
    app.add_handler(CallbackQueryHandler(handle_admin_callback, pattern=r"^adm_"))

    # Messages (Slips & Admin Inputs)
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_slip_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_input))

    logger.info("Bot polling started...")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
