import asyncio
import datetime
import json
import html
import logging
import os
import random
import re
import ssl
import time
import urllib.request

try:
    import httpx
except ImportError:
    httpx = None

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import MessageEntityType, ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError, BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
from database import db

# Logging setup
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=[
        logging.FileHandler(getattr(config, "LOG_FILE", "bot_errors.log")),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


# Custom Log Handler for MongoDB
class MongoLogHandler(logging.Handler):
    def emit(self, record):
        log_entry = self.format(record)
        if getattr(db, "is_connected", False):
            try:
                asyncio.create_task(db.log_event(record.levelname, log_entry))
            except Exception:
                pass


logger.addHandler(MongoLogHandler())

# Multi-message batch queue for handling simultaneous incoming messages
_USER_MESSAGE_BATCHES = {}

# Global memory reference for bot_data
_ACTIVE_BOT_DATA = {}

# ==========================================
# EMOJI UTILITIES & AUTO-LEARNING SYSTEM
# ==========================================

BUILTIN_UI_PREMIUM_EMOJIS = {}


def get_all_premium_emojis(bot_data_or_emojis=None) -> dict:
    normalized = {}

    def ingest(k, v):
        if not k or not v:
            return
        if isinstance(v, (list, tuple)) and len(v) >= 2:
            e_char, e_id = str(v[0]).strip(), str(v[1]).strip()
        elif isinstance(v, dict):
            e_char = str(v.get("char") or k).strip()
            e_id = str(v.get("id") or v.get("emoji_id") or "").strip()
        else:
            e_char = str(k).strip()
            e_id = str(v).strip()

        if e_char and e_id and str(e_id).isdigit():
            base_char = e_char.replace("\ufe0f", "").replace("\ufe0e", "")
            variant_char = base_char + "\ufe0f"
            normalized[e_char] = e_id
            normalized[base_char] = e_id
            normalized[variant_char] = e_id

    # 1. Direct fetch from MongoDB cached live emojis
    db_emojis = db.get_cached_emojis() if hasattr(db, "get_cached_emojis") else {}
    for k, v in (db_emojis or {}).items():
        ingest(k, v)

    for k, v in BUILTIN_UI_PREMIUM_EMOJIS.items():
        ingest(k, v)

    for k, v in getattr(config, "UI_PREMIUM_EMOJIS", {}).items():
        ingest(k, v)

    for k, v in getattr(config, "DEFAULT_PREMIUM_EMOJIS", {}).items():
        ingest(k, v)

    source = bot_data_or_emojis or _ACTIVE_BOT_DATA
    if isinstance(source, dict):
        p_dict = source.get("premium_emojis") if "premium_emojis" in source else source
        if isinstance(p_dict, dict):
            for k, v in p_dict.items():
                ingest(k, v)

    return normalized


def get_unique_emojis_list(bot_data_or_emojis=None) -> list:
    all_emojis = get_all_premium_emojis(bot_data_or_emojis)
    seen_ids = set()
    unique_list = []
    for char, eid in all_emojis.items():
        eid_str = str(eid).strip()
        if eid_str and eid_str not in seen_ids:
            seen_ids.add(eid_str)
            clean_char = char.replace("\ufe0f", "").replace("\ufe0e", "")
            unique_list.append((clean_char, eid_str))
    return unique_list


def apply_premium_emojis(text: str, premium_emojis: dict = None) -> str:
    """
    Transforms regular Unicode emojis into Telegram animated <tg-emoji emoji-id="..."> tags.
    CRITICAL: Fully preserves <code>...</code> and <pre>...</pre> blocks (both tags AND contents!)
    so copyable code blocks are NEVER broken and Telegram entity parser never throws
    'Tag tg-emoji is not allowed inside code'!
    """
    if not text or not isinstance(text, str):
        return text or ""

    all_emojis = get_all_premium_emojis(premium_emojis)
    if not all_emojis:
        return text

    placeholders = {}

    def save_block(m):
        key = f"\x00TG_BLK_{len(placeholders)}\x00"
        placeholders[key] = m.group(0)
        return key

    # 1. Protect <code>...</code> and <pre>...</pre> blocks ENTIRELY (both tags and copyable inner content!)
    protected = re.sub(r'<(code|pre)[^>]*>.*?</\1>', save_block, text, flags=re.DOTALL | re.IGNORECASE)

    # 2. Protect existing <tg-emoji ...>...</tg-emoji> blocks
    protected = re.sub(r'<tg-emoji[^>]*>.*?</tg-emoji>', save_block, protected, flags=re.DOTALL | re.IGNORECASE)

    # 3. Protect all other HTML tags (<a ...>, <b>, <i>, <s>, <u>, etc.)
    protected = re.sub(r'<[^>]+>', save_block, protected)

    # 4. Build unique base-char map sorted longest to shortest
    unique_emoji_map = {}
    for char, eid in all_emojis.items():
        if not char or not eid:
            continue
        base = char.replace("\ufe0f", "").replace("\ufe0e", "")
        if base and str(eid).isdigit() and base not in unique_emoji_map:
            unique_emoji_map[base] = str(eid)

    sorted_bases = sorted(unique_emoji_map.items(), key=lambda x: len(x[0]), reverse=True)

    for base_char, emoji_id in sorted_bases:
        if base_char not in protected:
            continue
        pattern = re.escape(base_char) + r'[\ufe0e\ufe0f]?'

        def replace_match(m, eid=emoji_id):
            matched_text = m.group(0)
            tag = f'<tg-emoji emoji-id="{eid}">{matched_text}</tg-emoji>'
            key = f"\x00TG_EMOJI_{len(placeholders)}\x00"
            placeholders[key] = tag
            return key

        protected = re.sub(pattern, replace_match, protected)

    # 5. Restore placeholders in reverse order
    for key, val in reversed(list(placeholders.items())):
        protected = protected.replace(key, val)

    return protected


def format_button_emoji(btn_text: str, is_reply_keyboard: bool = False, style: str = None, colors_enabled: bool = True, premium_emojis: dict = None) -> tuple:
    """
    Processes button text and returns (cleaned_text, api_kwargs).
    For reply keyboards & inline keyboards: sets custom animated emoji icon and strips duplicate / secondary emojis so there is always exactly 1 premium emoji.
    """
    if not btn_text or not isinstance(btn_text, str):
        return "", ({"style": style} if (colors_enabled and style) else None)

    all_emojis = get_all_premium_emojis(premium_emojis)
    api_kwargs = {}

    if colors_enabled and style:
        api_kwargs["style"] = style

    found_id = None
    found_char = None

    # Check if raw <tg-emoji emoji-id="..."> tag is present in btn_text
    tg_match = re.search(r'<tg-emoji\s+emoji-id=["\'](\d+)["\']>(.*?)</tg-emoji>', btn_text)
    if tg_match:
        found_id = tg_match.group(1)
        found_char = tg_match.group(2)
        btn_text = re.sub(r'<tg-emoji\s+emoji-id=["\']\d+["\']>(.*?)</tg-emoji>', r'\2', btn_text)

    # Strip any remaining HTML tags from button text
    cleaned_text = re.sub(r'<[^>]+>', '', btn_text).strip()

    # Find earliest occurring emoji in button text so the primary/leading icon is selected
    if not found_id:
        earliest_pos = len(cleaned_text) + 1
        for char, eid in all_emojis.items():
            pos = cleaned_text.find(char)
            if pos != -1 and pos < earliest_pos:
                earliest_pos = pos
                found_id = eid
                found_char = char

    # Strip any accidental color dots (🔵, 🟢, 🔴) so there is NEVER 2 emojis on a button!
    for s_em in ["🔵", "🟢", "🔴"]:
        if cleaned_text.startswith(s_em):
            cleaned_text = cleaned_text[len(s_em):].strip()

    # Attach animated custom premium emoji icon & remove only the exact icon char (NEVER destroy styled text!)
    if found_id:
        api_kwargs["icon_custom_emoji_id"] = str(found_id)
        if found_char:
            base_char = found_char.replace("\ufe0f", "").replace("\ufe0e", "")
            cleaned_text = cleaned_text.replace(found_char, '').replace(base_char, '')
        cleaned_text = re.sub(r'\s+', ' ', cleaned_text).strip()

    # Fallback if text was somehow emptied
    if not cleaned_text:
        cleaned_text = re.sub(r'<[^>]+>', '', btn_text).strip() or "Button"

    return cleaned_text, (api_kwargs if api_kwargs else None)


def is_valid_telegram_url(url: str) -> bool:
    """Verifies that a URL has a valid schema and resolvable host structure acceptable to Telegram."""
    if not url or not isinstance(url, str):
        return False
    u = url.strip().replace(" ", "")
    if not (u.startswith("http://") or u.startswith("https://") or u.startswith("tg://")):
        return False
    if u.startswith("http://") or u.startswith("https://"):
        try:
            domain_part = u.split("://", 1)[1].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
            if "." not in domain_part or domain_part.startswith(".") or domain_part.endswith(".") or len(domain_part) < 4:
                return False
        except Exception:
            return False
    return True


def make_inline_btn(text: str, callback_data: str = None, url: str = None, style: str = None, colors_enabled: bool = True, premium_emojis: dict = None) -> InlineKeyboardButton:
    cleaned_text, api_kwargs = format_button_emoji(
        text,
        is_reply_keyboard=False,
        style=style,
        colors_enabled=colors_enabled,
        premium_emojis=premium_emojis
    )
    if url and is_valid_telegram_url(url):
        return InlineKeyboardButton(text=cleaned_text, url=url, api_kwargs=api_kwargs)
    elif callback_data:
        return InlineKeyboardButton(text=cleaned_text, callback_data=callback_data, api_kwargs=api_kwargs)
    else:
        return InlineKeyboardButton(text=cleaned_text, callback_data="none", api_kwargs=api_kwargs)


# ==========================================
# SAFE MESSAGE SEND / EDIT / REPLY HELPERS
# ==========================================

async def safe_send_message(bot, chat_id: int, text: str, parse_mode=ParseMode.HTML, reply_markup=None, premium_emojis: dict = None):
    """
    Sends HTML message with universal premium emojis.
    Gracefully handles entity parsing errors by falling back cleanly.
    """
    formatted_text = text
    if parse_mode == ParseMode.HTML and text:
        formatted_text = apply_premium_emojis(text, premium_emojis or _ACTIVE_BOT_DATA.get("premium_emojis") or (db.get_cached_emojis() if hasattr(db, "get_cached_emojis") else {}))

    try:
        return await bot.send_message(chat_id=chat_id, text=formatted_text, parse_mode=parse_mode, reply_markup=reply_markup)
    except Exception as e:
        err_str = str(e).lower()
        if any(term in err_str for term in ["wrong http url", "invalid url", "button url", "reply_markup", "bad request: inline keyboard"]):
            logger.warning("Keyboard URL error caught in safe_send_message: %s. Retrying without broken reply_markup.", e)
            try:
                return await bot.send_message(chat_id=chat_id, text=formatted_text, parse_mode=parse_mode)
            except Exception:
                pass

        if any(term in err_str for term in ["custom_emoji", "entity", "can't parse entities", "parse"]):
            clean_text = re.sub(r'</?tg-emoji[^>]*>', '', formatted_text)
            try:
                return await bot.send_message(chat_id=chat_id, text=clean_text, parse_mode=parse_mode, reply_markup=reply_markup)
            except Exception:
                plain_text = re.sub(r'<[^>]+>', '', clean_text)
                try:
                    return await bot.send_message(chat_id=chat_id, text=plain_text, parse_mode=parse_mode, reply_markup=reply_markup)
                except Exception:
                    return await bot.send_message(chat_id=chat_id, text=plain_text)
        raise


async def safe_edit_message(message, text: str, parse_mode=ParseMode.HTML, reply_markup=None, premium_emojis: dict = None):
    """
    Edits message safely with automatic premium emoji transformation.
    """
    formatted_text = text
    if parse_mode == ParseMode.HTML and text:
        formatted_text = apply_premium_emojis(text, premium_emojis or _ACTIVE_BOT_DATA.get("premium_emojis") or (db.get_cached_emojis() if hasattr(db, "get_cached_emojis") else {}))

    try:
        return await message.edit_text(text=formatted_text, parse_mode=parse_mode, reply_markup=reply_markup)
    except Exception as e:
        err_str = str(e).lower()
        if any(term in err_str for term in ["wrong http url", "invalid url", "button url", "reply_markup", "bad request: inline keyboard"]):
            logger.warning("Keyboard URL error caught in safe_edit_message: %s. Retrying without broken reply_markup.", e)
            try:
                return await message.edit_text(text=formatted_text, parse_mode=parse_mode)
            except Exception:
                pass

        if any(term in err_str for term in ["custom_emoji", "entity", "can't parse entities", "parse"]):
            clean_text = re.sub(r'</?tg-emoji[^>]*>', '', formatted_text)
            try:
                return await message.edit_text(text=clean_text, parse_mode=parse_mode, reply_markup=reply_markup)
            except Exception:
                plain_text = re.sub(r'<[^>]+>', '', clean_text)
                try:
                    return await message.edit_text(text=plain_text, parse_mode=parse_mode, reply_markup=reply_markup)
                except Exception:
                    return await message.edit_text(text=plain_text)
        raise


async def safe_reply_message(message: Message, text: str, reply_markup=None, premium_emojis: dict = None):
    """Replies safely to an incoming update message with automatic premium emojis."""
    if not message:
        return None
    bot = message.get_bot()
    return await safe_send_message(bot, chat_id=message.chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=reply_markup, premium_emojis=premium_emojis)


# ==========================================
# DATA LOADING & PERSISTENCE
# ==========================================

def is_help_support_btn(btn: dict) -> bool:
    if not isinstance(btn, dict):
        return False
    b_txt = str(btn.get("text", "")).lower()
    b_url = str(btn.get("url", "")).lower()
    b_cb = str(btn.get("callback_data", "")).lower()
    if "help" in b_txt and "support" in b_txt:
        return True
    if "earnwithdurov" in b_url or "earnwithdurov" in b_cb or "earnwithdurov" in b_txt:
        return True
    if "durovkingforreason" in b_url or "durovkingforreason" in b_cb or "durovkingforreason" in b_txt:
        return True
    if b_txt.strip() in ["🏅 help & support", "help & support", "help and support", "help", "support"]:
        return True
    return False


async def load_all_bot_data() -> dict:
    global _ACTIVE_BOT_DATA
    await db.connect()

    cfg = await db.get_bot_config() or {}
    channels = await db.get_channels() or []

    # Ensure VIP channel is ALWAYS registered as primary target #1
    vip_chat_id = getattr(config, "VIP_CHAT_ID", -1004328872484)
    vip_link = getattr(config, "VIP_CHANNEL_LINK", "https://t.me/+R35uS2XD085iNzk1")
    vip_title = getattr(config, "VIP_CHANNEL_TITLE", "• 👑 𝗡𝗨𝗠𝗕𝗘𝗥 𝗦𝗛𝗢𝗧 𝗣𝗥𝗘𝗗𝗜𝗖𝗧𝗜𝗢𝗡 𝗩𝗜𝗣 ❤️")
    vip_exists = False
    for c in channels:
        if str(c.get("id")) == str(vip_chat_id):
            vip_exists = True
            c["link"] = vip_link
            c["title"] = vip_title
            break
    if not vip_exists:
        channels.insert(0, {
            "id": vip_chat_id,
            "title": vip_title,
            "type": "private",
            "link": vip_link
        })
        asyncio.create_task(db.save_channels(channels))
    auto_dm = await db.get_auto_dm_messages() or []
    auto_leave = (await db.get_auto_leave_messages()) if hasattr(db, "get_auto_leave_messages") else []
    buttons = await db.get_custom_buttons() or []
    emojis = await db.get_premium_emojis() or {}
    stickers = (await db.get_wingo_stickers()) if hasattr(db, "get_wingo_stickers") else {}

    access_admins = list(config.ADMINS)
    access_sub_admins = {}
    access_file = config.ACCESS_FILE
    if os.path.exists(access_file):
        try:
            with open(access_file, "r", encoding="utf-8") as f:
                acc_data = json.load(f)
                if "admins" in acc_data and acc_data["admins"]:
                    access_admins = acc_data["admins"]
                if "sub_admins" in acc_data:
                    access_sub_admins = acc_data["sub_admins"]
        except Exception as e:
            logger.error("access.json read error: %s", e)

    data_file = config.DATA_FILE
    if os.path.exists(data_file):
        try:
            with open(data_file, "r", encoding="utf-8") as f:
                file_data = json.load(f)
                if not channels and "channels" in file_data:
                    channels = file_data["channels"]
                if not auto_dm and "auto_dm_messages" in file_data:
                    auto_dm = file_data["auto_dm_messages"]
                if not auto_leave and "auto_leave_messages" in file_data:
                    auto_leave = file_data["auto_leave_messages"]
                if not buttons and "custom_buttons" in file_data:
                    buttons = file_data["custom_buttons"]
                if not emojis and "premium_emojis" in file_data:
                    emojis = file_data["premium_emojis"]
                if not stickers and "wingo_stickers" in file_data:
                    stickers = file_data["wingo_stickers"]
        except Exception as e:
            logger.error("Local JSON fallback read error: %s", e)

    if not buttons and hasattr(config, "DEFAULT_CUSTOM_BUTTONS") and config.DEFAULT_CUSTOM_BUTTONS:
        buttons = list(config.DEFAULT_CUSTOM_BUTTONS)

    raw_admins = cfg.get("admins", config.ADMINS) + access_admins
    merged_admins = list(set([str(a) for a in raw_admins if a]))
    merged_sub_admins = {**access_sub_admins, **cfg.get("sub_admins", {})}

    merged_stickers = {**getattr(config, "DEFAULT_WINGO_STICKERS", {}), **stickers}

    sanitized_buttons = []
    for btn in (buttons or []):
        if isinstance(btn, dict) and btn.get("text"):
            if is_help_support_btn(btn):
                continue
            b_type = btn.get("type", "url")
            b_url = btn.get("url")
            b_cb = btn.get("callback_data")
            if b_type == "url":
                if not b_url or not is_valid_telegram_url(str(b_url)):
                    fixed_url = None
                    for source in [b_cb, btn.get("text", "")]:
                        if source:
                            for word in str(source).split():
                                if ("http://" in word or "https://" in word or "t.me/" in word) and "." in word:
                                    candidate = word if word.startswith("http") else "https://" + word
                                    if is_valid_telegram_url(candidate):
                                        fixed_url = candidate
                                        break
                            if fixed_url:
                                break
                    if fixed_url:
                        btn["url"] = fixed_url
                        btn["text"] = btn["text"].replace(fixed_url, "").strip() or "Button"
                    else:
                        btn["type"] = "callback"
                        btn["url"] = None
                        btn["callback_data"] = b_cb or "custom_action"
            sanitized_buttons.append(btn)

    raw
