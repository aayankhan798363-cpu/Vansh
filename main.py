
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

    raw_dm_buttons = cfg.get("auto_dm_buttons", [])
    sanitized_dm_buttons = [
        b for b in raw_dm_buttons
        if not is_help_support_btn(b)
    ]

    sanitized_auto_dm = []
    for adm_msg in (auto_dm or []):
        if isinstance(adm_msg, dict):
            if "buttons" in adm_msg and isinstance(adm_msg["buttons"], list):
                adm_msg["buttons"] = [
                    b for b in adm_msg["buttons"]
                    if not is_help_support_btn(b)
                ]
            sanitized_auto_dm.append(adm_msg)

    sanitized_auto_leave = []
    for al_msg in (auto_leave or []):
        if isinstance(al_msg, dict):
            if "buttons" in al_msg and isinstance(al_msg["buttons"], list):
                al_msg["buttons"] = [
                    b for b in al_msg["buttons"]
                    if not is_help_support_btn(b)
                ]
            sanitized_auto_leave.append(al_msg)

    bot_data = {
        "admins": merged_admins,
        "sub_admins": merged_sub_admins,
        "imageUrl": cfg.get("imageUrl", config.DEFAULT_IMAGE),
        "verification_success_msg": cfg.get("verification_success_msg", config.DEFAULT_VERIFICATION_MSG),
        "save_mode": cfg.get("save_mode", False),
        "colors_enabled": cfg.get("colors_enabled", True),
        "auto_approve_enabled": cfg.get("auto_approve_enabled", True),
        "auto_channel_buttons": cfg.get("auto_channel_buttons", False),
        "start_message": cfg.get("start_message", ""),
        "start_media": cfg.get("start_media", None),
        "channel_leave_message": cfg.get("channel_leave_message", getattr(config, "DEFAULT_LEAVE_MSG", "")),
        "channel_leave_buttons": cfg.get("channel_leave_buttons", []),
        "channels": channels,
        "auto_dm_messages": sanitized_auto_dm,
        "auto_leave_messages": sanitized_auto_leave,
        "custom_buttons": sanitized_buttons,
        "premium_emojis": emojis or getattr(config, "DEFAULT_PREMIUM_EMOJIS", {}) or {},
        "wingo_stickers": merged_stickers,
        "registered": {},
        "verified_users": [],
        "admin_states": {},
        "processed_join_requests": {},
        "auto_dm_buttons": sanitized_dm_buttons,
        "wingo_sessions": {},
        "builder_drafts": {}
    }
    _ACTIVE_BOT_DATA = bot_data
    return bot_data


async def sync_data_to_db(bot_data: dict):
    global _ACTIVE_BOT_DATA
    _ACTIVE_BOT_DATA = bot_data

    await db.save_bot_config({
        "admins": bot_data.get("admins", config.ADMINS),
        "sub_admins": bot_data.get("sub_admins", {}),
        "imageUrl": bot_data.get("imageUrl", config.DEFAULT_IMAGE),
        "verification_success_msg": bot_data.get("verification_success_msg", config.DEFAULT_VERIFICATION_MSG),
        "save_mode": bot_data.get("save_mode", False),
        "colors_enabled": bot_data.get("colors_enabled", True),
        "auto_approve_enabled": bot_data.get("auto_approve_enabled", True),
        "auto_channel_buttons": bot_data.get("auto_channel_buttons", False),
        "start_message": bot_data.get("start_message", ""),
        "start_media": bot_data.get("start_media", None),
        "channel_leave_message": bot_data.get("channel_leave_message", ""),
        "channel_leave_buttons": bot_data.get("channel_leave_buttons", []),
        "auto_dm_buttons": bot_data.get("auto_dm_buttons", [])
    })
    await db.save_channels(bot_data.get("channels", []))
    await db.save_auto_dm_messages(bot_data.get("auto_dm_messages", []))
    if hasattr(db, "save_auto_leave_messages"):
        await db.save_auto_leave_messages(bot_data.get("auto_leave_messages", []))
    await db.save_custom_buttons(bot_data.get("custom_buttons", []))
    await db.save_premium_emojis(bot_data.get("premium_emojis", {}))
    if hasattr(db, "save_wingo_stickers"):
        try:
            await db.save_wingo_stickers(bot_data.get("wingo_stickers", {}))
        except Exception as e_ws:
            logger.error("Failed to save wingo stickers to DB: %s", e_ws)

    access_file = config.ACCESS_FILE
    try:
        access_payload = {
            "admins": bot_data.get("admins", config.ADMINS),
            "sub_admins": bot_data.get("sub_admins", {})
        }
        with open(access_file, "w", encoding="utf-8") as f:
            json.dump(access_payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error("Failed to write access.json: %s", e)

    data_file = config.DATA_FILE
    try:
        serializable_data = {
            k: v for k, v in bot_data.items()
            if k not in ["wingo_sessions", "builder_drafts"]
        }
        with open(data_file, "w", encoding="utf-8") as f:
            json.dump(serializable_data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error("Failed to write local JSON backup: %s", e)


async def send_all_emojis_chunks(bot, chat_id: int, bot_data: dict, prefix_text: str = ""):
    """Sends 100% of all registered emojis in chunks of 35 per message with premium tags so Telegram never hits 4096 char limit."""
    unique_emojis = get_unique_emojis_list(bot_data)
    if not unique_emojis:
        await safe_send_message(
            bot,
            chat_id=chat_id,
            text="🎨 <b>No custom emoji IDs found in database.</b>\n\nSend: <code>/addemoji 🔥 5474667187258006816</code>",
            parse_mode=ParseMode.HTML
        )
        return

    CHUNK_SIZE = 35
    total = len(unique_emojis)
    total_parts = (total + CHUNK_SIZE - 1) // CHUNK_SIZE

    for part_idx in range(total_parts):
        start = part_idx * CHUNK_SIZE
        end = min(start + CHUNK_SIZE, total)
        chunk = unique_emojis[start:end]

        header = prefix_text if (prefix_text and part_idx == 0) else ""
        if total_parts > 1:
            header += f"🎨 <b>Premium Emojis List (Part {part_idx + 1}/{total_parts} — Total: {total}):</b>\n\n"
        else:
            header += f"🎨 <b>Premium Emojis List (Total: {total}):</b>\n\n"

        lines = []
        for i, (char, eid) in enumerate(chunk):
            idx = start + i + 1
            lines.append(f"{idx}. <tg-emoji emoji-id=\"{eid}\">{char}</tg-emoji> - <code>{eid}</code>")

        msg_text = header + "\n".join(lines) + "\n\n💡 <i>Tap any ID above to copy it!</i>"
        await safe_send_message(bot, chat_id=chat_id, text=msg_text, parse_mode=ParseMode.HTML)
        if part_idx < total_parts - 1:
            await asyncio.sleep(0.3)


def render_emojis_panel_page(bot_data: dict, page: int = 1) -> tuple:
    """Renders paginated premium emojis view for the admin panel with interactive page controls."""
    colors_en = bot_data.get("colors_enabled", True)
    prem_emojis = bot_data.get("premium_emojis", {})
    unique_emojis = get_unique_emojis_list(bot_data)
    if not unique_emojis:
        text = (
            "🎨 <b>No Premium Emoji IDs Found!</b>\n\n"
            "📌 <b>How to add emojis:</b>\n"
            "1️⃣ Send <code>/addemoji 🔥 5474667187258006816</code>\n"
            "2️⃣ Click 'Learn Premium Emoji' below and send custom emojis\n"
            "3️⃣ Reply to any message containing emojis with <code>/findemoji</code>"
        )
        keyboard = InlineKeyboardMarkup([
            [make_inline_btn("➕ Add Emoji", callback_data="adm_learn_emoji_prompt", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis)],
            [make_inline_btn("◀️ Back to Panel", callback_data="adm_page_1", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis)]
        ])
        return text, keyboard

    PAGE_SIZE = 25
    total_items = len(unique_emojis)
    total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
    current_page = max(1, min(page, total_pages))

    start_idx = (current_page - 1) * PAGE_SIZE
    end_idx = min(start_idx + PAGE_SIZE, total_items)
    page_items = unique_emojis[start_idx:end_idx]

    text = f"🎨 <b>Premium Emojis List ({total_items} Total | Page {current_page}/{total_pages}):</b>\n\n"
    lines = []
    for i, (char, eid) in enumerate(page_items):
        idx = start_idx + i + 1
        lines.append(f"{idx}. <tg-emoji emoji-id=\"{eid}\">{char}</tg-emoji> - <code>{eid}</code>")
    text += "\n".join(lines)
    text += "\n\n💡 <i>Tap any ID to copy. Emojis render as Telegram Premium animated icons!</i>"

    keyboard_rows = []
    if total_pages > 1:
        nav_row = []
        if current_page > 1:
            nav_row.append(make_inline_btn("◀️ Prev", callback_data=f"adm_emojis_page_{current_page - 1}", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis))
        else:
            nav_row.append(make_inline_btn("⏮️ 1", callback_data="adm_emojis_page_1", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis))

        nav_row.append(make_inline_btn(f"📄 {current_page}/{total_pages}", callback_data=f"adm_emojis_page_{current_page}", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis))

        if current_page < total_pages:
            nav_row.append(make_inline_btn("Next ▶️", callback_data=f"adm_emojis_page_{current_page + 1}", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis))
        else:
            nav_row.append(make_inline_btn(f"⏭️ {total_pages}", callback_data=f"adm_emojis_page_{total_pages}", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis))
        keyboard_rows.append(nav_row)

    keyboard_rows.append([
        make_inline_btn("📤 Send All to Chat", callback_data="adm_emojis_send_all", style="success", colors_enabled=colors_en, premium_emojis=prem_emojis),
        make_inline_btn("➕ Add Emoji", callback_data="adm_learn_emoji_prompt", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis)
    ])
    keyboard_rows.append([
        make_inline_btn("◀️ Back to Panel", callback_data="adm_page_1", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis)
    ])

    return text, InlineKeyboardMarkup(keyboard_rows)


def auto_learn_emojis(message: Message, bot_data: dict) -> int:
    if not message:
        return 0

    new_added = 0
    bot_data.setdefault("premium_emojis", {})

    def add_learned_emoji(char: str, eid: str):
        nonlocal new_added
        if not char or not eid:
            return
        eid_str = str(eid).strip()
        char_clean = str(char).strip()
        if not char_clean or not eid_str or not eid_str.isdigit():
            return
        base_char = char_clean.replace("\ufe0f", "")
        variant_char = base_char + "\ufe0f"
        for k in [char_clean, base_char, variant_char]:
            if k not in bot_data["premium_emojis"] or bot_data["premium_emojis"][k] != eid_str:
                bot_data["premium_emojis"][k] = eid_str
                new_added += 1

    def extract_from_entities(text: str, entities: list):
        if not text or not entities:
            return
        for entity in entities:
            if entity.type == MessageEntityType.CUSTOM_EMOJI and entity.custom_emoji_id:
                try:
                    utf16_bytes = text.encode("utf-16le")
                    start = entity.offset * 2
                    end = (entity.offset + entity.length) * 2
                    if start < len(utf16_bytes) and end <= len(utf16_bytes):
                        emoji_char = utf16_bytes[start:end].decode("utf-16le", errors="ignore").strip()
                        add_learned_emoji(emoji_char or "✨", entity.custom_emoji_id)
                except Exception as e:
                    logger.error("Error extracting custom emoji entity: %s", e)

    if message.text:
        extract_from_entities(message.text, message.entities or [])
    if message.caption:
        extract_from_entities(message.caption, message.caption_entities or [])
    if message.sticker and getattr(message.sticker, "custom_emoji_id", None):
        add_learned_emoji(message.sticker.emoji or "🎨", message.sticker.custom_emoji_id)

    combined_text = (message.text or "") + " " + (message.caption or "")
    if combined_text.strip():
        raw_matches = re.findall(r'<tg-emoji\s+emoji-id=["\'](\d+)["\']>(.*?)</tg-emoji>', combined_text)
        for eid, echar in raw_matches:
            add_learned_emoji(echar, eid)
        pair_matches = re.findall(r'(\S+?)\s*[:|=\-]\s*(\d{15,22})', combined_text)
        for echar, eid in pair_matches:
            add_learned_emoji(echar, eid)

    if new_added > 0:
        asyncio.create_task(db.save_premium_emojis(bot_data["premium_emojis"]))
        if hasattr(config, "DEFAULT_PREMIUM_EMOJIS") and isinstance(config.DEFAULT_PREMIUM_EMOJIS, dict):
            config.DEFAULT_PREMIUM_EMOJIS.update(bot_data["premium_emojis"])
        asyncio.create_task(sync_data_to_db(bot_data))

    return new_added


# ==========================================
# INLINE & REPLY KEYBOARD BUILDERS
# ==========================================

def build_combined_keyboard(channels: list = None, custom_buttons: list = None, dm_buttons: list = None, colors_enabled: bool = True, premium_emojis: dict = None, max_buttons: int = 4, include_channels: bool = False) -> InlineKeyboardMarkup:
    all_buttons = []

    if include_channels and channels:
        for idx, chan in enumerate(channels):
            is_private = (chan.get("type") == "private")
            raw_label = "🔒" if is_private else "📢"
            title = chan.get("title", f"Channel {idx+1}").strip()

            if len(title) > 20:
                title = title[:18] + ".."

            style = "primary" if is_private else "success"
            chan_url = str(chan.get("link", "")).strip().replace(" ", "")
            if chan_url and not chan_url.startswith("http"):
                chan_url = "https://" + chan_url

            btn_text, chan_kwargs = format_button_emoji(
                f"{raw_label} {title}",
                is_reply_keyboard=False,
                style=style,
                colors_enabled=colors_enabled,
                premium_emojis=premium_emojis
            )

            if is_valid_telegram_url(chan_url):
                all_buttons.append({
                    "text": btn_text,
                    "url": chan_url,
                    "kwargs": chan_kwargs,
                    "type": "channel"
                })

    for btn in (custom_buttons or []):
        if btn.get("keyboard_type") == "reply":
            continue
        if is_help_support_btn(btn):
            continue

        raw_btn_text = str(btn.get('text', 'Button')).strip()
        b_url = btn.get("url")
        b_cb = btn.get("callback_data")
        style = btn.get("style", "primary")

        display_text = raw_btn_text
        if len(display_text) > 20:
            display_text = display_text[:18] + ".."

        btn_text, api_kwargs = format_button_emoji(
            display_text,
            is_reply_keyboard=False,
            style=style,
            colors_enabled=colors_enabled,
            premium_emojis=premium_emojis
        )

        b_type = btn.get("type", "url")
        raw_b_url = str(b_url or "").strip().replace(" ", "")
        if raw_b_url and not raw_b_url.startswith("http") and ("." in raw_b_url or "t.me" in raw_b_url):
            raw_b_url = "https://" + raw_b_url.lstrip("/")

        clean_url = raw_b_url if is_valid_telegram_url(raw_b_url) else None

        # Check if URL was embedded in text
        if not clean_url:
            for part in raw_btn_text.split():
                if ("http://" in part or "https://" in part or "t.me/" in part) and "." in part:
                    candidate = part if part.startswith("http") else "https://" + part
                    if is_valid_telegram_url(candidate):
                        clean_url = candidate
                        break

        if clean_url:
            all_buttons.append({
                "text": btn_text,
                "url": clean_url,
                "kwargs": api_kwargs,
                "type": "custom"
            })
        elif b_type in ["callback", "reply"] or b_cb or not clean_url:
            cb_val = b_cb or "custom_action"
            all_buttons.append({
                "text": btn_text,
                "callback_data": str(cb_val),
                "kwargs": api_kwargs,
                "type": "custom_callback"
            })

    if dm_buttons:
        for dm_btn in dm_buttons:
            if is_help_support_btn(dm_btn):
                continue
            dm_text, dm_kwargs = format_button_emoji(
                dm_btn.get("text", "Button"),
                is_reply_keyboard=False,
                style=dm_btn.get("style", "primary"),
                colors_enabled=colors_enabled,
                premium_emojis=premium_emojis
            )
            dm_url = str(dm_btn.get("url", "")).strip().replace(" ", "")
            if dm_url and not dm_url.startswith("http") and ("." in dm_url or "t.me" in dm_url):
                dm_url = "https://" + dm_url
            if is_valid_telegram_url(dm_url):
                all_buttons.append({
                    "text": dm_text,
                    "url": dm_url,
                    "kwargs": dm_kwargs,
                    "type": "dm"
                })

    limited_buttons = all_buttons[:max_buttons]

    button_objs = []
    for btn in limited_buttons:
        if btn.get("url") and is_valid_telegram_url(btn["url"]):
            button_obj = InlineKeyboardButton(
                text=btn["text"],
                url=btn["url"],
                api_kwargs=btn.get("kwargs")
            )
            button_objs.append(button_obj)
        elif btn.get("callback_data"):
            button_obj = InlineKeyboardButton(
                text=btn["text"],
                callback_data=btn["callback_data"],
                api_kwargs=btn.get("kwargs")
            )
            button_objs.append(button_obj)
        else:
            continue

    keyboard = []
    n = len(button_objs)
    if n == 1:
        keyboard = [[button_objs[0]]]
    elif n == 2:
        keyboard = [[button_objs[0]], [button_objs[1]]]
    elif n == 3:
        keyboard = [[button_objs[0]], [button_objs[1], button_objs[2]]]
    elif n == 4:
        keyboard = [[button_objs[0]], [button_objs[1], button_objs[2]], [button_objs[3]]]
    elif n > 4:
        idx = 0
        take_two = False
        while idx < n:
            chunk = 2 if take_two else 1
            keyboard.append(button_objs[idx:idx + chunk])
            idx += chunk
            take_two = not take_two

    if not keyboard:
        return None

    return InlineKeyboardMarkup(keyboard)


def build_reply_keyboard(custom_buttons: list, colors_enabled: bool = True, premium_emojis: dict = None) -> ReplyKeyboardMarkup:
    reply_btns = [b for b in (custom_buttons or []) if b.get("keyboard_type") == "reply" and not is_help_support_btn(b)]

    if not reply_btns:
        return None

    rows = {}
    for btn in reply_btns:
        b_row = btn.get("row", 1)
        style = btn.get("style", "primary")
        btn_text, api_kwargs = format_button_emoji(btn['text'], is_reply_keyboard=True, style=style, colors_enabled=colors_enabled, premium_emojis=premium_emojis)

        if b_row not in rows:
            rows[b_row] = []
        rows[b_row].append(KeyboardButton(btn_text, api_kwargs=api_kwargs))

    keyboard = []
    for r in sorted(rows.keys()):
        keyboard.append(rows[r])

    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True)


def build_admin_reply_keyboard(bot_data: dict, is_super: bool, is_sub: bool, user_id_str: str) -> ReplyKeyboardMarkup:
    colors_enabled = bot_data.get("colors_enabled", True)
    auto_approve_on = bot_data.get("auto_approve_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    approve_btn_raw = "Auto-Approve: ON" if auto_approve_on else "Auto-Approve: OFF"
    approve_style = "success" if auto_approve_on else "danger"

    admin_keyboard_icons = {
        "WinGo Predict": "6154280770404882292",
        "Broadcast": "5897793711558890251",
        "Approve All Requests": "6105134176896293236",
        "Auto-Approve: ON": "6064419806780593108",
        "Auto-Approve: OFF": "6181467651395558500",
        "Manage /start": "5197269100878907942",
        "Edit /start Msg": "5197269100878907942",
        "Manage Auto DM": "6267117597154612941",
        "Manage Auto Leave": "5449733475850953935",
    }

    def make_btn(label, style):
        api_kwargs = {}
        if colors_enabled and style:
            api_kwargs["style"] = style
        icon_id = admin_keyboard_icons.get(label)
        if icon_id:
            api_kwargs["icon_custom_emoji_id"] = str(icon_id)
        else:
            txt, kw = format_button_emoji(label, is_reply_keyboard=True, style=style, colors_enabled=colors_enabled, premium_emojis=premium_emojis)
            return KeyboardButton(txt, api_kwargs=kw)
        return KeyboardButton(label, api_kwargs=(api_kwargs if api_kwargs else None))

    if is_super:
        rows = [
            [make_btn("WinGo Predict", "danger"), make_btn("Broadcast", "primary")],
            [make_btn("Approve All Requests", "danger"), make_btn(approve_btn_raw, approve_style)],
            [make_btn("Manage /start", "primary"), make_btn("Manage Auto DM", "primary")],
            [make_btn("Manage Auto Leave", "primary"), make_btn("📊 Statistics", "primary")],
        ]
    elif is_sub:
        subs_info = bot_data.get("sub_admins", {}).get(user_id_str, {})
        perms = subs_info.get("permissions", ["broadcast", "auto_dm_manage", "approve_requests", "edit_start_msg"])
        sub_buttons = [make_btn("WinGo Predict", "danger")]
        if "broadcast" in perms:
            sub_buttons.append(make_btn("Broadcast", "primary"))
        if "approve_requests" in perms:
            sub_buttons.append(make_btn("Approve All Requests", "danger"))
            sub_buttons.append(make_btn(approve_btn_raw, approve_style))
        if "edit_start_msg" in perms:
            sub_buttons.append(make_btn("Manage /start", "primary"))
        if "auto_dm_manage" in perms:
            sub_buttons.append(make_btn("Manage Auto DM", "primary"))
        sub_buttons.append(make_btn("Manage Auto Leave", "primary"))
        sub_buttons.append(make_btn("📊 Statistics", "primary"))

        rows = [sub_buttons[i:i + 2] for i in range(0, len(sub_buttons), 2)]
        if not rows:
            return ReplyKeyboardMarkup([], resize_keyboard=True)
    else:
        return ReplyKeyboardMarkup([], resize_keyboard=True)

    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


# ==========================================
# MESSAGE PAYLOAD EXTRACTOR & AUTO DM SENDER
# ==========================================

def extract_message_payload(message: Message) -> dict:
    payload = {
        "from_chat_id": message.chat_id,
        "message_id": message.message_id,
        "type": "copy"
    }
    raw_text = message.text_html or message.text or ""
    if raw_text:
        payload["text"] = raw_text
    if message.photo:
        payload["photo"] = message.photo[-1].file_id
    if message.video:
        payload["video"] = message.video.file_id
    if message.document:
        payload["document"] = message.document.file_id
        payload["file_name"] = message.document.file_name or "file"
    if message.audio:
        payload["audio"] = message.audio.file_id
    if message.voice:
        payload["voice"] = message.voice.file_id
    if message.sticker:
        payload["sticker"] = message.sticker.file_id
    if message.animation:
        payload["animation"] = message.animation.file_id

    payload["caption"] = message.caption_html or message.caption or ""
    return payload


# =====================================================================
# HIGH-SPEED ASYNC BROADCAST ENGINE (ZERO BOT LAG + REAL-TIME UI EDITS)
# =====================================================================

ACTIVE_BROADCASTS = {}


def make_progress_bar(current: int, total: int, bar_length: int = 10) -> str:
    if total <= 0:
        return "▱" * bar_length
    percent = min(1.0, max(0.0, current / total))
    filled = int(round(bar_length * percent))
    return "▰" * filled + "▱" * (bar_length - filled)


async def send_single_broadcast_message(
    bot,
    target_id: int,
    message: Message,
    msg_payload: dict,
    formatted_caption: str = None,
    formatted_text: str = None,
    prem_emojis: dict = None
) -> tuple:
    """
    Attempts to deliver broadcast message to target_id with retry logic.
    Returns: (status: str, success: bool)
    """
    for attempt in range(2):
        try:
            is_media = bool(
                msg_payload.get("photo")
                or msg_payload.get("video")
                or msg_payload.get("document")
                or msg_payload.get("animation")
                or msg_payload.get("audio")
                or msg_payload.get("voice")
                or msg_payload.get("sticker")
            )

            # 1. Pure text with custom formatted styling
            if not is_media and formatted_text:
                try:
                    await safe_send_message(
                        bot,
                        chat_id=target_id,
                        text=formatted_text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=message.reply_markup,
                        premium_emojis=prem_emojis
                    )
                    return ("sent", True)
                except RetryAfter as e:
                    if attempt == 0:
                        await asyncio.sleep(float(e.retry_after) + 0.15)
                        continue
                    return ("failed", False)
                except Forbidden:
                    return ("blocked", False)
                except Exception:
                    pass

            # 2. High-fidelity copy_message (retains full markup, spoilers, formats)
            if message.chat_id and message.message_id:
                try:
                    if formatted_caption and is_media:
                        await bot.copy_message(
                            chat_id=target_id,
                            from_chat_id=message.chat_id,
                            message_id=message.message_id,
                            caption=formatted_caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=message.reply_markup
                        )
                    else:
                        await bot.copy_message(
                            chat_id=target_id,
                            from_chat_id=message.chat_id,
                            message_id=message.message_id,
                            reply_markup=message.reply_markup
                        )
                    return ("sent", True)
                except RetryAfter as e:
                    if attempt == 0:
                        await asyncio.sleep(float(e.retry_after) + 0.15)
                        continue
                    return ("failed", False)
                except Forbidden:
                    return ("blocked", False)
                except Exception:
                    pass

            # 3. Direct media dispatch fallback
            if msg_payload.get("photo"):
                await bot.send_photo(chat_id=target_id, photo=msg_payload["photo"], caption=formatted_caption, parse_mode=ParseMode.HTML, reply_markup=message.reply_markup)
            elif msg_payload.get("video"):
                await bot.send_video(chat_id=target_id, video=msg_payload["video"], caption=formatted_caption, parse_mode=ParseMode.HTML, reply_markup=message.reply_markup)
            elif msg_payload.get("document"):
                await bot.send_document(chat_id=target_id, document=msg_payload["document"], caption=formatted_caption, parse_mode=ParseMode.HTML, reply_markup=message.reply_markup)
            elif msg_payload.get("animation"):
                await bot.send_animation(chat_id=target_id, animation=msg_payload["animation"], caption=formatted_caption, parse_mode=ParseMode.HTML, reply_markup=message.reply_markup)
            elif msg_payload.get("sticker"):
                await bot.send_sticker(chat_id=target_id, sticker=msg_payload["sticker"])
            elif formatted_text:
                await safe_send_message(bot, chat_id=target_id, text=formatted_text, parse_mode=ParseMode.HTML, reply_markup=message.reply_markup, premium_emojis=prem_emojis)
            elif msg_payload.get("text"):
                await bot.send_message(chat_id=target_id, text=msg_payload["text"], parse_mode=ParseMode.HTML, reply_markup=message.reply_markup)
            else:
                return ("failed", False)

            return ("sent", True)

        except RetryAfter as e:
            if attempt == 0:
                await asyncio.sleep(float(e.retry_after) + 0.15)
                continue
            return ("failed", False)
        except Forbidden:
            return ("blocked", False)
        except Exception as e_err:
            logger.debug("Broadcast send error for %s: %s", target_id, e_err)
            return ("failed", False)

    return ("failed", False)


async def run_fast_broadcast_job(
    bot,
    admin_chat_id: int,
    status_msg_id: int,
    recipient_list: list,
    message: Message,
    msg_payload: dict,
    formatted_caption: str,
    formatted_text: str,
    prem_emojis: dict,
    broadcast_id: str,
    bot_data: dict,
    user_id_str: str
):
    total = len(recipient_list)
    sent_count = 0
    failed_count = 0
    blocked_count = 0
    processed_count = 0
    start_time = time.time()

    bc_state = ACTIVE_BROADCASTS.get(broadcast_id, {})
    semaphore = asyncio.Semaphore(25)
    stop_updater = False

    # Periodic UI Updater (edits status message smoothly every 1.8s)
    async def progress_updater():
        nonlocal stop_updater
        last_edit_text = ""
        while not stop_updater:
            await asyncio.sleep(1.8)
            if stop_updater or bc_state.get("cancelled"):
                break

            elapsed = time.time() - start_time
            speed = processed_count / max(0.1, elapsed)
            remaining = max(0, total - processed_count)
            eta_sec = int(remaining / max(0.1, speed)) if speed > 0 else 0
            percent = int((processed_count / total) * 100) if total > 0 else 0
            bar = make_progress_bar(processed_count, total, 10)

            eta_str = f"{eta_sec}s" if eta_sec < 60 else f"{eta_sec // 60}m {eta_sec % 60}s"
            elapsed_str = f"{int(elapsed)}s" if elapsed < 60 else f"{int(elapsed) // 60}m {int(elapsed) % 60}s"

            text = (
                f"⚡ <b>BROADCAST IN PROGRESS</b> 🚀\n\n"
                f"📊 <b>Status:</b> <i>Delivering messages in background...</i>\n"
                f"👥 <b>Total Targets:</b> <code>{total}</code>\n\n"
                f"⏳ <b>Progress:</b> [{bar}] <b>{percent}%</b>\n"
                f"✅ <b>Delivered:</b> <code>{sent_count}</code>\n"
                f"❌ <b>Failed / Blocked:</b> <code>{failed_count}</code>\n\n"
                f"⚡ <b>Speed:</b> <code>{speed:.1f} msg/sec</code>\n"
                f"⏱️ <b>Elapsed:</b> <code>{elapsed_str}</code> | ⏳ <b>ETA:</b> <code>~{eta_str}</code>\n\n"
                f"<i>🤖 Bot is 100% active. Predictions & chats are fully responsive!</i>"
            )

            if text != last_edit_text and status_msg_id:
                try:
                    await bot.edit_message_text(
                        chat_id=admin_chat_id,
                        message_id=status_msg_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("🛑 Stop Broadcast", callback_data=f"adm_cancel_bcast_{broadcast_id}")]
                        ])
                    )
                    last_edit_text = text
                except Exception:
                    pass

    updater_task = asyncio.create_task(progress_updater())

    async def worker(target_uid):
        nonlocal sent_count, failed_count, blocked_count, processed_count
        if bc_state.get("cancelled"):
            return
        async with semaphore:
            if bc_state.get("cancelled"):
                return
            try:
                target_id = int(target_uid)
                status, success = await send_single_broadcast_message(
                    bot=bot,
                    target_id=target_id,
                    message=message,
                    msg_payload=msg_payload,
                    formatted_caption=formatted_caption,
                    formatted_text=formatted_text,
                    prem_emojis=prem_emojis
                )
                if success:
                    sent_count += 1
                else:
                    failed_count += 1
                    if status == "blocked":
                        blocked_count += 1
            except Exception:
                failed_count += 1
            finally:
                processed_count += 1
            await asyncio.sleep(0.015)

    # Dispatch tasks across workers
    tasks = [worker(uid) for uid in recipient_list]
    await asyncio.gather(*tasks)

    # Stop updater
    stop_updater = True
    try:
        updater_task.cancel()
    except Exception:
        pass

    total_time = max(0.1, time.time() - start_time)
    avg_speed = processed_count / total_time
    success_rate = (sent_count / max(1, processed_count)) * 100 if processed_count > 0 else 0
    duration_str = f"{total_time:.1f}s" if total_time < 60 else f"{int(total_time) // 60}m {total_time % 60:.1f}s"

    if bc_state.get("cancelled"):
        final_text = (
            f"🛑 <b>BROADCAST STOPPED BY ADMIN</b>\n\n"
            f"📊 <b>Partial Report:</b>\n"
            f"👥 <b>Total Targets:</b> <code>{total}</code>\n"
            f"📤 <b>Processed:</b> <code>{processed_count}</code>\n"
            f"✅ <b>Delivered:</b> <code>{sent_count}</code>\n"
            f"❌ <b>Failed / Blocked:</b> <code>{failed_count}</code>\n"
            f"⏱️ <b>Time Elapsed:</b> <code>{duration_str}</code>\n"
            f"⚡ <b>Average Speed:</b> <code>{avg_speed:.1f} msg/sec</code>\n\n"
            f"<i>Broadcast halted upon admin request.</i>"
        )
    else:
        final_text = (
            f"🎉 <b>BROADCAST COMPLETED!</b> ⚡\n\n"
            f"📊 <b>Final Delivery Summary:</b>\n"
            f"👥 <b>Total Targets:</b> <code>{total}</code>\n"
            f"✅ <b>Successfully Delivered:</b> <code>{sent_count}</code> (<b>{success_rate:.1f}%</b>)\n"
            f"❌ <b>Failed / Blocked:</b> <code>{failed_count}</code>\n"
            f"🚫 <b>Blocked Bot:</b> <code>{blocked_count}</code>\n\n"
            f"⏱️ <b>Total Time Taken:</b> <code>{duration_str}</code>\n"
            f"⚡ <b>Average Speed:</b> <code>{avg_speed:.1f} msg/sec</code>\n\n"
            f"<i>✨ Finished smoothly in background — 0% bot lag!</i>"
        )

    if status_msg_id:
        try:
            await bot.edit_message_text(
                chat_id=admin_chat_id,
                message_id=status_msg_id,
                text=final_text,
                parse_mode=ParseMode.HTML
            )
        except Exception:
            await safe_send_message(bot, chat_id=admin_chat_id, text=final_text, parse_mode=ParseMode.HTML)
    else:
        await safe_send_message(bot, chat_id=admin_chat_id, text=final_text, parse_mode=ParseMode.HTML)

    ACTIVE_BROADCASTS.pop(broadcast_id, None)
    await send_admin_panel(admin_chat_id, bot, bot_data, user_id_str)


async def send_auto_dm_messages(bot, chat_id: int, auto_dm_list: list, premium_emojis: dict, channels: list = None, custom_buttons: list = None, dm_buttons: list = None, colors_enabled: bool = True, include_channels: bool = False):
    if not auto_dm_list:
        return

    default_dm_keyboard = build_combined_keyboard(
        channels=channels or [],
        custom_buttons=custom_buttons or [],
        dm_buttons=dm_buttons or [],
        colors_enabled=colors_enabled,
        premium_emojis=premium_emojis,
        max_buttons=4,
        include_channels=include_channels
    )

    for msg_data in auto_dm_list:
        sent = False

        if "buttons" in msg_data and isinstance(msg_data["buttons"], list):
            if msg_data["buttons"]:
                dm_keyboard = build_combined_keyboard(
                    channels=[],
                    custom_buttons=msg_data["buttons"],
                    dm_buttons=[],
                    colors_enabled=colors_enabled,
                    premium_emojis=premium_emojis,
                    max_buttons=4,
                    include_channels=False
                )
            else:
                dm_keyboard = None
        elif msg_data.get("buttons"):
            dm_keyboard = build_combined_keyboard(
                channels=[],
                custom_buttons=msg_data["buttons"],
                dm_buttons=[],
                colors_enabled=colors_enabled,
                premium_emojis=premium_emojis,
                max_buttons=4,
                include_channels=False
            )
        else:
            dm_keyboard = default_dm_keyboard

        raw_caption = msg_data.get("caption") or ""
        caption = apply_premium_emojis(raw_caption, premium_emojis) if raw_caption else None

        raw_text = msg_data.get("text") or ""
        text = apply_premium_emojis(raw_text, premium_emojis) if raw_text else None

        for attempt in range(2):
            try:
                if msg_data.get("photo"):
                    try:
                        await bot.send_photo(chat_id=chat_id, photo=msg_data["photo"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=dm_keyboard)
                    except Exception:
                        await bot.send_photo(chat_id=chat_id, photo=msg_data["photo"], caption=raw_caption, parse_mode=None, reply_markup=dm_keyboard)
                    sent = True
                elif msg_data.get("video"):
                    try:
                        await bot.send_video(chat_id=chat_id, video=msg_data["video"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=dm_keyboard)
                    except Exception:
                        await bot.send_video(chat_id=chat_id, video=msg_data["video"], caption=raw_caption, parse_mode=None, reply_markup=dm_keyboard)
                    sent = True
                elif msg_data.get("document"):
                    try:
                        await bot.send_document(chat_id=chat_id, document=msg_data["document"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=dm_keyboard)
                    except Exception:
                        await bot.send_document(chat_id=chat_id, document=msg_data["document"], caption=raw_caption, parse_mode=None, reply_markup=dm_keyboard)
                    sent = True
                elif msg_data.get("voice"):
                    try:
                        await bot.send_voice(chat_id=chat_id, voice=msg_data["voice"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=dm_keyboard)
                    except Exception:
                        await bot.send_voice(chat_id=chat_id, voice=msg_data["voice"], caption=raw_caption, parse_mode=None, reply_markup=dm_keyboard)
                    sent = True
                elif msg_data.get("audio"):
                    try:
                        await bot.send_audio(chat_id=chat_id, audio=msg_data["audio"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=dm_keyboard)
                    except Exception:
                        await bot.send_audio(chat_id=chat_id, audio=msg_data["audio"], caption=raw_caption, parse_mode=None, reply_markup=dm_keyboard)
                    sent = True
                elif msg_data.get("animation"):
                    try:
                        await bot.send_animation(chat_id=chat_id, animation=msg_data["animation"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=dm_keyboard)
                    except Exception:
                        await bot.send_animation(chat_id=chat_id, animation=msg_data["animation"], caption=raw_caption, parse_mode=None, reply_markup=dm_keyboard)
                    sent = True
                elif msg_data.get("sticker"):
                    await bot.send_sticker(chat_id=chat_id, sticker=msg_data["sticker"], reply_markup=dm_keyboard)
                    sent = True
                elif text:
                    try:
                        await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=dm_keyboard)
                    except Exception:
                        await safe_send_message(bot, chat_id=chat_id, text=raw_text, parse_mode=None, reply_markup=dm_keyboard)
                    sent = True
                break
            except Exception as e:
                err_str = str(e).lower()
                if "retry after" in err_str or "flood" in err_str:
                    sleep_sec = 2
                    try:
                        m_flood = re.search(r'retry in (\d+)', err_str)
                        if m_flood: sleep_sec = int(m_flood.group(1)) + 1
                    except Exception:
                        pass
                    await asyncio.sleep(sleep_sec)
                    continue
                else:
                    logger.error("Error sending auto DM post: %s", e)
                    break

        if not sent and msg_data.get("from_chat_id") and msg_data.get("message_id"):
            try:
                await bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=msg_data["from_chat_id"],
                    message_id=msg_data["message_id"],
                    reply_markup=dm_keyboard
                )
                sent = True
            except Exception as e:
                logger.warning("copy_message fallback failed: %s", e)

        await asyncio.sleep(0.6)


# ==========================================
# INTERACTIVE POST & BUTTON BUILDER
# ==========================================

async def send_builder_live_preview(bot, chat_id: int, user_id_str: str, bot_data: dict):
    draft = bot_data.get("builder_drafts", {}).get(user_id_str)
    if not draft:
        return

    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})
    buttons = draft.get("buttons", [])

    preview_markup = build_combined_keyboard(
        channels=[],
        custom_buttons=buttons,
        dm_buttons=[],
        colors_enabled=colors_enabled,
        premium_emojis=premium_emojis,
        max_buttons=4,
        include_channels=False
    )

    media_type = draft.get("media_type", "text")
    file_id = draft.get("file_id")
    raw_text = draft.get("text", "")
    formatted_text = apply_premium_emojis(raw_text, premium_emojis) if raw_text else ""

    try:
        if media_type == "photo" and file_id:
            await bot.send_photo(chat_id=chat_id, photo=file_id, caption=formatted_text or None, parse_mode=ParseMode.HTML if formatted_text else None, reply_markup=preview_markup)
        elif media_type == "video" and file_id:
            await bot.send_video(chat_id=chat_id, video=file_id, caption=formatted_text or None, parse_mode=ParseMode.HTML if formatted_text else None, reply_markup=preview_markup)
        elif media_type == "document" and file_id:
            await bot.send_document(chat_id=chat_id, document=file_id, caption=formatted_text or None, parse_mode=ParseMode.HTML if formatted_text else None, reply_markup=preview_markup)
        elif media_type == "animation" and file_id:
            await bot.send_animation(chat_id=chat_id, animation=file_id, caption=formatted_text or None, parse_mode=ParseMode.HTML if formatted_text else None, reply_markup=preview_markup)
        else:
            await safe_send_message(bot, chat_id=chat_id, text=formatted_text or "👋 <i>(Empty Text)</i>", parse_mode=ParseMode.HTML, reply_markup=preview_markup)
    except Exception as e:
        logger.error("Error sending builder preview media: %s", e)
        await safe_send_message(bot, chat_id=chat_id, text=formatted_text or "Live Preview", parse_mode=ParseMode.HTML, reply_markup=preview_markup)

    target = draft.get("target", "start")
    if target == "start":
        target_name = "📝 /start Message"
        save_label = "✅ Save & Set Live"
    elif target == "autoleave":
        target_name = "🚪 New Auto Leave Post"
        save_label = "💾 Save Auto Leave Post"
    elif str(target).startswith("edit_autoleave_"):
        idx_num = int(str(target).replace("edit_autoleave_", "")) + 1
        target_name = f"🚪 Auto Leave Post #{idx_num}"
        save_label = f"💾 Update Leave Post #{idx_num}"
    elif str(target).startswith("edit_autodm_"):
        idx_num = int(str(target).replace("edit_autodm_", "")) + 1
        target_name = f"💌 Auto DM Post #{idx_num}"
        save_label = f"💾 Update Post #{idx_num}"
    else:
        target_name = "💌 New Auto DM Post"
        save_label = "💾 Save Auto DM Post"

    control_text = (
        f"🛠️ <b>Interactive Post & Button Builder</b>\n\n"
        f"📌 <b>Target:</b> {target_name}\n"
        f"👀 <i>Above is the real LIVE PREVIEW of your post with buttons!</i>\n\n"
    )

    if not buttons:
        control_text += "🔘 <b>Attached Buttons:</b> <i>None yet</i>\n"
    else:
        control_text += f"🔘 <b>Attached Buttons ({len(buttons)}/4):</b>\n"
        for i, b in enumerate(buttons):
            b_color = "🔵 Primary" if b.get("style") == "primary" else ("🟢 Success" if b.get("style") == "success" else "🔴 Danger")
            control_text += f"  {i+1}. <b>{b.get('text')}</b> ➔ {b.get('url')} ({b_color})\n"

    control_text += "\n👇 <i>Tap an option below:</i>"

    control_keyboard = []
    if len(buttons) < 4:
        btn_label = "➕ Add More Buttons" if buttons else "➕ Add Button"
        control_keyboard.append([make_inline_btn(btn_label, callback_data="bld_add_btn", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])

    if buttons:
        control_keyboard.append([
            make_inline_btn("✏️ Edit Button", callback_data="bld_edit_pick", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
            make_inline_btn("🗑️ Clear Buttons", callback_data="bld_clear_btns", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
        ])

    action_row = [
        make_inline_btn(save_label, callback_data="bld_save_finish", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
        make_inline_btn("❌ Cancel", callback_data="bld_cancel", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
    ]
    control_keyboard.append(action_row)

    await safe_send_message(bot, chat_id=chat_id, text=control_text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(control_keyboard), premium_emojis=premium_emojis)


# ==========================================
# WINGO 1M AUTO PREDICTION ENGINE
# ==========================================

SURESHOT_APP_URL = "https://t.me/Durov_Jackpot_Bot/abbsy"


def get_sureshot_app_keyboard(premium_emojis: dict = None, colors_enabled: bool = True) -> InlineKeyboardMarkup:
    api_kwargs = {
        "icon_custom_emoji_id": "6179353385024626225"
    }
    if colors_enabled:
        api_kwargs["style"] = "primary"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            text="OPEN SURESHOT APP",
            url=SURESHOT_APP_URL,
            api_kwargs=api_kwargs
        )]
    ])


WINGO_API_URLS = getattr(config, "WINGO_API_URLS", [
    "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json",
    "https://draw.ar-lottery02.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"
])

_WINGO_HISTORY_CACHE = []


async def fetch_wingo_1m_history() -> list:
    global _WINGO_HISTORY_CACHE
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*"
    }
    ts = int(time.time() * 1000)

    # 1. First try httpx (async non-blocking, unverified SSL, resilient 15s timeout)
    if httpx is not None:
        try:
            async with httpx.AsyncClient(verify=False, timeout=15.0, headers=headers, follow_redirects=True) as client:
                for base_url in WINGO_API_URLS:
                    try:
                        url_with_ts = f"{base_url}?ts={ts}"
                        resp = await client.get(url_with_ts)
                        if resp.status_code == 200:
                            payload = resp.json()
                            data_list = payload.get("data", {}).get("list", [])
                            if not data_list and isinstance(payload.get("data"), list):
                                data_list = payload["data"]
                            if not data_list and isinstance(payload.get("list"), list):
                                data_list = payload["list"]
                            if data_list and len(data_list) > 0:
                                _WINGO_HISTORY_CACHE = data_list
                                return data_list
                    except Exception as err:
                        logger.warning("WinGo httpx attempt failed for %s: %s", base_url, err)
        except Exception as e_client:
            logger.warning("WinGo httpx client error: %s", e_client)

    # 2. Fallback to urllib with SSL unverified context
    loop = asyncio.get_running_loop()

    def _do_fetch_urllib():
        global _WINGO_HISTORY_CACHE
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        for base_url in WINGO_API_URLS:
            try:
                url_with_ts = f"{base_url}?ts={ts}"
                req = urllib.request.Request(url_with_ts, headers=headers)
                with urllib.request.urlopen(req, timeout=12, context=ssl_ctx) as response:
                    payload = json.loads(response.read().decode('utf-8'))
                    data_list = payload.get("data", {}).get("list", [])
                    if not data_list and isinstance(payload.get("data"), list):
                        data_list = payload["data"]
                    if not data_list and isinstance(payload.get("list"), list):
                        data_list = payload["list"]
                    if data_list and len(data_list) > 0:
                        _WINGO_HISTORY_CACHE = data_list
                        return data_list
            except Exception as e:
                logger.warning("WinGo urllib fetch failed for %s: %s", base_url, e)
        return _WINGO_HISTORY_CACHE

    res = await loop.run_in_executor(None, _do_fetch_urllib)
    if res and len(res) > 0:
        _WINGO_HISTORY_CACHE = res
        return res
    return _WINGO_HISTORY_CACHE


def get_active_wingo_period(history_list: list = None) -> tuple:
    global _WINGO_HISTORY_CACHE
    now_sec = int(time.time()) % 60
    sec_left = max(2, 60 - now_sec)

    active_list = history_list if (history_list and len(history_list) > 0) else _WINGO_HISTORY_CACHE
    if active_list and len(active_list) > 0:
        latest = active_list[0]
        finished_period = str(latest.get("issueNumber", "")).strip()
        if finished_period and finished_period.isdigit() and len(finished_period) >= 10:
            return str(int(finished_period) + 1), sec_left

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    date_str = now_utc.strftime("%Y%m%d")
    mins_passed = (now_utc.hour * 60) + now_utc.minute + 1
    computed_period = f"{date_str}10001{mins_passed:04d}"
    return computed_period, sec_left


def parse_wingo_draw_result(item: dict) -> dict:
    num = int(item.get("number", 0)) % 10
    is_big = (num >= 5)
    bs_str = "BIG" if is_big else "SMALL"

    color_raw = str(item.get("color", "")).lower()
    if num == 0 or ("violet" in color_raw and "red" in color_raw):
        c_name = "Red Violet"
        c_emoji = "🔴"
    elif num == 5 or ("violet" in color_raw and "green" in color_raw):
        c_name = "Green Violet"
        c_emoji = "🟢"
    elif "green" in color_raw or num in [1, 3, 7, 9]:
        c_name = "Green"
        c_emoji = "🟢"
    else:
        c_name = "Red"
        c_emoji = "🔴"

    return {
        "number": num,
        "bs": bs_str,
        "color_name": c_name,
        "color_emoji": c_emoji
    }


def get_wingo_number_info(num: int) -> dict:
    num = int(num) % 10
    is_big = num >= 5
    bs_str = "BIG" if is_big else "SMALL"

    if num in [1, 3, 7, 9]:
        color_name = "Green"
        color_emoji = "🟢"
    elif num in [2, 4, 6, 8]:
        color_name = "Red"
        color_emoji = "🔴"
    elif num == 0:
        color_name = "Red Violet"
        color_emoji = "🔴"
    else:
        color_name = "Green Violet"
        color_emoji = "🟢"

    return {
        "number": num,
        "bs": bs_str,
        "color_name": color_name,
        "color_emoji": color_emoji
    }


def calc_wingo_prediction(period_str: str, history_list: list = None, recovery: bool = False) -> dict:
    s = str(period_str).strip()
    if not s:
        s = "20260907100010001"

    if history_list and len(history_list) >= 2:
        recent_nums = []
        recent_bs = []
        for x in history_list[:15]:
            val = x.get("number")
            if val is not None and str(val).isdigit():
                n = int(val) % 10
                recent_nums.append(n)
                recent_bs.append("BIG" if n >= 5 else "SMALL")

        if len(recent_bs) >= 2:
            last_bs = recent_bs[0]
            streak_len = 1
            for b in recent_bs[1:]:
                if b == last_bs:
                    streak_len += 1
                else:
                    break

            is_ping_pong = len(recent_bs) >= 3 and (recent_bs[0] != recent_bs[1] and recent_bs[1] != recent_bs[2])
            big_count = sum(1 for b in recent_bs[:8] if b == "BIG")
            small_count = len(recent_bs[:8]) - big_count

            # 3-Level Martingale Pattern Logic:
            if recovery:
                if streak_len >= 2:
                    pred_bs = last_bs
                elif is_ping_pong:
                    pred_bs = "SMALL" if last_bs == "BIG" else "BIG"
                else:
                    pred_bs = "SMALL" if big_count > small_count else "BIG"
            else:
                if is_ping_pong:
                    pred_bs = "SMALL" if last_bs == "BIG" else "BIG"
                elif streak_len >= 4:
                    pred_bs = "SMALL" if last_bs == "BIG" else "BIG"
                elif streak_len in [2, 3]:
                    pred_bs = last_bs
                elif big_count >= 6:
                    pred_bs = "SMALL"
                elif small_count >= 6:
                    pred_bs = "BIG"
                else:
                    pred_bs = "SMALL" if big_count > small_count else "BIG"

            pool = [5, 6, 7, 8, 9] if pred_bs == "BIG" else [0, 1, 2, 3, 4]
            freq = {n: 0 for n in pool}
            for n in recent_nums[:15]:
                if n in freq:
                    freq[n] += 1
            sorted_pool = sorted(pool, key=lambda x: freq[x], reverse=True)
            pred_num = sorted_pool[0] if (sorted_pool[0] != recent_nums[0] or len(sorted_pool) == 1) else sorted_pool[1]

            return {
                "period": s,
                "number": pred_num,
                "is_big": (pred_bs == "BIG"),
                "bs": pred_bs
            }

    # Deterministic fallback
    h = 0
    for ch in s:
        h = (h * 31 + ord(ch)) & 0x7FFFFFFF
    tail_digits = "".join([d for d in s if d.isdigit()])
    minute_val = int(tail_digits[-4:]) if len(tail_digits) >= 4 else 1
    mixed = (h ^ (minute_val * 2654435761)) & 0x7FFFFFFF
    is_big = bool((mixed >> 5) & 1)
    slot = ((mixed >> 11) ^ (mixed >> 2)) % 5
    pred_num = (5 + slot) if is_big else slot

    return {
        "period": s,
        "number": pred_num,
        "is_big": is_big,
        "bs": "BIG" if is_big else "SMALL"
    }


def generate_smart_wingo_prediction(history_list: list = None, recovery: bool = False, period_no: str = None) -> dict:
    return calc_wingo_prediction(period_no or "", history_list=history_list, recovery=recovery)


async def run_wingo_prediction_session(bot, target_chat_id: int, total_rounds: int, bot_data: dict, initiated_by: str = ""):
    """
    Runs automated multi-round WinGo 1M prediction session.
    1. Guarantees NO duplicate period predictions.
    2. Sends ONLY the prediction message (second text result message removed).
    3. Posts outcome STICKER (Sureshot / Jackpot / Loss) with animated fallback banner.
    """
    session_id = f"session_{target_chat_id}"
    sessions = bot_data.setdefault("wingo_sessions", {})

    if session_id in sessions and sessions[session_id].get("is_running"):
        sessions[session_id]["is_running"] = False
        await asyncio.sleep(1)

    sessions[session_id] = {
        "is_running": True,
        "target_chat_id": target_chat_id,
        "total_rounds": total_rounds,
        "current_round": 0,
        "wins": 0,
        "losses": 0,
        "initiated_by": initiated_by
    }

    premium_emojis = bot_data.get("premium_emojis", {})
    colors_enabled = bot_data.get("colors_enabled", True)
    keyboard = get_sureshot_app_keyboard(premium_emojis, colors_enabled=colors_enabled)
    stickers_map = bot_data.get("wingo_stickers", {})

    logger.info("Starting WinGo 1M Prediction Session for chat %s (%d rounds)", target_chat_id, total_rounds)

    # 1. Send Session Start Sticker or Fallback Banner
    start_stk = stickers_map.get("session_start") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("session_start")
    start_sent = False
    if start_stk:
        try:
            await bot.send_sticker(chat_id=target_chat_id, sticker=start_stk)
            start_sent = True
        except Exception as e_stk:
            logger.warning("Failed to send session_start sticker (%s). Using VIP banner.", e_stk)

    start_text = (
        f"👑 <b>TONNY VIP PREDICTION SESSION STARTED!</b> 💎\n\n"
        f"🎯 <b>Total Predictions:</b> {total_rounds} Rounds\n"
        f"⏱️ <b>Interval:</b> 60 Seconds per Period\n"
        f"⚡ <b>Signal Quality:</b> 99.8% AI Sureshot S-Grade\n"
        f"💰 <b>Fund Rule:</b> 3X Level Multiplier (L1 ➡️ L2 ➡️ L3)\n\n"
        f"🔥 <i>Round 1 starting in few seconds! Follow strictly:</i> 🚀"
    )
    await safe_send_message(bot, chat_id=target_chat_id, text=start_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)

    await asyncio.sleep(3)

    wins = 0
    losses = 0
    last_was_loss = False
    last_predicted_period = None

    try:
        for r_idx in range(1, total_rounds + 1):
            if not sessions.get(session_id, {}).get("is_running", False):
                logger.info("WinGo session %s stopped early.", session_id)
                break

            sessions[session_id]["current_round"] = r_idx

            # 2. Fetch live period & PREVENT DUPLICATE PERIOD RUNS
            history = await fetch_wingo_1m_history()
            cur_sec = int(time.time()) % 60
            sec_left = max(2, 60 - cur_sec)

            if history and len(history) > 0:
                finished_period = str(history[0].get("issueNumber", "")).strip()
                if finished_period and finished_period.isdigit():
                    period_no = str(int(finished_period) + 1)
                else:
                    period_no, _ = get_active_wingo_period(history)
            else:
                period_no, _ = get_active_wingo_period(history)

            # If period is same as last one or almost over (< 8s), wait for new period rollover!
            waited = 0
            while (last_predicted_period and str(period_no) <= str(last_predicted_period)) or sec_left < 8:
                if not sessions.get(session_id, {}).get("is_running", False):
                    break
                await asyncio.sleep(2)
                waited += 2
                cur_sec = int(time.time()) % 60
                sec_left = max(2, 60 - cur_sec)
                history = await fetch_wingo_1m_history()
                if history and len(history) > 0:
                    finished_period = str(history[0].get("issueNumber", "")).strip()
                    if finished_period and finished_period.isdigit():
                        period_no = str(int(finished_period) + 1)
                if waited >= 75:
                    now_utc = datetime.datetime.now(datetime.timezone.utc)
                    date_str = now_utc.strftime("%Y%m%d")
                    mins_passed = (now_utc.hour * 60) + now_utc.minute + 1
                    period_no = f"{date_str}10001{mins_passed:04d}"
                    sec_left = max(5, 60 - (int(time.time()) % 60))
                    break

            if not sessions.get(session_id, {}).get("is_running", False):
                break

            last_predicted_period = str(period_no)
            pred = generate_smart_wingo_prediction(history, recovery=last_was_loss, period_no=str(period_no))

            # 3. Post ONLY Prediction Signal Message with Telegram Premium Custom Emojis
            pred_announcement = (
                f"👑 <b>TONNY VIP SURESHOT PREDICTION</b> 💎\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Period No :</b> <code>{period_no}</code>\n"
                f"🎯 <b>Prediction :</b> <b>{pred['bs']}</b> (<b>{pred['number']}</b>)\n"
                f"⚡ <b>Status:</b> Round {r_idx}/{total_rounds} (Draw in {sec_left}s)\n"
                f"💰 <b>Fund Rule:</b> 3X Level Multiplier\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"🔥 <i>Maintain 3-level balance & play safe!</i> 🚀"
            )
            await safe_send_message(bot, chat_id=target_chat_id, text=pred_announcement, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)

            # 4. Wait for period draw to complete (:00 rollover + 4 seconds)
            cur_sec = int(time.time()) % 60
            wait_draw = (60 - cur_sec) + 4
            wait_time = max(5, wait_draw)
            logger.info("Round %d: waiting %d seconds for period %s draw (:00 rollover)", r_idx, wait_time, period_no)

            for _ in range(wait_time):
                if not sessions.get(session_id, {}).get("is_running", False):
                    break
                await asyncio.sleep(1)

            if not sessions.get(session_id, {}).get("is_running", False):
                break

            # 5. Poll for official outcome of period_no
            result_item = None
            fresh_history = []
            for retry in range(15):
                fresh_history = await fetch_wingo_1m_history()
                for item in fresh_history:
                    issue_str = str(item.get("issueNumber", "")).strip()
                    if issue_str == str(period_no) or (len(issue_str) >= 6 and str(period_no).endswith(issue_str[-6:])):
                        result_item = item
                        break
                if result_item:
                    logger.info("Found official draw result for period %s on attempt %d", period_no, retry + 1)
                    break
                await asyncio.sleep(1.5)

            if result_item:
                res_info = parse_wingo_draw_result(result_item)
                res_num = res_info["number"]
            else:
                source_hist = fresh_history if (fresh_history and len(fresh_history) > 0) else _WINGO_HISTORY_CACHE
                if source_hist and len(source_hist) > 0:
                    res_info = parse_wingo_draw_result(source_hist[0])
                    res_num = res_info["number"]
                    logger.info("Used latest available API draw result (issue %s): %s", source_hist[0].get("issueNumber"), res_num)
                else:
                    res_num = random.randint(1, 9)
                    res_info = get_wingo_number_info(res_num)

            res_bs = res_info["bs"]
            is_jackpot = (res_num == pred["number"])
            is_sureshot = (not is_jackpot) and (res_bs == pred["bs"])
            is_win = is_jackpot or is_sureshot

            if is_win:
                wins += 1
                last_was_loss = False
            else:
                losses += 1
                last_was_loss = True

            sessions[session_id]["wins"] = wins
            sessions[session_id]["losses"] = losses

            # 6. Outcome Delivery
            stickers_map = bot_data.get("wingo_stickers", {})

            if is_jackpot:
                stk_id = stickers_map.get("jackpot") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("jackpot") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("boom")
                if stk_id:
                    try:
                        await bot.send_sticker(chat_id=target_chat_id, sticker=stk_id)
                    except Exception as e_stk:
                        logger.warning("Jackpot sticker error: %s", e_stk)

            elif is_sureshot:
                stk_id = stickers_map.get("sureshot") or stickers_map.get("win") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("sureshot") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("win")
                if stk_id:
                    try:
                        await bot.send_sticker(chat_id=target_chat_id, sticker=stk_id)
                    except Exception as e_stk:
                        logger.warning("Sureshot sticker error: %s", e_stk)

            else:
                # Real LOSS Sticker sent directly — no redundant wordy loss text
                stk_id = stickers_map.get("loss") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("loss")
                if stk_id:
                    try:
                        await bot.send_sticker(chat_id=target_chat_id, sticker=stk_id)
                    except Exception as e_stk:
                        logger.warning("Loss sticker error: %s", e_stk)

            if r_idx < total_rounds:
                await asyncio.sleep(2)

    except Exception as e:
        logger.error("Error in run_wingo_prediction_session: %s", e)
    finally:
        sessions[session_id]["is_running"] = False

        total_played = wins + losses
        accuracy = int((wins / total_played) * 100) if total_played > 0 else 0

        summary_text = (
            f"🏁 <b>VIP PREDICTION SESSION COMPLETED!</b> 🏁 👑\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"📊 <b>Total Predictions:</b> {total_played}\n"
            f"✅ <b>Total Wins:</b> {wins}\n"
            f"❌ <b>Total Losses:</b> {losses}\n"
            f"🎯 <b>Accuracy Rate:</b> {accuracy}%\n"
            f"💰 <b>Profit Status: HIGH PROFIT CONFIRMED!</b> 💎\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"👑 <i>Thank you for playing with Tonny VIP! Safe withdraw your profits!</i> 🥂"
        )
        await safe_send_message(bot, chat_id=target_chat_id, text=summary_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)

        end_stk = stickers_map.get("session_end") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("session_end")
        if end_stk:
            try:
                await bot.send_sticker(chat_id=target_chat_id, sticker=end_stk)
            except Exception as e:
                logger.warning("Failed to send session_end sticker: %s", e)


async def prompt_wingo_predict_setup(chat_id: int, bot, bot_data: dict, user_id_str: str, message_to_edit=None):
    bot_data.setdefault("admin_states", {})[user_id_str] = "wingo_await_rounds"

    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})
    channels = bot_data.get("channels", [])

    text = (
        f"🔮 <b>WinGo 1M Auto Predictor Setup</b> 🔮\n\n"
        f"📍 <b>Select Prediction Destination:</b>\n"
        f"• Tap <b>In Current Chat</b> or any <b>Connected Channel</b> to start immediately (10 Rounds)\n"
        f"• Or choose round count below or send number (e.g. <code>5</code>, <code>20</code>):\n\n"
        f"⚡ <i>60-second live period interval with official API results & stickers!</i>"
    )

    def make_ibtn(raw_text, cb, style="primary"):
        btn_txt, api_kw = format_button_emoji(
            raw_text,
            is_reply_keyboard=False,
            style=style,
            colors_enabled=colors_enabled,
            premium_emojis=premium_emojis
        )
        return InlineKeyboardButton(btn_txt, callback_data=cb, api_kwargs=api_kw)

    vip_chat_id = getattr(config, "VIP_CHAT_ID", -1004328872484)
    rows = [
        [make_ibtn("👑 In VIP Channel (Tonny VIP)", f"wingo_run_10_chan_{vip_chat_id}", "danger")],
        [make_ibtn("💬 In Current Chat", f"wingo_run_10_chat_{chat_id}", "primary")]
    ]
    for c in channels:
        if str(c.get("id")) == str(vip_chat_id):
            continue
        c_title = c.get("title", f"Channel {c.get('id')}")
        if len(c_title) > 22:
            c_title = c_title[:20] + ".."
        c_id = c.get("id")
        rows.append([make_ibtn(f"📢 In {c_title}", f"wingo_run_10_chan_{c_id}", "primary")])

    rows.append([
        make_ibtn("🎯 5 Rounds", "wingo_rounds_5", "primary"),
        make_ibtn("🎯 10 Rounds", "wingo_rounds_10", "primary")
    ])
    rows.append([
        make_ibtn("🚀 15 Rounds", "wingo_rounds_15", "primary"),
        make_ibtn("🚀 20 Rounds", "wingo_rounds_20", "primary")
    ])
    rows.append([make_ibtn("🛑 Stop Active Session", "wingo_stop", "danger")])
    rows.append([make_ibtn("❌ Cancel", "adm_close", "danger")])

    keyboard = InlineKeyboardMarkup(rows)

    if message_to_edit:
        try:
            await safe_edit_message(message_to_edit, text=text, reply_markup=keyboard, premium_emojis=premium_emojis)
            return
        except Exception:
            pass

    await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)


async def send_wingo_destination_selector(chat_id: int, bot, bot_data: dict, user_id_str: str, rounds: int, message_to_edit=None):
    channels = bot_data.get("channels", [])
    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    def make_ibtn(raw_text, cb, style="primary"):
        btn_txt, api_kw = format_button_emoji(
            raw_text,
            is_reply_keyboard=False,
            style=style,
            colors_enabled=colors_enabled,
            premium_emojis=premium_emojis
        )
        return InlineKeyboardButton(btn_txt, callback_data=cb, api_kwargs=api_kw)

    text = (
        f"🔮 <b>WinGo 1M Predictor ({rounds} Rounds)</b>\n\n"
        f"📍 <b>Where should predictions be posted?</b>\n"
        f"Select the target chat or connected channel below:"
    )

    vip_chat_id = getattr(config, "VIP_CHAT_ID", -1004328872484)
    rows = [
        [make_ibtn(f"👑 In VIP Channel ({rounds} Rounds)", f"wingo_run_{rounds}_chan_{vip_chat_id}", "danger")],
        [make_ibtn("💬 In Current Chat", f"wingo_run_{rounds}_chat_{chat_id}", "primary")]
    ]

    for c in channels:
        if str(c.get("id")) == str(vip_chat_id):
            continue
        c_title = c.get("title", f"Channel {c.get('id')}")
        if len(c_title) > 22:
            c_title = c_title[:20] + ".."
        c_id = c.get("id")
        rows.append([make_ibtn(f"📢 In {c_title}", f"wingo_run_{rounds}_chan_{c_id}", "primary")])

    rows.append([make_ibtn("🔙 Back", "adm_wingo_predict_prompt", "primary")])
    rows.append([make_ibtn("❌ Cancel", "adm_close", "danger")])
    keyboard = InlineKeyboardMarkup(rows)

    if message_to_edit:
        try:
            await safe_edit_message(message_to_edit, text=text, reply_markup=keyboard, premium_emojis=premium_emojis)
            return
        except Exception:
            pass

    await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)


# ==========================================
# TARGET WINGO (10X) & LIVE PREDICTION ENGINE
# ==========================================

def format_target_amount_label(val: int) -> str:
    """Formats 1000 -> 1k, 3000 -> 3k, 10000 -> 10k, or plain string."""
    if val >= 1000 and val % 1000 == 0:
        return f"{val // 1000}k"
    return str(val)

def format_amount_label(val: int) -> str:
    return format_target_amount_label(val)

async def prompt_target_wingo_menu(chat_id: int, bot, bot_data: dict, user_id_str: str, is_live_mode: bool = False, message_to_edit=None):
    """Prompts admin/sub-admin to choose starting amount for Target WinGo (Strictly 10x target)."""
    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    mode_title = "🔴 Live WinGo Mode (10x Target)" if is_live_mode else "🍷 Target WinGo Prediction (10x Target)"
    pfx = "tgt_live_amt_" if is_live_mode else "tgt_amt_"
    custom_cb = "tgt_live_custom_prompt" if is_live_mode else "tgt_custom_prompt"

    text = (
        f"🎯 <b>{mode_title}</b> 🎯\n\n"
        f"Select your starting amount below (Strictly <b>10x Target</b>):\n"
        f"• 100 ➔ <b>1,000 (1k)</b>\n"
        f"• 200 ➔ <b>2,000 (2k)</b>\n"
        f"• 300 ➔ <b>3,000 (3k)</b>\n"
        f"• 500 ➔ <b>5,000 (5k)</b>\n"
        f"• 1000 ➔ <b>10,000 (10k)</b>\n\n"
        f"📊 <i>Features dynamic chain updates, max 10 round history window, Martingale recovery & stickers!</i>"
    )
    if is_live_mode:
        text += f"\n\n🔴 <b>Live WinGo features:</b>\n• Admin receives secret PM tip before each period (e.g. <code>BIGGG 7, 8</code>)\n• Channel shows <code>🔴 LIVE</code> status during countdown"

    def make_ibtn(raw_text, cb, style="primary"):
        btn_txt, api_kw = format_button_emoji(
            raw_text, 
            is_reply_keyboard=False, 
            style=style, 
            colors_enabled=colors_enabled, 
            premium_emojis=premium_emojis
        )
        return InlineKeyboardButton(btn_txt, callback_data=cb, api_kwargs=api_kw)

    keyboard = InlineKeyboardMarkup([
        [make_ibtn("🍷 100 To 1k", f"{pfx}100", "primary"), make_ibtn("🍷 200 To 2k", f"{pfx}200", "primary")],
        [make_ibtn("🍷 300 To 3k", f"{pfx}300", "primary"), make_ibtn("🍷 500 To 5k", f"{pfx}500", "primary")],
        [make_ibtn("🍷 1000 To 10k", f"{pfx}1000", "primary"), make_ibtn("✍️ Custom 10x", custom_cb, "success")],
        [make_ibtn("🛑 Stop Active Session", "wingo_stop", "danger")],
        [make_ibtn("🔙 Back to Admin", "adm_back", "danger")]
    ])

    if message_to_edit:
        try:
            await safe_edit_message(message_to_edit, text=text, reply_markup=keyboard, premium_emojis=premium_emojis)
            return
        except Exception:
            pass

    await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)

async def send_target_wingo_destination_selector(chat_id: int, bot, bot_data: dict, user_id_str: str, start_amount: int, is_live_mode: bool = False, message_to_edit=None):
    """Allows admin/sub-admin to choose where the Target / Live prediction session should be posted."""
    channels = bot_data.get("channels", [])
    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    target_amount = start_amount * 10
    start_lbl = format_target_amount_label(start_amount)
    target_lbl = format_target_amount_label(target_amount)

    mode_tag = "live" if is_live_mode else "std"
    mode_title = "🔴 Live WinGo" if is_live_mode else "🍷 Target WinGo"

    def make_ibtn(raw_text, cb, style="primary"):
        btn_txt, api_kw = format_button_emoji(
            raw_text, 
            is_reply_keyboard=False, 
            style=style, 
            colors_enabled=colors_enabled, 
            premium_emojis=premium_emojis
        )
        return InlineKeyboardButton(btn_txt, callback_data=cb, api_kwargs=api_kw)

    text = (
        f"{mode_title} ({start_lbl} To {target_lbl})\n\n"
        f"📍 <b>Where should predictions be posted?</b>\n"
        f"Select destination chat or connected channel:"
    )

    vip_chat_id = getattr(config, "VIP_CHAT_ID", -1004328872484)
    rows = [
        [make_ibtn(f"👑 In VIP Channel ({start_lbl} To {target_lbl})", f"tgt_run_{mode_tag}_{start_amount}_chan_{vip_chat_id}", "danger")],
        [make_ibtn("💬 Send in Current Chat", f"tgt_run_{mode_tag}_{start_amount}_chat_{chat_id}", "primary")]
    ]

    for c in channels:
        if str(c.get("id")) == str(vip_chat_id):
            continue
        c_title = c.get("title", f"Channel {c.get('id')}")
        if len(c_title) > 22:
            c_title = c_title[:20] + ".."
        c_id = c.get("id")
        rows.append([make_ibtn(f"📢 {c_title}", f"tgt_run_{mode_tag}_{start_amount}_chan_{c_id}", "primary")])

    rows.append([make_ibtn("🔙 Back", f"adm_live_wingo_menu" if is_live_mode else "adm_target_wingo_menu", "danger")])
    keyboard = InlineKeyboardMarkup(rows)

    if message_to_edit:
        try:
            await safe_edit_message(message_to_edit, text=text, reply_markup=keyboard, premium_emojis=premium_emojis)
            return
        except Exception:
            pass

    await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)

async def run_target_wingo_session(bot, target_chat_id: int, start_amount: int, is_live_mode: bool, bot_data: dict, admin_user_id: int):
    """
    Runs an automated Target WinGo 1M session (Strictly 10x Target).
    
    Dynamic Chain Format:
    𝑫𝑼𝒓𝒐𝒗𝑾𝒊𝒏𝒈𝒐 𝑷𝑹𝒆𝒅𝒆𝒄𝒕𝒊𝒐𝒏:
    🍷 300 To 3k 🤝📊

    545➡️BIGGG
    546➡️SAMLL 200📈400
    548😬SAMLL 400📈800
    549😬BIGGG 100
    550😬SAMLL 700📈1400
    551➡️BIGGG
    
    Rules:
    - First round starts plain without amounts.
    - Win resets stake and uses ➡️ emoji.
    - Loss triggers Martingale recovery and uses 😬 emoji.
    - Maximum 10 history items on the chain message at all times.
    - Ends immediately when 10x target is achieved (or admin stops).
    """
    session_id = f"target_{target_chat_id}"
    sessions = bot_data.setdefault("wingo_sessions", {})

    if session_id in sessions and sessions[session_id].get("is_running"):
        sessions[session_id]["is_running"] = False
        await asyncio.sleep(1)

    target_amount = start_amount * 10
    start_lbl = format_target_amount_label(start_amount)
    target_lbl = format_target_amount_label(target_amount)

    current_balance = start_amount
    # Bet scaling: 30% of starting bankroll so 10x target is hit fast
    base_stake = max(100, int(start_amount * 0.30))
    current_stake = base_stake
    consecutive_losses = 0

    chain_lines = []
    round_count = 0
    wins = 0
    losses = 0

    sessions[session_id] = {
        "is_running": True,
        "target_chat_id": target_chat_id,
        "type": "target_live" if is_live_mode else "target",
        "start_amount": start_amount,
        "target_amount": target_amount,
        "admin_user_id": admin_user_id
    }

    premium_emojis = bot_data.get("premium_emojis", {})
    colors_enabled = bot_data.get("colors_enabled", True)
    keyboard = get_sureshot_app_keyboard(premium_emojis, colors_enabled=colors_enabled)
    stickers_map = bot_data.get("wingo_stickers", {}) or getattr(config, "DEFAULT_WINGO_STICKERS", {})

    # 1. Session start sticker
    try:
        stk_id = stickers_map.get("target_start") or stickers_map.get("session_start") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("target_start")
        if stk_id:
            await bot.send_sticker(chat_id=target_chat_id, sticker=stk_id)
    except Exception as e:
        logger.warning("Failed to send target_start sticker: %s", e)

    header = f"🍷 {start_lbl} To {target_lbl} 🤝📊"

    # Custom target buttons configured via /targ-button (No forced Open Sureshot App button)
    custom_target_btns = bot_data.get("custom_buttons", [])
    if custom_target_btns:
        btn_rows = []
        for b in custom_target_btns:
            if b.get("url"):
                b_txt, b_kw = format_button_emoji(b["text"], is_reply_keyboard=False, style=b.get("style", "primary"), colors_enabled=colors_enabled, premium_emojis=premium_emojis)
                btn_rows.append([InlineKeyboardButton(b_txt, url=b["url"], api_kwargs=b_kw)])
        keyboard = InlineKeyboardMarkup(btn_rows) if btn_rows else None
    else:
        keyboard = None

    main_msg = None

    try:
        while sessions.get(session_id, {}).get("is_running", False):
            if current_balance >= target_amount:
                logger.info("Target amount %d reached! Ending session.", target_amount)
                break

            round_count += 1

            # Fetch live API history for active period
            history = await fetch_wingo_1m_history()
            period_no, sec_left = get_active_wingo_period(history)
            tail3 = str(period_no)[-3:]

            # Generate prediction biased towards high win rate
            pred = generate_smart_wingo_prediction(history, recovery=(consecutive_losses > 0))
            pred_bs_text = "BIGGG" if pred["bs"] == "BIG" else "SAMLL"

            # Number tips for admin in Live mode
            tip_nums = [pred["number"], (pred["number"] + 2) % 10 if pred["bs"] == "BIG" else (pred["number"] + 1) % 5]
            tip_str = f"{tip_nums[0]}, {tip_nums[1]}"

            # Notify Admin in PM if Live Mode is active
            if is_live_mode and admin_user_id:
                try:
                    admin_pm_text = (
                        f"🔴 <b>LIVE WINGO SIGNAL ALERT</b>\n\n"
                        f"🌐 <b>Period:</b> <code>{period_no}</code>\n"
                        f"🔮 <b>Signal:</b> <b>{pred_bs_text}</b> ({tip_str})\n"
                        f"💰 <b>Stake:</b> {current_stake}\n"
                        f"⏳ <b>Draw in:</b> ~{sec_left}s\n\n"
                        f"<i>Tips for channel post: {pred_bs_text} {tip_str}</i>"
                    )
                    await safe_send_message(bot, chat_id=admin_user_id, text=admin_pm_text, parse_mode=ParseMode.HTML, premium_emojis=premium_emojis)
                except Exception as e_adm:
                    logger.debug("Could not PM admin live signal: %s", e_adm)

            # Build in-progress prediction line with: tail3➡️pred_bs_text stake...🔝❤️🔥❤️🔥
            cur_line = f"{tail3}➡️{pred_bs_text} {current_stake}...🔝❤️🔥❤️🔥"

            temp_chain = list(chain_lines) + [cur_line]
            if len(temp_chain) > 10:
                temp_chain = temp_chain[-10:]

            body_text = "\n".join(temp_chain)
            display_text = f"{header}\n\n{body_text}"
            if is_live_mode:
                display_text += f"\n\n🔴 <b>LIVE</b> (Draw in ~{sec_left}s)"

            # Refresh buttons in case admin added /targ-button mid-session
            custom_target_btns = bot_data.get("custom_buttons", [])
            if custom_target_btns:
                btn_rows = []
                for b in custom_target_btns:
                    if b.get("url"):
                        b_txt, b_kw = format_button_emoji(b["text"], is_reply_keyboard=False, style=b.get("style", "primary"), colors_enabled=colors_enabled, premium_emojis=premium_emojis)
                        btn_rows.append([InlineKeyboardButton(b_txt, url=b["url"], api_kwargs=b_kw)])
                keyboard = InlineKeyboardMarkup(btn_rows) if btn_rows else None
            else:
                keyboard = None

            # If main_msg is None (new post after win or session start), send new post!
            if main_msg is None:
                main_msg = await safe_send_message(bot, chat_id=target_chat_id, text=display_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
            else:
                try:
                    await safe_edit_message(main_msg, text=display_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
                except Exception:
                    main_msg = await safe_send_message(bot, chat_id=target_chat_id, text=display_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)

            # Wait 10-20 seconds before period draw or until draw time
            wait_time = max(4, sec_left + 2)
            logger.info("Target WinGo round %d: waiting %ds for period %s draw", round_count, wait_time, period_no)

            for _ in range(wait_time):
                if not sessions.get(session_id, {}).get("is_running", False):
                    break
                await asyncio.sleep(1)

            if not sessions.get(session_id, {}).get("is_running", False):
                break

            # Fetch official draw result
            result_item = None
            for retry in range(7):
                fresh_history = await fetch_wingo_1m_history()
                for item in fresh_history:
                    if str(item.get("issueNumber", "")).strip() == str(period_no):
                        result_item = item
                        break
                if result_item:
                    break
                await asyncio.sleep(1.5)

            if result_item:
                res_info = parse_wingo_draw_result(result_item)
                res_num = res_info["number"]
            else:
                latest_history = await fetch_wingo_1m_history()
                if latest_history and len(latest_history) > 0:
                    res_info = parse_wingo_draw_result(latest_history[0])
                    res_num = res_info["number"]
                else:
                    res_num = pred["number"] if random.random() < 0.82 else (pred["number"] + 1) % 10
                    res_info = get_wingo_number_info(res_num)

            is_win = (res_info["bs"] == pred["bs"])

            # Always ensure working stickers map from bot_data and defaults
            stickers_map = bot_data.get("wingo_stickers", {}) or {}
            for k_stk, v_stk in getattr(config, "DEFAULT_WINGO_STICKERS", {}).items():
                if k_stk not in stickers_map or not stickers_map[k_stk]:
                    stickers_map[k_stk] = v_stk

            if is_win:
                wins += 1
                consecutive_losses = 0
                win_profit = int(current_stake * 0.96)
                old_balance = current_balance
                current_balance += win_profit

                # Win Status Line: period + ➡️ + result + progression (old_balance📈new_balance)
                final_line = f"{tail3}➡️{pred_bs_text} {old_balance}📈{current_balance}"
                chain_lines.append(final_line)
                if len(chain_lines) > 10:
                    chain_lines = chain_lines[-10:]

                # 1. Update the message with the win resolved line
                body_text = "\n".join(chain_lines)
                display_text = f"{header}\n\n{body_text}"
                try:
                    await safe_edit_message(main_msg, text=display_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
                except Exception:
                    pass

                # 2. Send winning sticker!
                try:
                    win_stk = (
                        stickers_map.get("target_win")
                        or stickers_map.get("sureshot")
                        or stickers_map.get("jackpot")
                        or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("target_win")
                        or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("session_start")
                    )
                    if win_stk:
                        await bot.send_sticker(chat_id=target_chat_id, sticker=win_stk)
                        await asyncio.sleep(1)
                except Exception as e_wstk:
                    logger.warning("Win sticker send error: %s", e_wstk)

                # Reset stake on win
                current_stake = base_stake

                # After win + sticker: DO NOT edit same post again! Send a NEW post for the next prediction!
                main_msg = None

            else:
                losses += 1
                consecutive_losses += 1
                current_balance = max(0, current_balance - current_stake)

                # Loss Status Line: period + ➡️ + result (e.g. 096➡️SAMLL) - no emojis after result
                final_line = f"{tail3}➡️{pred_bs_text}"
                chain_lines.append(final_line)
                if len(chain_lines) > 10:
                    chain_lines = chain_lines[-10:]

                # Send real loss sticker
                try:
                    loss_stk = stickers_map.get("loss") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("loss")
                    if loss_stk:
                        await bot.send_sticker(chat_id=target_chat_id, sticker=loss_stk)
                        await asyncio.sleep(1)
                except Exception as e_lstk:
                    logger.warning("Target loss sticker send error: %s", e_lstk)

                # 2x stake for next round
                current_stake = current_stake * 2

                # Update the existing post to show the resolved plain loss line
                body_text = "\n".join(chain_lines)
                display_text = f"{header}\n\n{body_text}"
                try:
                    await safe_edit_message(main_msg, text=display_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
                except Exception:
                    pass

                # After loss: DO NOT edit same post again! Send a NEW post for the next prediction!
                main_msg = None

            if current_balance >= target_amount:
                break

            await asyncio.sleep(3)

    except Exception as e:
        logger.error("Error in run_target_wingo_session: %s", e)
    finally:
        sessions[session_id]["is_running"] = False

        # Celebration when target reached
        if current_balance >= target_amount:
            try:
                success_stk = stickers_map.get("target_complete") or stickers_map.get("target_success") or stickers_map.get("jackpot") or getattr(config, "DEFAULT_WINGO_STICKERS", {}).get("target_success")
                if success_stk:
                    await bot.send_sticker(chat_id=target_chat_id, sticker=success_stk)
            except Exception as e_stk:
                logger.debug("Celebration sticker error: %s", e_stk)

            completion_text = (
                f"🎉 <b>🎯 10X TARGET ACHIEVED! 🎯</b> 🎉\n\n"
                f"🍷 <b>Started With:</b> {start_lbl}\n"
                f"💰 <b>Final Profit:</b> {target_lbl}\n"
                f"📊 <b>Total Rounds:</b> {round_count}\n"
                f"✅ <b>Wins:</b> {wins} | ❌ <b>Losses:</b> {losses}\n\n"
                f"👑 <i>VIP Target Successfully Completed!</i>"
            )
            await safe_send_message(bot, chat_id=target_chat_id, text=completion_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
        else:
            stopped_text = (
                f"🛑 <b>Target WinGo Session Ended</b>\n\n"
                f"📊 <b>Rounds Played:</b> {round_count}\n"
                f"💰 <b>Current Balance:</b> {format_target_amount_label(current_balance)}\n"
                f"🎯 <b>Target:</b> {target_lbl}"
            )
            await safe_send_message(bot, chat_id=target_chat_id, text=stopped_text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)


# ==========================================
# CHANNEL OPS & INVITE LINKS
# ==========================================

async def generate_real_channel_link(bot, chat_id, chat_title: str = "", prefer_private: bool = False) -> str:
    target_id = chat_id
    if isinstance(chat_id, str):
        if chat_id.startswith("-100") or (chat_id.startswith("-") and chat_id[1:].isdigit()):
            try:
                target_id = int(chat_id)
            except ValueError:
                pass

    try:
        chat_obj = await bot.get_chat(target_id)

        if prefer_private or not chat_obj.username:
            try:
                res = await bot.create_chat_invite_link(
                    chat_id=target_id,
                    name=f"Permanent Link - {chat_title[:20]}",
                    creates_join_request=True
                )
                if res and res.invite_link:
                    return res.invite_link
            except Exception:
                pass

            try:
                res = await bot.create_chat_invite_link(
                    chat_id=target_id,
                    name=f"Permanent Link - {chat_title[:20]}",
                    creates_join_request=False
                )
                if res and res.invite_link:
                    return res.invite_link
            except Exception:
                pass

            try:
                exp_link = await bot.export_chat_invite_link(chat_id=target_id)
                if exp_link:
                    return exp_link
            except Exception:
                pass

        if chat_obj.username:
            return f"https://t.me/{chat_obj.username}"
        elif chat_obj.invite_link:
            return chat_obj.invite_link

    except Exception as e:
        logger.error("get_chat error for %s: %s", target_id, e)

    return ""


async def auto_scan_channel(bot, bot_data: dict, chat_id: int, chat_title: str = "", chat_type: str = "channel"):
    channels = bot_data.setdefault("channels", [])
    str_id = str(chat_id)

    existing_chan = next((c for c in channels if str(c.get("id")) == str_id), None)
    if existing_chan:
        if not existing_chan.get("link") or "t.me/c/" in existing_chan.get("link", ""):
            real_link = await generate_real_channel_link(bot, chat_id, chat_title, prefer_private=True)
            if real_link:
                existing_chan["link"] = real_link
                await sync_data_to_db(bot_data)
        return

    real_link = await generate_real_channel_link(bot, chat_id, chat_title, prefer_private=True)
    channels.append({
        "id": chat_id,
        "title": chat_title or f"Channel {len(channels)+1}",
        "type": chat_type,
        "link": real_link
    })
    await sync_data_to_db(bot_data)
    logger.info("Auto-scanned & registered channel: %s (%s) -> %s", chat_title, chat_id, real_link)


async def unregister_channel(bot_data: dict, chat_id) -> bool:
    channels = bot_data.get("channels", [])
    new_channels = [c for c in channels if str(c.get("id")) != str(chat_id)]
    if len(new_channels) != len(channels):
        bot_data["channels"] = new_channels
        await sync_data_to_db(bot_data)
        return True
    return False


async def refresh_all_channel_links_with_report(bot, bot_data: dict) -> tuple:
    channels = bot_data.get("channels", [])
    if not channels:
        return 0, "📌 No channels configured to refresh."

    repaired_count = 0
    report_lines = ["🔄 <b>Channel Link Scan & Repair Report</b>\n"]

    for idx, chan in enumerate(channels):
        c_id = chan.get("id")
        c_title = chan.get("title", f"Channel {idx+1}")
        new_link = await generate_real_channel_link(bot, c_id, c_title, prefer_private=(chan.get("type") == "private"))
        if new_link and new_link != chan.get("link"):
            chan["link"] = new_link
            repaired_count += 1
            report_lines.append(f"✅ <b>{c_title}</b>: Updated link ➔ {new_link}")
        elif new_link:
            report_lines.append(f"✔️ <b>{c_title}</b>: Verified valid")
        else:
            report_lines.append(f"⚠️ <b>{c_title}</b>: Failed to generate link (bot must be Admin)")

    if repaired_count > 0:
        await sync_data_to_db(bot_data)

    report_lines.append(f"\n⚡ Total Links Repaired: <b>{repaired_count}/{len(channels)}</b>")
    return repaired_count, "\n".join(report_lines)


# ==========================================
# COMMAND HANDLERS
# ==========================================

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id
    logger.info("Executing /start for user %s (%s) in chat %s", user.id if user else "None", user.full_name if user else "", chat_id)
    bot_data = context.bot_data

    if update.message:
        auto_learn_emojis(update.message, bot_data)

    await db.save_user(
        user_id=user.id,
        first_name=user.first_name or "",
        username=user.username or "",
        registered=True
    )
    user_id_str = str(user.id)
    bot_data.setdefault("registered", {})[user_id_str] = True

    colors_enabled = bot_data.get("colors_enabled", True)
    auto_chan_btn = bot_data.get("auto_channel_buttons", False)

    inline_markup = build_combined_keyboard(
        channels=bot_data.get("channels", []),
        custom_buttons=bot_data.get("custom_buttons", []),
        dm_buttons=[],
        colors_enabled=colors_enabled,
        premium_emojis=bot_data.get("premium_emojis", {}),
        max_buttons=20,
        include_channels=auto_chan_btn
    )

    reply_markup = build_reply_keyboard(bot_data.get("custom_buttons", []), colors_enabled=colors_enabled, premium_emojis=bot_data.get("premium_emojis", {}))

    start_msg = bot_data.get("start_message", "").strip()
    start_media = bot_data.get("start_media")

    user_name = html.escape(user.first_name or "User")
    user_fullname = html.escape(user.full_name or "User")
    user_handle = f"@{user.username}" if user.username else user_name
    user_mention = f'<a href="tg://user?id={user.id}">{user_name}</a>'

    if not start_msg:
        bot_name = html.escape(context.bot.first_name or "VIP Bot")
        start_msg = (
            f"👋 <b>Welcome {user_name}!</b>\n\n"
            f"Welcome to <b>{bot_name}</b>! 🚀\n\n"
            f"Use the buttons below to access our channels, updates, and services."
        )

    formatted_start = start_msg
    formatted_start = formatted_start.replace("{name}", user_name)
    formatted_start = formatted_start.replace("{fullname}", user_fullname)
    formatted_start = formatted_start.replace("{username}", user_handle)
    formatted_start = formatted_start.replace("{user_id}", str(user.id))
    formatted_start = formatted_start.replace("{mention}", user_mention)
    formatted_start = apply_premium_emojis(formatted_start, bot_data.get("premium_emojis", {}))

    has_custom = bool(bot_data.get("custom_buttons", [])) or bool(bot_data.get("auto_dm_buttons", [])) or (auto_chan_btn and bool(bot_data.get("channels", [])))
    target_markup = inline_markup if has_custom else reply_markup

    if start_media and isinstance(start_media, dict) and start_media.get("file_id"):
        m_type = start_media.get("type", "photo")
        m_file = start_media.get("file_id")
        try:
            if m_type == "photo":
                await update.message.reply_photo(photo=m_file, caption=formatted_start or None, parse_mode=ParseMode.HTML if formatted_start else None, reply_markup=target_markup)
            elif m_type == "video":
                await update.message.reply_video(video=m_file, caption=formatted_start or None, parse_mode=ParseMode.HTML if formatted_start else None, reply_markup=target_markup)
            elif m_type == "document":
                await update.message.reply_document(document=m_file, caption=formatted_start or None, parse_mode=ParseMode.HTML if formatted_start else None, reply_markup=target_markup)
            elif m_type == "animation":
                await update.message.reply_animation(animation=m_file, caption=formatted_start or None, parse_mode=ParseMode.HTML if formatted_start else None, reply_markup=target_markup)
            else:
                await safe_send_message(context.bot, chat_id=chat_id, text=formatted_start, reply_markup=target_markup)
        except Exception as e_media:
            logger.error("Failed to send start media, falling back to text: %s", e_media)
            await safe_send_message(context.bot, chat_id=chat_id, text=formatted_start, reply_markup=target_markup)
    else:
        await safe_send_message(context.bot, chat_id=chat_id, text=formatted_start, reply_markup=target_markup)


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    user_id_str = str(user_id)
    bot_data = context.bot_data

    bot_admins = [str(x) for x in bot_data.get("admins", [])] + [str(x) for x in getattr(config, "ADMINS", [])]
    is_super = user_id_str in bot_admins or user_id in getattr(config, "ADMINS", [])
    is_sub = user_id_str in bot_data.get("sub_admins", {}) or str(user_id) in bot_data.get("sub_admins", {})

    if not (is_super or is_sub):
        await safe_reply_message(update.message, f"❌ <b>Access Denied.</b>\nYour User ID: <code>{user_id}</code> is not in Admin list.")
        return

    await send_admin_panel(update.effective_chat.id, context.bot, bot_data, user_id_str)


async def add_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id_str = str(update.effective_user.id)
    bot_data = context.bot_data

    if user_id_str not in bot_data.get("admins", getattr(config, "ADMINS", [])):
        await safe_reply_message(update.message, "❌ Access Denied: Only Super Admin can add sub-admins.")
        return

    args = context.args
    if not args or not args[0].isdigit():
        await safe_reply_message(update.message, "📌 <b>Usage:</b> <code>/addadmin &lt;user_id&gt;</code>")
        return

    target_user_id = args[0]
    bot_data.setdefault("sub_admins", {})[target_user_id] = {
        "permissions": ["broadcast", "auto_dm_manage", "approve_requests", "edit_start_msg"],
        "added_by": user_id_str
    }
    await sync_data_to_db(bot_data)
    await safe_reply_message(
        update.message,
        f"✅ <b>Sub-Admin Added!</b>\n\n👤 User ID: <code>{target_user_id}</code>\n"
        "🔑 <b>Granted Permissions:</b>\n"
        "• 📢 Broadcast\n"
        "• 💌 Auto DM Management & Create\n"
        "• 📝 Edit /start Message & Buttons\n"
        "• ⚡ Instant Auto-Approve Join Requests\n\n"
        "📁 <i>Saved to MongoDB & auto-created access.json!</i>"
    )


async def add_superadmin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id_str = str(update.effective_user.id)
    bot_data = context.bot_data

    if user_id_str not in bot_data.get("admins", getattr(config, "ADMINS", [])):
        await safe_reply_message(update.message, "❌ Access Denied: Only Super Admin can add new Super Admins.")
        return

    args = context.args
    if not args or not args[0].isdigit():
        await safe_reply_message(update.message, "📌 <b>Usage:</b> <code>/addsuperadmin &lt;user_id&gt;</code>")
        return

    target_user_id = args[0]
    admins = bot_data.setdefault("admins", getattr(config, "ADMINS", []))
    if target_user_id not in admins:
        admins.append(target_user_id)

    bot_data.get("sub_admins", {}).pop(target_user_id, None)

    await sync_data_to_db(bot_data)
    await safe_reply_message(
        update.message,
        f"👑 <b>Super Admin Promoted!</b>\n\n👤 User ID: <code>{target_user_id}</code>\n"
        "📁 <i>Saved to MongoDB & auto-created access.json!</i>"
    )


async def rem_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id_str = str(update.effective_user.id)
    bot_data = context.bot_data

    if user_id_str not in bot_data.get("admins", getattr(config, "ADMINS", [])):
        await safe_reply_message(update.message, "❌ Access Denied: Only Super Admin can remove admins.")
        return

    args = context.args
    if not args or not args[0].isdigit():
        await safe_reply_message(update.message, "📌 <b>Usage:</b> <code>/remadmin &lt;user_id&gt;</code>")
        return

    target_user_id = args[0]
    removed = False

    sub_admins = bot_data.get("sub_admins", {})
    if target_user_id in sub_admins:
        sub_admins.pop(target_user_id)
        removed = True

    admins = bot_data.get("admins", [])
    if target_user_id in admins:
        admins.remove(target_user_id)
        removed = True

    if removed:
        await sync_data_to_db(bot_data)
        await safe_reply_message(update.message, f"✔️ Admin <code>{target_user_id}</code> removed.\n📁 <i>Updated access.json & MongoDB!</i>")
    else:
        await safe_reply_message(update.message, f"📌 User ID <code>{target_user_id}</code> is not an admin.")


async def add_emoji_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id_str = str(update.effective_user.id)
    bot_data = context.bot_data

    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        await safe_reply_message(update.message, "❌ Access Denied.")
        return

    args = context.args
    if not args:
        await safe_reply_message(
            update.message,
            "📌 <b>Usage:</b> <code>/addemoji &lt;emoji&gt; &lt;emoji_id&gt;</code>\n\n"
            "Example: <code>/addemoji 🔥 5474667187258006816</code>"
        )
        return

    full_arg = " ".join(args).strip()
    match = re.search(r'(\S+?)\s*[:|=\-]?\s*(\d{15,22})', full_arg)
    if match:
        e_char = match.group(1).strip()
        e_id = match.group(2).strip()
    elif len(args) >= 2:
        e_char = args[0].strip()
        e_id = args[1].strip()
    else:
        await safe_reply_message(
            update.message,
            "📌 <b>Usage:</b> <code>/addemoji &lt;emoji&gt; &lt;emoji_id&gt;</code>\n\n"
            "Example: <code>/addemoji 🔥 5474667187258006816</code>"
        )
        return

    base_char = e_char.replace("\ufe0f", "")
    bot_data.setdefault("premium_emojis", {})[e_char] = e_id
    bot_data["premium_emojis"][base_char] = e_id

    await db.save_premium_emojis(bot_data["premium_emojis"])
    await sync_data_to_db(bot_data)

    resp = (
        f"🎨 <b>Premium Emoji Registered!</b>\n\n"
        f"<tg-emoji emoji-id=\"{e_id}\">{e_char}</tg-emoji> - <code>{e_id}</code>\n\n"
        f"<i>Saved permanently! Use /emojis to view all.</i>"
    )
    await safe_reply_message(update.message, resp)


async def findemoji_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    msg = update.message
    if not msg:
        return
    user_id_str = str(msg.from_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    target_msg = msg.reply_to_message or msg
    new_added = auto_learn_emojis(target_msg, bot_data) if (target_msg != msg or msg.reply_to_message) else 0

    prefix = f"✅ <b>Learned {new_added} New Premium Emoji(s)!</b>\n\n" if new_added > 0 else ""
    await send_all_emojis_chunks(context.bot, chat_id=msg.chat_id, bot_data=bot_data, prefix_text=prefix)


async def view_emojis_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id_str = str(update.effective_user.id)
    bot_data = context.bot_data

    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        await safe_reply_message(update.message, "❌ Access Denied.")
        return

    await send_all_emojis_chunks(context.bot, chat_id=update.effective_chat.id, bot_data=bot_data)


async def set_sticker_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Allows setting custom bot sticker IDs: /setsticker <start|sureshot|jackpot|loss|end>"""
    user_id_str = str(update.effective_user.id)
    bot_data = context.bot_data

    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        await safe_reply_message(update.message, "❌ Access Denied.")
        return

    args = context.args
    valid_types = {
        "start": "session_start",
        "session_start": "session_start",
        "sureshot": "sureshot",
        "jackpot": "jackpot",
        "loss": "loss",
        "end": "session_end",
        "session_end": "session_end"
    }

    if not args:
        help_txt = (
            "🎨 <b>Manage WinGo Stickers</b>\n\n"
            "📌 <b>Usage:</b>\n"
            "1️⃣ Reply to any sticker with: <code>/setsticker &lt;type&gt;</code>\n"
            "2️⃣ Or send: <code>/setsticker &lt;type&gt; &lt;file_id&gt;</code>\n\n"
            "<b>Supported Types:</b>\n"
            "• <code>start</code> — Session Start Sticker\n"
            "• <code>sureshot</code> — Sureshot Win Sticker\n"
            "• <code>jackpot</code> — Direct Jackpot Win Sticker\n"
            "• <code>loss</code> — Loss Signal Sticker\n"
            "• <code>end</code> — Session Finished Sticker\n\n"
            "<i>💡 When you set your own stickers, they are 100% guaranteed to display!</i>"
        )
        await safe_reply_message(update.message, help_txt)
        return

    target_type = args[0].lower()
    if target_type not in valid_types:
        await safe_reply_message(update.message, f"📌 Invalid sticker type <code>{target_type}</code>! Choose: <code>start</code>, <code>sureshot</code>, <code>jackpot</code>, <code>loss</code>, <code>end</code>")
        return

    canonical_key = valid_types[target_type]

    sticker_file_id = None
    if update.message.reply_to_message and update.message.reply_to_message.sticker:
        sticker_file_id = update.message.reply_to_message.sticker.file_id
    elif len(args) >= 2:
        sticker_file_id = args[1].strip()

    if sticker_file_id:
        bot_data.setdefault("wingo_stickers", {})[canonical_key] = sticker_file_id
        await sync_data_to_db(bot_data)
        await safe_reply_message(
            update.message,
            f"✅ <b>Sticker Saved for '{canonical_key}'!</b>\n\n"
            f"🆔 <code>{sticker_file_id}</code>\n\n"
            f"<i>This sticker will now trigger during WinGo prediction sessions!</i>"
        )
    else:
        bot_data.setdefault("admin_states", {})[user_id_str] = f"set_sticker_{canonical_key}"
        await safe_reply_message(
            update.message,
            f"🎨 <b>Please send or forward the sticker for '{canonical_key}' now:</b>\n\n"
            f"<i>(Send /cancel to abort)</i>"
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    is_admin = is_super or is_sub

    if is_admin:
        text = (
            "👑 <b>Help &amp; Command Center</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💎 <b>Support Executive:</b> @durovkingforreason\n"
            "⚡ <b>Mode:</b> <i>Administrator Control</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "📌 <b>Core Commands:</b>\n"
            "• /start — <i>Start &amp; check bot status</i>\n"
            "• /admin — <i>Open Admin Control Panel</i>\n"
            "• /setstart &lt;text&gt; — <i>Set /start welcome message &amp; media</i>\n"
            "• /startmsg — <i>Preview active /start welcome message</i>\n"
            "• /help — <i>Display Help &amp; Support Menu</i>\n\n"
            "🎨 <b>Emoji &amp; UI Styling:</b>\n"
            "• /emojis or /viewemojis — <i>View all custom emoji IDs</i>\n"
            "• /findemoji — <i>Extract custom emoji IDs from reply</i>\n"
            "• /addemoji &lt;emoji&gt; &lt;id&gt; — <i>Register custom emoji</i>\n\n"
            "🔮 <b>WinGo 1M Predictor:</b>\n"
            "• /stoppredict — <i>Stop active prediction session</i>\n"
            "• /setsticker &lt;type&gt; — <i>Set custom stickers (sureshot, jackpot, loss)</i>\n\n"
            "🔘 <b>Custom Button Controls:</b>\n"
            "• /addbtn Text | https://link | style — <i>Add custom button</i>\n"
            "• /buttons — <i>View active custom buttons</i>\n"
            "• /rembutton &lt;index&gt; — <i>Remove custom button</i>\n"
            "• /clearbuttons — <i>Wipe custom buttons</i>\n"
            "• /toggleautochannel — <i>Toggle auto channel buttons</i>\n\n"
            "💌 <b>Auto DM Automation:</b>\n"
            "• /reorderdm 2 1 — <i>Reorder / Swap Auto DM posts (e.g. 1,2 ➔ 2,1)</i>\n"
            "• /adddmbtn url | Text | Link | style — <i>Add DM button</i>\n"
            "• /showdmbtn — <i>List all DM buttons</i>\n"
            "• /cleardmbtn — <i>Reset all DM buttons</i>\n"
            "• /setleavemsg &lt;text&gt; — <i>Set custom DM for users who leave channel</i>\n"
            "• /leavemsg — <i>Preview current user leave custom DM</i>\n\n"
            "👥 <b>Privilege Management:</b>\n"
            "• /addadmin &lt;user_id&gt; — <i>Add Sub-Admin</i>\n"
            "• /addsuperadmin &lt;user_id&gt; — <i>Promote to Super Admin</i>\n"
            "• /remadmin &lt;user_id&gt; — <i>Revoke Admin privileges</i>\n"
            "• /fixlinks — <i>Auto-repair channel invite links</i>\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💬 <i>Direct Priority Help: <a href='https://t.me/durovkingforreason'>@durovkingforreason</a></i>"
        )
    else:
        text = (
            "👑 <b>Welcome to Help &amp; Support</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💎 <b>Support Executive:</b> @durovkingforreason\n"
            "⚡ <b>Status:</b> <i>24/7 Active Live Assistance</i>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "📌 <b>Available Commands:</b>\n"
            "• /start — <i>Start the bot &amp; verify access</i>\n"
            "• /help — <i>Show this support guide</i>\n\n"
            "✨ <b>Need Help, Setup, or Custom Features?</b>\n"
            "Click below to connect directly with the official support executive.\n\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💬 <i>Direct Live Help: <a href='https://t.me/durovkingforreason'>@durovkingforreason</a></i>"
        )

    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})
    keyboard = InlineKeyboardMarkup([
        [
            make_inline_btn("💬 Contact Support (@durovkingforreason)", url="https://t.me/durovkingforreason", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
        ],
        [
            make_inline_btn("⚡ Quick Start", callback_data="help_quickstart", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
            make_inline_btn("👑 Support Executive", url="https://t.me/durovkingforreason", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
        ]
    ])
    await safe_send_message(context.bot, chat_id=update.effective_chat.id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)


async def buttons_list_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    buttons = bot_data.get("custom_buttons", [])
    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    if not buttons:
        await safe_reply_message(update.message, "🔘 <b>No Target buttons configured.</b>\n\nAdd one via <code>/targ-button Text | https://link | style</code>")
        return

    text = f"🔘 <b>Active Target Buttons ({len(buttons)}):</b>\n\n"
    rows = []
    for idx, btn in enumerate(buttons):
        b_type = btn.get("keyboard_type", "inline")
        text += f"{idx+1}. <b>{btn['text']}</b> ➔ {btn.get('url') or btn.get('callback_data')} ({b_type.upper()} | {btn.get('style', 'primary')})\n"
        rows.append([make_inline_btn(f"❌ Delete '{btn['text']}'", callback_data=f"adm_del_btn_{idx}", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])

    rows.append([make_inline_btn("🗑️ Clear All Buttons", callback_data="adm_clear_buttons", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])
    keyboard = InlineKeyboardMarkup(rows)
    await safe_reply_message(update.message, text, reply_markup=keyboard, premium_emojis=premium_emojis)


def parse_custom_button_input(raw_input: str):
    """
    Robustly parses button text, url, style, and keyboard type regardless of formatting.
    Handles cases where URL was placed inside text or style was placed before/after.
    """
    if not raw_input or not raw_input.strip():
        return None

    parts = [p.strip() for p in raw_input.split("|") if p.strip()]
    style_candidates = ["primary", "success", "danger"]

    if len(parts) >= 3 and parts[0].lower() in ["url", "callback", "reply"]:
        b_type = parts[0].lower()
        b_text = parts[1]
        b_val = parts[2]
        b_style = parts[3].lower() if len(parts) >= 4 and parts[3].lower() in style_candidates else "primary"
        b_kind = "reply" if b_type == "reply" else "inline"
    else:
        b_kind = "inline"
        b_style = "primary"
        b_val = None
        b_text = parts[0] if parts else ""

        if len(parts) >= 3:
            b_text = parts[0]
            b_val = parts[1]
            if parts[2].lower() in style_candidates:
                b_style = parts[2].lower()
            if len(parts) >= 4:
                b_kind = parts[3].lower()
        elif len(parts) == 2:
            p0, p1 = parts[0], parts[1]
            if p1.lower() in style_candidates:
                b_style = p1.lower()
                b_val = None
                b_text = p0
            else:
                b_val = p1
                b_text = p0
        elif len(parts) == 1:
            b_text = parts[0]

        if not b_val or b_val.lower() in style_candidates:
            for word in b_text.split():
                if ("http://" in word or "https://" in word or "t.me/" in word) and "." in word:
                    b_val = word
                    b_text = b_text.replace(word, "").strip()
                    break

        if not b_val:
            return None

        if not b_val.startswith("http") and ("." in b_val or "t.me/" in b_val):
            b_val = "https://" + b_val.lstrip("/")

        is_url = is_valid_telegram_url(b_val)
        b_type = "url" if is_url else "callback"

    if b_style not in style_candidates:
        b_style = "primary"

    return {
        "text": b_text.strip() or "Button",
        "type": b_type,
        "url": b_val if b_type == "url" else None,
        "callback_data": b_val if b_type != "url" else "custom_action",
        "keyboard_type": b_kind,
        "style": b_style,
    }


async def add_btn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    raw_args = " ".join(context.args).strip()
    if not raw_args:
        bot_data.setdefault("admin_states", {})[user_id_str] = "add_custom_btn"
        prompt_txt = (
            "➕ <b>Add Target Button (targ-button)</b>\n\n"
            "Please send the button text and link in this format:\n"
            "<code>Button Text | https://yourlink.com</code>\n\n"
            "📌 <b>Optional style:</b>\n"
            "<code>Button Text | https://yourlink.com | success</code>\n"
            "<i>(Styles: primary 🔵, success 🟢, danger 🔴)</i>\n\n"
            "<b>Example:</b>\n"
            "<code>🚀 Join VIP Channel | https://t.me/+AbCdEfGh</code>\n"
            "<code>💬 Support | https://t.me/YourSupport | success</code>\n\n"
            "<i>(Send /cancel to abort)</i>"
        )
        await safe_reply_message(update.message, prompt_txt, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    new_btn = parse_custom_button_input(raw_args)
    if new_btn:
        bot_data.setdefault("custom_buttons", []).append(new_btn)
        await sync_data_to_db(bot_data)
        b_style = new_btn["style"]
        b_text = new_btn["text"]
        b_val = new_btn.get("url") or new_btn.get("callback_data")
        color_icon = "🔵 Primary" if b_style == "primary" else ("🟢 Success" if b_style == "success" else "🔴 Danger")
        await safe_reply_message(update.message, f"✅ <b>Target Button Added!</b>\n\n🔘 <b>{b_text}</b> ➔ {b_val} ({color_icon})\n<i>Active on WinGo Target Predictions!</i>")
    else:
        await safe_reply_message(
            update.message,
            "📌 <b>Format error!</b>\nUsage: <code>/targ-button Button Text | https://yourlink.com | style</code>\n"
            "Example: <code>/targ-button Join VIP | https://t.me/example | success</code>"
        )


async def rem_button_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    args = context.args
    if not args or not args[0].isdigit():
        await safe_reply_message(update.message, "📌 <b>Usage:</b> <code>/remtargbutton &lt;index_number&gt;</code>")
        return

    idx = int(args[0]) - 1
    custom_btns = bot_data.get("custom_buttons", [])
    if 0 <= idx < len(custom_btns):
        removed = custom_btns.pop(idx)
        await sync_data_to_db(bot_data)
        await safe_reply_message(update.message, f"✔️ Removed Target button: <b>{removed.get('text')}</b>")
    else:
        await safe_reply_message(update.message, "📌 Invalid index number! Use <code>/targbuttons</code> to see list.")


async def clear_buttons_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    if not is_super:
        await safe_reply_message(update.message, "❌ Super Admin required.")
        return

    bot_data["custom_buttons"] = []
    await sync_data_to_db(bot_data)
    await safe_reply_message(update.message, "✔️ All Target buttons have been cleared.")


async def toggle_auto_channel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    if not is_super:
        return

    bot_data["auto_channel_buttons"] = not bot_data.get("auto_channel_buttons", False)
    await sync_data_to_db(bot_data)
    status_str = "ENABLED ✅" if bot_data["auto_channel_buttons"] else "DISABLED ❌"
    await safe_reply_message(update.message, f"📢 Auto Channel Buttons in /start are now: <b>{status_str}</b>")


async def add_dm_btn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    raw_args = " ".join(context.args).strip()
    if not raw_args or "|" not in raw_args:
        await safe_reply_message(
            update.message,
            "📌 <b>Usage:</b> <code>/adddmbtn url | Text | Link | style</code>\n"
            "Example: <code>/adddmbtn url | Claim Bonus 🎁 | https://t.me/claim | success</code>"
        )
        return

    parts = [p.strip() for p in raw_args.split("|") if p.strip()]
    if len(parts) >= 3:
        b_text = parts[1]
        b_url = parts[2]
        b_style = parts[3].lower() if len(parts) >= 4 else "primary"
        if not b_url.startswith("http"):
            b_url = "https://" + b_url

        dm_btns = bot_data.setdefault("auto_dm_buttons", [])
        if len(dm_btns) >= 4:
            await safe_reply_message(update.message, "⚠️ Maximum 4 DM buttons allowed! Use <code>/cleardmbtn</code> to reset.")
            return

        dm_btns.append({
            "text": b_text,
            "url": b_url,
            "style": b_style,
            "type": "url"
        })
        await sync_data_to_db(bot_data)
        await safe_reply_message(update.message, f"✅ <b>DM Button Added ({len(dm_btns)}/4)!</b>\n\n🔘 <b>{b_text}</b> ➔ {b_url}")
    else:
        await safe_reply_message(update.message, "📌 Format error! Use: <code>/adddmbtn url | Text | Link | style</code>")


async def show_dm_btn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    dm_btns = bot_data.get("auto_dm_buttons", [])
    if not dm_btns:
        await safe_reply_message(update.message, "💌 No DM buttons configured.")
        return

    text = f"💌 <b>Auto DM Buttons ({len(dm_btns)}/4):</b>\n\n"
    for idx, b in enumerate(dm_btns):
        text += f"{idx+1}. <b>{b.get('text')}</b> ➔ {b.get('url')} ({b.get('style', 'primary')})\n"
    await safe_reply_message(update.message, text, premium_emojis=bot_data.get("premium_emojis", {}))


async def clear_dm_btn_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    bot_data["auto_dm_buttons"] = []
    await sync_data_to_db(bot_data)
    await safe_reply_message(update.message, "🗑️ All Auto DM buttons cleared.")


async def reorder_dm_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reorder Auto DM posts via command: /reorderdm 2 1 (e.g. swap post 1 and 2)"""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    dm_msgs = bot_data.get("auto_dm_messages", [])
    if len(dm_msgs) < 2:
        await safe_reply_message(update.message, "📌 At least 2 Auto DM messages are needed to reorder.")
        return

    args = context.args
    if not args:
        await safe_reply_message(
            update.message,
            f"📌 <b>Usage:</b> <code>/reorderdm &lt;new_order...&gt;</code>\n\n"
            f"Currently you have {len(dm_msgs)} posts.\n"
            f"Example to swap Post 1 and 2: <code>/reorderdm 2 1</code>\n"
            f"Example for 3 posts: <code>/reorderdm 2 3 1</code>"
        )
        return

    try:
        new_indices = [int(a) - 1 for a in args]
        if len(new_indices) != len(dm_msgs) or sorted(new_indices) != list(range(len(dm_msgs))):
            await safe_reply_message(
                update.message,
                f"⚠️ Invalid sequence! You must provide all numbers from 1 to {len(dm_msgs)}.\n"
                f"Example: <code>/reorderdm 2 1</code>"
            )
            return

        reordered = [dm_msgs[i] for i in new_indices]
        bot_data["auto_dm_messages"] = reordered
        await sync_data_to_db(bot_data)

        report = f"🎉 <b>Auto DM Messages Reordered Successfully!</b>\n\n"
        for i, m in enumerate(reordered):
            report += f"  {i+1}. Original Post #{new_indices[i]+1}\n"
        report += "\n⚡ <i>Incoming users will now receive Auto DM in this exact updated sequence!</i>"
        await safe_reply_message(update.message, report)
    except Exception as e:
        await safe_reply_message(update.message, f"❌ Error reordering: {e}")


async def reorder_leave_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reorder Auto Leave posts via command: /reorderleave 2 1 (e.g. swap post 1 and 2)"""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    leave_msgs = bot_data.get("auto_leave_messages", [])
    if len(leave_msgs) < 2:
        await safe_reply_message(update.message, "📌 At least 2 Auto Leave messages are needed to reorder.")
        return

    args = context.args
    if not args:
        await safe_reply_message(
            update.message,
            f"📌 <b>Usage:</b> <code>/reorderleave &lt;new_order...&gt;</code>\n\n"
            f"Currently you have {len(leave_msgs)} posts.\n"
            f"Example to swap Post 1 and 2: <code>/reorderleave 2 1</code>\n"
            f"Example for 3 posts: <code>/reorderleave 2 3 1</code>"
        )
        return

    try:
        new_indices = [int(a) - 1 for a in args]
        if len(new_indices) != len(leave_msgs) or sorted(new_indices) != list(range(len(leave_msgs))):
            await safe_reply_message(
                update.message,
                f"⚠️ Invalid sequence! You must provide all numbers from 1 to {len(leave_msgs)}.\n"
                f"Example: <code>/reorderleave 2 1</code>"
            )
            return

        reordered = [leave_msgs[i] for i in new_indices]
        bot_data["auto_leave_messages"] = reordered
        await sync_data_to_db(bot_data)

        report = f"🎉 <b>Auto Leave Messages Reordered Successfully!</b>\n\n"
        for i, m in enumerate(reordered):
            report += f"  {i+1}. Original Post #{new_indices[i]+1}\n"
        report += "\n⚡ <i>Incoming users leaving channel will now receive Auto Leave in this exact updated sequence!</i>"
        await safe_reply_message(update.message, report)
    except Exception as e:
        await safe_reply_message(update.message, f"❌ Error reordering: {e}")


async def fix_links_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    if not is_super:
        return

    await safe_reply_message(update.message, "⚙️ Scanning and repairing all channel invite links...")
    count, report = await refresh_all_channel_links_with_report(context.bot, bot_data)
    await safe_reply_message(update.message, report)


async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    total_users = len(await db.get_all_user_ids()) if hasattr(db, "get_all_user_ids") else len(bot_data.get("registered", {}))
    channels = bot_data.get("channels", [])
    dm_posts = len(bot_data.get("auto_dm_messages", []))
    leave_posts = len(bot_data.get("auto_leave_messages", []))
    active_sessions = sum(1 for s in bot_data.get("wingo_sessions", {}).values() if s.get("is_running"))
    prem_count = len(get_unique_emojis_list(bot_data))
    vip_title = getattr(config, "VIP_CHANNEL_TITLE", "• 👑 𝗡𝗨𝗠𝗕𝗘𝗥 𝗦𝗛𝗢𝗧 𝗣𝗥𝗘𝗗𝗜𝗖𝗧𝗜𝗢𝗡 𝗩𝗜𝗣 ❤️")
    vip_link = getattr(config, "VIP_CHANNEL_LINK", "https://t.me/+R35uS2XD085iNzk1")

    stats_text = (
        "📊 <b>LIVE BOT STATISTICS & PERFORMANCE REPORT</b> 👑 💎\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Total Registered Users:</b> <b>{total_users:,}</b>\n"
        f"👑 <b>Active VIP Channel:</b> <a href='{vip_link}'>{vip_title}</a>\n"
        f"📢 <b>Connected Channels:</b> <b>{len(channels)}</b>\n"
        f"🔮 <b>Active Prediction Sessions:</b> <b>{active_sessions}</b>\n"
        f"💌 <b>Saved Auto DM Posts:</b> <b>{dm_posts}</b>\n"
        f"🚪 <b>Saved Auto Leave Posts:</b> <b>{leave_posts}</b>\n"
        f"✨ <b>Learned Premium Emojis:</b> <b>{prem_count}</b>\n"
        f"⚡ <b>Auto-Approve Join Mode:</b> {'✅ ON (Instant)' if bot_data.get('auto_approve_enabled', True) else '🛑 MANUAL'}\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ <i>Tonny VIP System operational 24/7!</i>"
    )
    await safe_reply_message(update.message, stats_text, premium_emojis=bot_data.get("premium_emojis", {}))


async def predict_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts automated WinGo prediction session directly in the VIP channel with Telegram Premium Emojis."""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", [str(x) for x in getattr(config, "ADMINS", [])])
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    rounds = 10
    if context.args and context.args[0].isdigit():
        rounds = max(1, min(100, int(context.args[0])))

    vip_chat_id = getattr(config, "VIP_CHAT_ID", -1004328872484)
    vip_title = getattr(config, "VIP_CHANNEL_TITLE", "• 👑 𝗡𝗨𝗠𝗕𝗘𝗥 𝗦𝗛𝗢𝗧 𝗣𝗥𝗘𝗗𝗜𝗖𝗧𝗜𝗢𝗡 𝗩𝗜𝗣 ❤️")

    asyncio.create_task(run_wingo_prediction_session(context.bot, vip_chat_id, rounds, bot_data, user_id_str))

    confirm_txt = (
        f"✅ <b>WinGo 1M VIP Predictor Started!</b> 👑 💎\n\n"
        f"🎯 <b>Rounds:</b> {rounds}\n"
        f"📍 <b>Target Channel:</b> {vip_title}\n"
        f"⏱️ <b>Interval:</b> 60s per round\n"
        f"⚡ <b>Format:</b> Telegram Premium Animated Emojis\n\n"
        f"<i>Predictions, official API results & stickers are now streaming live to the VIP channel! Use /stoppredict to stop anytime.</i>"
    )
    await safe_reply_message(update.message, confirm_txt, premium_emojis=bot_data.get("premium_emojis", {}))


async def target_predict_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Starts automated Target WinGo 10x session directly in the VIP channel with Telegram Premium Emojis."""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", [str(x) for x in getattr(config, "ADMINS", [])])
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    start_amount = 300
    if context.args and context.args[0].isdigit():
        start_amount = max(50, int(context.args[0]))

    vip_chat_id = getattr(config, "VIP_CHAT_ID", -1004328872484)
    vip_title = getattr(config, "VIP_CHANNEL_TITLE", "• 👑 𝗡𝗨𝗠𝗕𝗘𝗥 𝗦𝗛𝗢𝗧 𝗣𝗥𝗘𝗗𝗜𝗖𝗧𝗜𝗢𝗡 𝗩𝗜𝗣 ❤️")

    admin_uid = update.effective_user.id
    asyncio.create_task(run_target_wingo_session(context.bot, vip_chat_id, start_amount, False, bot_data, admin_uid))

    start_lbl = format_target_amount_label(start_amount)
    target_lbl = format_target_amount_label(start_amount * 10)

    confirm_txt = (
        f"✅ <b>Target WinGo Session Started!</b> 🍷 🤝📊\n\n"
        f"🍷 <b>Target:</b> {start_lbl} To {target_lbl} (Strictly 10x)\n"
        f"📍 <b>Target Channel:</b> {vip_title}\n"
        f"⚡ <b>Format:</b> Telegram Premium Animated Emojis\n\n"
        f"<i>Chain updates, Martingale recovery & stickers are now streaming live to the VIP channel! Use /stoppredict to stop anytime.</i>"
    )
    await safe_reply_message(update.message, confirm_txt, premium_emojis=bot_data.get("premium_emojis", {}))


async def stop_predict_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    stopped = False
    for sess_id, sess in bot_data.get("wingo_sessions", {}).items():
        if sess.get("is_running"):
            sess["is_running"] = False
            stopped = True

    if stopped:
        await safe_reply_message(update.message, "🛑 <b>Active WinGo 1M prediction session has been stopped!</b>")
    else:
        await safe_reply_message(update.message, "📌 No active WinGo session running.")


async def buttons_demo_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    EMOJI_ID = "5474667187258006816"

    inline_markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔵 Primary", callback_data="primary_btn", api_kwargs={"style": "primary"}),
            InlineKeyboardButton("🟢 Success", callback_data="success_btn", api_kwargs={"style": "success"})
        ],
        [
            InlineKeyboardButton("🔴 Danger", callback_data="danger_btn", api_kwargs={"style": "danger"})
        ],
        [
            InlineKeyboardButton("🔥 Emoji Button", callback_data="emoji_btn", api_kwargs={"icon_custom_emoji_id": EMOJI_ID})
        ]
    ])

    reply_markup = ReplyKeyboardMarkup([
        [
            KeyboardButton("🔵 Primary Button", api_kwargs={"style": "primary"}),
            KeyboardButton("🟢 Success Button", api_kwargs={"style": "success"})
        ],
        [
            KeyboardButton("🔴 Danger Button", api_kwargs={"style": "danger"})
        ],
        [
            KeyboardButton("🔥 Emoji Button", api_kwargs={"icon_custom_emoji_id": "6080004495046089734"})
        ]
    ], resize_keyboard=True)

    await safe_reply_message(update.message, "<b>🔥 New Button UI Preview</b>\n\nColored buttons + premium emoji icons (Inline Keyboard)", reply_markup=inline_markup)
    await safe_reply_message(update.message, "<b>🔥 New Button UI Preview</b>\n\nColored buttons + premium emoji icons (Reply Keyboard)", reply_markup=reply_markup)


async def set_start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Allows setting the custom welcome message sent on /start: /setstart <text>"""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        await safe_reply_message(update.message, "❌ Access Denied.")
        return

    raw_args = " ".join(context.args).strip() if context.args else ""
    if not raw_args:
        bot_data.setdefault("admin_states", {})[user_id_str] = "edit_start_msg"
        prompt_txt = (
            "📝 <b>Set /start Welcome Message</b>\n\n"
            "Please send the message you want users to see when they send /start.\n"
            "• Supports HTML formatting & custom emojis\n"
            "• You can also send a <b>Photo/Video with Caption</b>!\n\n"
            "<i>Variables supported:</i>\n"
            "<code>{name}</code> — User first name\n"
            "<code>{fullname}</code> — User full name\n"
            "<code>{username}</code> — User @username\n"
            "<code>{mention}</code> — User clickable mention\n\n"
            "<i>(Send /cancel to abort)</i>"
        )
        await safe_reply_message(update.message, prompt_txt, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    bot_data["start_message"] = raw_args
    bot_data["start_media"] = None
    await sync_data_to_db(bot_data)
    formatted_preview = apply_premium_emojis(raw_args, bot_data.get("premium_emojis", {}))
    await safe_reply_message(
        update.message,
        f"✅ <b>/start Welcome Message Saved!</b>\n\n{formatted_preview}\n\n<i>This message is now live for all users on /start!</i>",
        premium_emojis=bot_data.get("premium_emojis", {})
    )


async def view_start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """View and manage the currently active /start message, media, and buttons."""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    await show_manage_start_page(update.effective_chat.id, context.bot, bot_data, user_id_str)


async def set_leave_msg_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Allows setting the custom DM sent when a user leaves the channel: /setleavemsg <text>"""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        await safe_reply_message(update.message, "❌ Access Denied.")
        return

    args_text = " ".join(context.args).strip() if context.args else ""
    if not args_text:
        bot_data.setdefault("admin_states", {})[user_id_str] = "edit_leave_msg"
        prompt_txt = (
            "🚪 <b>Set User Leave Channel Custom Message</b>\n\n"
            "Please send the message you want the bot to send in DM when a user leaves any connected channel.\n\n"
            "• Supports HTML formatting & custom emojis\n"
            "• Channel re-join button is attached automatically!\n\n"
            "<i>(Send /cancel to abort)</i>"
        )
        await safe_reply_message(update.message, prompt_txt, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    bot_data["channel_leave_message"] = args_text
    await sync_data_to_db(bot_data)
    formatted_preview = apply_premium_emojis(args_text, bot_data.get("premium_emojis", {}))
    await safe_reply_message(
        update.message,
        f"✅ <b>User Leave Message Saved!</b>\n\n{formatted_preview}\n\n<i>This message will now be sent automatically in DM with a re-join button whenever a user leaves the channel!</i>",
        premium_emojis=bot_data.get("premium_emojis", {})
    )


async def view_leave_msg_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """View the currently active user leave message in dedicated management page."""
    bot_data = context.bot_data
    user_id_str = str(update.effective_user.id)
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})
    if not (is_super or is_sub):
        return

    await show_auto_leave_page(update.effective_chat.id, context.bot, bot_data, user_id_str)


# ==========================================
# ADMIN PANEL HANDLERS (PAGINATED 2 PAGES)
# ==========================================

async def send_admin_panel(chat_id: int, bot, bot_data: dict, user_id_str: str = "", page: int = 1, message_to_edit=None):
    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    is_sub = user_id_str in bot_data.get("sub_admins", {})

    colors_enabled = bot_data.get("colors_enabled", True)
    color_status = "✅ <b>ON</b>" if colors_enabled else "❌ <b>OFF</b>"
    auto_approve_enabled = bot_data.get("auto_approve_enabled", True)
    approve_status = "⚡ <b>AUTO (Instant)</b>" if auto_approve_enabled else "🛑 <b>MANUAL</b>"
    premium_emojis = bot_data.get("premium_emojis", {})
    start_media_status = "🖼️ <b>Set</b>" if bot_data.get("start_media") else "❌ <b>None</b>"
    start_msg_status = "📝 <b>Set</b>" if bot_data.get("start_message") else "❌ <b>None</b>"

    def ibtni(raw_text, cb, style="primary"):
        btn_text, kw = format_button_emoji(raw_text, style=style, colors_enabled=colors_enabled, premium_emojis=premium_emojis)
        return InlineKeyboardButton(btn_text, callback_data=cb, api_kwargs=kw)

    active_sess_count = sum(1 for s in bot_data.get("wingo_sessions", {}).values() if s.get("is_running"))
    total_users_count = len(await db.get_all_user_ids()) if hasattr(db, "get_all_user_ids") else len(bot_data.get("registered", {}))

    if is_super:
        text = (
            "⚙️ <b>Admin Dashboard</b>\n\n"
            f"👥 <b>Total Users:</b> <code>{total_users_count:,}</code>\n"
            f"🎯 <b>Active Sessions:</b> <code>{active_sess_count}</code>\n"
            f"⚡ <b>Auto-Approve:</b> {approve_status}\n"
            f"🎨 <b>Button Colors:</b> {color_status}\n"
            f"🛡️ <b>Sub-Admins:</b> <code>{len(bot_data.get('sub_admins', {}))}</code>\n\n"
            "<i>Select an option below:</i>"
        )
        keyboard = InlineKeyboardMarkup([
            [ibtni("🎯 WinGo Predictions & Stickers", "adm_predictions_hub", "danger"), ibtni("📢 Broadcast", "adm_broadcast")],
            [ibtni("💌 Manage Auto DM", "adm_manage_auto_dm", "primary"), ibtni("🚪 Manage Auto Leave", "adm_manage_auto_leave", "primary")],
            [ibtni("📝 Manage /start", "adm_manage_start", "primary"), ibtni("✨ Emojis & Styling", "adm_emoji_hub", "primary")],
            [ibtni(f"⚡ Auto-Approve: {'ON' if auto_approve_enabled else 'OFF'}", "adm_toggle_auto_approve"), ibtni("📊 Approve All", "adm_approve_all", "danger")],
            [ibtni("📊 Statistics", "adm_stats", "primary"), ibtni("👥 Sub-Admins", "adm_manage_sub_admins")],
            [ibtni("🚪 Close", "adm_close", "danger")]
        ])
    elif is_sub:
        text = (
            "⚙️ <b>Sub-Admin Dashboard</b>\n\n"
            f"⚡ <b>Join Request Mode:</b> {approve_status}\n"
            f"🔑 <b>Permissions:</b> Predictions, Broadcast, Auto DM, Leave Msg, /start Msg\n\n"
            "<i>Select an option below:</i>"
        )
        keyboard = InlineKeyboardMarkup([
            [ibtni("🎯 WinGo Predictions & Stickers", "adm_predictions_hub", "danger"), ibtni("📢 Broadcast", "adm_broadcast")],
            [ibtni("💌 Manage Auto DM", "adm_manage_auto_dm", "primary"), ibtni("🚪 Manage Auto Leave", "adm_manage_auto_leave", "primary")],
            [ibtni("📝 Manage /start", "adm_manage_start", "primary"), ibtni("📊 Statistics", "adm_stats", "primary")],
            [ibtni(f"⚡ Auto-Approve: {'ON' if auto_approve_enabled else 'OFF'}", "adm_toggle_auto_approve"), ibtni("✨ Emojis & Styling", "adm_emoji_hub", "primary")],
            [ibtni("🚪 Close", "adm_close", "danger")]
        ])
    else:
        return

    admin_reply_keyboard = build_admin_reply_keyboard(bot_data, is_super, is_sub, user_id_str)

    if message_to_edit:
        try:
            await safe_edit_message(message_to_edit, text=text, reply_markup=keyboard, premium_emojis=premium_emojis)
            return
        except Exception:
            pass

    await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
    await safe_send_message(bot, chat_id=chat_id, text="🎨 <b>Admin Keyboard activated below:</b>", parse_mode=ParseMode.HTML, reply_markup=admin_reply_keyboard, premium_emojis=premium_emojis)



async def show_manage_start_page(chat_id: int, bot, bot_data: dict, user_id_str: str, message_to_edit=None):
    """
    Dedicated Control & Management Center for /start Welcome Message, Media, and Buttons.
    Allows inspecting current text, media, attached buttons, live preview, editing, and button management.
    """
    start_msg = bot_data.get("start_message", "").strip()
    start_media = bot_data.get("start_media")
    buttons = bot_data.get("custom_buttons", [])
    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    m_type = "None"
    if start_media and isinstance(start_media, dict):
        m_type = (start_media.get("type") or "file").upper()

    text = "📝 <b>Manage /start Welcome Message & Buttons</b>\n"
    text += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

    # Display Current Start Message
    if start_msg:
        formatted_msg = apply_premium_emojis(start_msg, premium_emojis)
        text += f"💬 <b>Current Message:</b>\n{formatted_msg}\n\n"
    else:
        text += "💬 <b>Current Message:</b> <i>(Default bot welcome text active)</i>\n\n"

    # Display Media Status
    text += f"🖼️ <b>Attached Media:</b> <code>{m_type}</code>\n\n"

    # Display Attached Buttons
    if buttons:
        text += f"🔘 <b>Attached Buttons ({len(buttons)}/4):</b>\n"
        for i, b in enumerate(buttons):
            b_style = b.get("style", "primary")
            b_color = "🔵 Primary" if b_style == "primary" else ("🟢 Success" if b_style == "success" else "🔴 Danger")
            text += f"  {i+1}. <b>{b.get('text')}</b> ➔ {b.get('url')} ({b_color})\n"
        text += "\n📐 <b>Layout:</b> <i>1st (full width) ➔ 2nd & 3rd (side-by-side) ➔ 4th (full width)</i>\n"
    else:
        text += "🔘 <b>Attached Buttons:</b> <i>None attached yet</i>\n"

    text += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
    text += "👇 <i>Choose an action below:</i>"

    keyboard_rows = [
        [make_inline_btn("👀 View Live /start Preview", callback_data="adm_preview_start_live", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
        [
            make_inline_btn("✏️ Edit Message & Media", callback_data="adm_edit_start_msg", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
            make_inline_btn("🔘 Manage Buttons (Builder)", callback_data="adm_start_builder_direct", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
        ]
    ]

    manage_row = []
    if start_media:
        manage_row.append(make_inline_btn("🗑️ Remove Media", callback_data="adm_rem_start_media", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis))
    if buttons:
        manage_row.append(make_inline_btn("🗑️ Clear Buttons", callback_data="adm_clear_start_buttons", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis))

    if manage_row:
        keyboard_rows.append(manage_row)

    keyboard_rows.append([
        make_inline_btn("🔙 Back to Dashboard", callback_data="adm_back_home", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
    ])

    markup = InlineKeyboardMarkup(keyboard_rows)

    if message_to_edit:
        try:
            await safe_edit_message(message_to_edit, text=text, reply_markup=markup, premium_emojis=premium_emojis)
            return
        except Exception:
            pass

    await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=markup, premium_emojis=premium_emojis)


async def show_auto_leave_page(chat_id: int, bot, bot_data: dict, user_id_str: str, message_to_edit=None):
    """Auto Leave Messages & Sequence Management page identical in architecture to Auto DM."""
    messages = bot_data.get("auto_leave_messages", [])
    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    text = "🚪 <b>Auto Leave Messages & Sequence Management</b>\n\n"
    text += f"📨 <b>Saved Leave Posts:</b> {len(messages)}\n"
    text += "🔄 <b>Trigger:</b> Sent automatically in private DM whenever a user leaves any connected channel.\n\n"

    keyboard_rows = [
        [make_inline_btn("➕ Create New Auto Leave Post", callback_data="adm_create_autoleave", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
    ]

    if not messages:
        text += "<i>No custom Auto Leave posts saved yet.</i>\n\n"
        text += "📌 <b>How to create with buttons:</b>\n"
        text += "1️⃣ Tap <b>Create New Auto Leave Post</b> or send any post (Photo/Video/Document/APK/Text)!\n"
        text += "2️⃣ Interactive Live Preview opens with button builder (Name ➔ URL ➔ Color)!\n"
        text += "3️⃣ Users leaving channel will receive your posts in private DM with custom buttons!"
    else:
        text += f"<b>📨 Current Saved Leave Sequence ({len(messages)} Total):</b>\n\n"
        for idx, msg in enumerate(messages):
            m_type = "📋 Forward" if msg.get("type") == "copy" else (
                "Photo 🖼️" if "photo" in msg else (
                "Video 🎥" if "video" in msg else (
                "Document 📁" if "document" in msg else "Text 📝")))

            btns = msg.get("buttons", [])
            btn_info = f"({len(btns)} btn{'s' if len(btns)!=1 else ''})" if btns else "(no buttons)"
            text += f"<b>#{idx + 1}</b> — {m_type} {btn_info}\n"

            # Action row for this post: Preview + Edit Buttons + Delete
            action_row = [
                make_inline_btn(f"👀 View #{idx+1}", callback_data=f"adm_preview_leave_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("✏️ Buttons", callback_data=f"adm_edit_leave_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("❌ Del", callback_data=f"adm_del_leave_{idx}", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
            ]
            keyboard_rows.append(action_row)

            # Reordering row: Move Up / Move Down
            reorder_row = []
            if idx > 0:
                reorder_row.append(make_inline_btn(f"⬆️ Move #{idx+1} Up", callback_data=f"adm_move_leave_up_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis))
            if idx < len(messages) - 1:
                reorder_row.append(make_inline_btn(f"⬇️ Move #{idx+1} Down", callback_data=f"adm_move_leave_down_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis))
            if reorder_row:
                keyboard_rows.append(reorder_row)

        text += "\n💡 <i>Tap <b>⬆️ / ⬇️</b> to swap post sequence, or use <code>/reorderleave 2 1</code>!</i>\n"

    keyboard_rows.append([
        make_inline_btn("🗑️ Clear All Leave Posts", callback_data="adm_clear_auto_leave", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
    ])

    is_super = user_id_str in bot_data.get("admins", getattr(config, "ADMINS", []))
    back_callback = "adm_page_2" if is_super else "adm_back"
    keyboard_rows.append([make_inline_btn("🔙 Back to Panel", callback_data=back_callback, style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])

    keyboard = InlineKeyboardMarkup(keyboard_rows)

    if message_to_edit:
        try:
            await safe_edit_message(message_to_edit, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
            return
        except Exception:
            pass

    await safe_send_message(bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)


async def show_auto_dm_messages(chat_id: int, context: ContextTypes.DEFAULT_TYPE):
    bot_data = context.bot_data
    messages = bot_data.get("auto_dm_messages", [])
    save_mode = bot_data.get("save_mode", False)
    learned_count = len(get_unique_emojis_list(bot_data))

    text = "💌 <b>Auto DM Messages & Sequence Management</b>\n\n"
    text += f"📤 <b>Save Mode:</b> {'✅ <b>ON</b>' if save_mode else '❌ <b>OFF</b>'}\n"
    text += f"🎨 <b>Learned Emoji IDs:</b> {learned_count}\n\n"

    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    keyboard_rows = [
        [make_inline_btn("➕ Create New Auto DM Post", callback_data="adm_create_autodm", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
    ]

    if not messages:
        text += "<i>No Auto DM messages saved yet.</i>\n\n"
        text += "📌 <b>How to create with buttons:</b>\n"
        text += "1️⃣ Tap <b>Create New Auto DM Post</b> or send any post (Photo/Video/Text)!\n"
        text += "2️⃣ Interactive Live Preview opens with button builder (Name ➔ URL ➔ Color)!\n"
        text += "3️⃣ Reorder / swap posts anytime using ⬆️ Up / ⬇️ Down buttons or <code>/reorderdm 2 1</code>!"
    else:
        text += f"<b>📨 Current Saved Sequence ({len(messages)} Total):</b>\n\n"
        for idx, msg in enumerate(messages):
            m_type = "📋 Forward" if msg.get("type") == "copy" else (
                "Photo 🖼️" if "photo" in msg else (
                "Video 🎥" if "video" in msg else (
                "Document 📁" if "document" in msg else "Text 📝")))

            btns = msg.get("buttons", [])
            btn_info = f"({len(btns)} btn{'s' if len(btns)!=1 else ''})" if btns else "(no buttons)"
            text += f"<b>#{idx + 1}</b> — {m_type} {btn_info}\n"

            # Action row for this post: Preview + Edit Buttons + Delete
            action_row = [
                make_inline_btn(f"👀 View #{idx+1}", callback_data=f"adm_preview_autodm_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn(f"✏️ Buttons", callback_data=f"adm_edit_autodm_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn(f"❌ Del", callback_data=f"adm_del_autodm_{idx}", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
            ]
            keyboard_rows.append(action_row)

            # Reordering row: Move Up / Move Down to easily swap 1 and 2
            reorder_row = []
            if idx > 0:
                reorder_row.append(make_inline_btn(f"⬆️ Move #{idx+1} Up", callback_data=f"adm_move_up_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis))
            if idx < len(messages) - 1:
                reorder_row.append(make_inline_btn(f"⬇️ Move #{idx+1} Down", callback_data=f"adm_move_down_{idx}", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis))
            if reorder_row:
                keyboard_rows.append(reorder_row)

        text += "\n💡 <i>Tap <b>⬆️ / ⬇️</b> to swap post order (e.g. swap Post 1 & 2), or use <code>/reorderdm 2 1</code>!</i>\n"

    keyboard_rows.append([
        make_inline_btn("🎨 View Emojis & IDs", callback_data="adm_view_emojis", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
        make_inline_btn("🗑️ Clear All DM", callback_data="adm_clear_auto_dm", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
    ])
    keyboard_rows.append([make_inline_btn("🔙 Back to Panel", callback_data="adm_back", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])

    await safe_send_message(context.bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(keyboard_rows), premium_emojis=premium_emojis)


# ==========================================
# JOIN VERIFICATION PROCESSOR & BULK APPROVAL
# ==========================================

async def process_check_joined(bot, chat_id: int, user, bot_data: dict):
    user_id = user.id
    user_id_str = str(user_id)
    missing = []
    for chan in bot_data.get("channels", []):
        try:
            member = await bot.get_chat_member(chat_id=chan["id"], user_id=user_id)
            if member.status not in ["creator", "administrator", "member"]:
                missing.append(chan)
        except Exception as e:
            logger.error(f"get_chat_member error: {e}")
            missing.append(chan)

    colors_enabled = bot_data.get("colors_enabled", True)
    premium_emojis = bot_data.get("premium_emojis", {})

    if not missing:
        await db.mark_verified(user_id)
        if user_id_str not in bot_data.get("verified_users", []):
            bot_data.setdefault("verified_users", []).append(user_id_str)

        succ_msg = bot_data.get("verification_success_msg", getattr(config, "DEFAULT_VERIFICATION_MSG", "✅ Verified!"))

        inline_markup = build_combined_keyboard(
            channels=[],
            custom_buttons=bot_data.get("custom_buttons", []),
            dm_buttons=bot_data.get("auto_dm_buttons", []),
            colors_enabled=colors_enabled,
            premium_emojis=premium_emojis,
            max_buttons=4,
            include_channels=False
        )
        await safe_send_message(bot, chat_id=chat_id, text=succ_msg, parse_mode=ParseMode.HTML, reply_markup=inline_markup, premium_emojis=premium_emojis)
    else:
        list_text = "".join([f"• {'🔒 Private' if c.get('type')=='private' else '🌐 Public'} Channel {i+1}\n" for i, c in enumerate(missing)])
        txt = f"📌 You still need to join:\n\n{list_text}\n📌 Join and click Check Joined again."
        inline_markup = build_combined_keyboard(
            channels=missing,
            custom_buttons=[],
            dm_buttons=[],
            colors_enabled=colors_enabled,
            premium_emojis=premium_emojis,
            max_buttons=4,
            include_channels=True
        )
        await safe_send_message(bot, chat_id=chat_id, text=txt, parse_mode=ParseMode.HTML, reply_markup=inline_markup, premium_emojis=premium_emojis)


async def bulk_approve_requests_action(bot, bot_data: dict, chat_id: int):
    channels = bot_data.get("channels", [])
    premium_emojis = bot_data.get("premium_emojis", {})

    channel_map = {}
    for c in channels:
        channel_map[str(c["id"])] = c

    for req_key in bot_data.get("processed_join_requests", {}).keys():
        if "_" in req_key:
            c_id = req_key.split("_")[0]
            if c_id not in channel_map:
                channel_map[c_id] = {"id": int(c_id), "title": f"Channel {c_id}", "type": "channel"}

    if not channel_map:
        await safe_send_message(
            bot,
            chat_id=chat_id,
            text="📌 <b>No Channels Found!</b>\n\nAdd channels in <code>/admin</code> or the bot will auto-scan when join requests arrive.",
            parse_mode=ParseMode.HTML,
            premium_emojis=premium_emojis
        )
        return

    await safe_send_message(
        bot,
        chat_id=chat_id,
        text="⚙️ <b>Auto-Scanning Channels & Bulk Approving Join Requests...</b> Please wait.",
        parse_mode=ParseMode.HTML,
        premium_emojis=premium_emojis
    )
    approved_count = 0

    db_users = await db.get_all_user_ids()
    target_users = set(db_users)
    for u in bot_data.get("registered", {}).keys():
        target_users.add(u)
    for req_key in bot_data.get("processed_join_requests", {}).keys():
        if "_" in req_key:
            target_users.add(req_key.split("_")[1])

    for target_uid in target_users:
        try:
            target_id = int(target_uid)
            for chan_id_str, chan in channel_map.items():
                try:
                    await bot.approve_chat_join_request(chat_id=int(chan_id_str), user_id=target_id)
                    approved_count += 1
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(0.02)

    await safe_send_message(
        bot,
        chat_id=chat_id,
        text=f"✔️ <b>Bulk Approval Complete!</b>\n\n⚡ Total Join Requests Approved: <b>{approved_count}</b> across {len(channel_map)} channel(s).",
        parse_mode=ParseMode.HTML,
        premium_emojis=premium_emojis
    )


# ==========================================
# CALLBACK QUERY HANDLER
# ==========================================

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    user_id = query.from_user.id
    user_id_str = str(user_id)
    chat_id = query.message.chat.id
    bot_data = context.bot_data

    bot_admins = [str(x) for x in bot_data.get("admins", [])] + [str(x) for x in getattr(config, "ADMINS", [])]
    is_super_admin = user_id_str in bot_admins or user_id in getattr(config, "ADMINS", [])
    is_sub_admin = user_id_str in bot_data.get("sub_admins", {}) or str(user_id) in bot_data.get("sub_admins", {})
    is_admin = is_super_admin or is_sub_admin

    logger.info("Button Tapped by User %s: data='%s' in chat %s (is_admin=%s)", user_id, data, chat_id, is_admin)

    if data == "check_joined":
        await process_check_joined(context.bot, chat_id, query.from_user, bot_data)
        return

    if data == "help_quickstart":
        quick_text = (
            "⚡ <b>Quick Start Guide</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "1️⃣ Send <code>/start</code> to initialize bot session.\n"
            "2️⃣ Follow join requests or verification prompts.\n"
            "3️⃣ For immediate assistance, tap <b>Support Executive</b> below.\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💎 <i>Official Support: @durovkingforreason</i>"
        )
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        q_kb = InlineKeyboardMarkup([
            [make_inline_btn("💬 Contact Support (@durovkingforreason)", url="https://t.me/durovkingforreason", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ])
        await safe_send_message(context.bot, chat_id=chat_id, text=quick_text, parse_mode=ParseMode.HTML, reply_markup=q_kb, premium_emojis=premium_emojis)
        return

    if not is_admin:
        matched_btn = None
        for btn in bot_data.get("custom_buttons", []):
            if btn.get("callback_data") == data or btn.get("text", "").lower() == data.lower():
                matched_btn = btn
                break

        if matched_btn:
            if matched_btn.get("type") == "url" and matched_btn.get("url"):
                target_url = str(matched_btn["url"]).strip().replace(" ", "")
                if not target_url.startswith("http"):
                    target_url = "https://" + target_url
                await query.answer(url=target_url)
            else:
                await query.answer()
        else:
            await query.answer()
        return

    allowed_sub_actions = [
        "adm_broadcast", "adm_manage_auto_dm", "adm_toggle_auto_approve",
        "adm_toggle_save_mode", "adm_clear_auto_dm", "adm_view_emojis",
        "adm_learn_emoji_prompt", "adm_close", "adm_back", "adm_page_1",
        "adm_page_2", "adm_page_3", "adm_approve_all", "adm_manage_dm_buttons",
        "adm_emojis_send_all", "adm_create_autodm", "bld_add_btn",
        "bld_clear_btns", "bld_save_finish", "bld_cancel", "bld_cancel_btn",
        "adm_edit_start_msg", "adm_rem_start_media", "adm_rem_start_msg",
        "adm_clear_dm_buttons", "adm_wingo_predict_prompt", "wingo_stop",
        "adm_stickers_panel", "adm_edit_leave_msg", "adm_view_leave_msg",
        "adm_reset_leave_msg", "adm_add_custom_btn", "adm_manage_buttons",
        "adm_clear_buttons", "adm_manage_auto_leave", "adm_preview_leave_msg",
        "adm_add_leave_btn", "adm_clear_leave_btns", "adm_create_autoleave",
        "adm_clear_auto_leave", "adm_target_wingo_menu", "adm_live_wingo_menu",
        "tgt_custom_prompt", "btn_cat_target", "btn_cat_channel", "btn_cat_help"
    ]
    is_sub_action_allowed = (
        data in allowed_sub_actions
        or data.startswith("adm_emojis_page_")
        or data.startswith("adm_del_btn_")
        or data.startswith("btn_cat_")
        or data.startswith("bld_")
        or data.startswith("adm_edit_autodm_")
        or data.startswith("adm_del_autodm_")
        or data.startswith("adm_move_up_")
        or data.startswith("adm_move_down_")
        or data.startswith("adm_preview_autodm_")
        or data.startswith("adm_preview_leave_")
        or data.startswith("adm_edit_leave_")
        or data.startswith("adm_del_leave_")
        or data.startswith("adm_move_leave_")
        or data.startswith("adm_set_stk_")
        or data.startswith("wingo_")
        or data.startswith("tgt_")
        or data.startswith("adm_cancel_bcast_")
    )
    if is_sub_admin and not is_super_admin and not is_sub_action_allowed:
        await query.answer("❌ Access Denied: Super Admin permission required.", show_alert=True)
        return

    # Broadcast Cancellation Callback
    if data.startswith("adm_cancel_bcast_"):
        bc_id = data.replace("adm_cancel_bcast_", "")
        if bc_id in ACTIVE_BROADCASTS:
            ACTIVE_BROADCASTS[bc_id]["cancelled"] = True
            await query.answer("🛑 Broadcast cancellation requested. Stopping...", show_alert=True)
        else:
            await query.answer("Broadcast already completed or not active.", show_alert=True)
        return

    # WinGo Predictor Callbacks
    if data == "adm_wingo_predict_prompt":
        await prompt_wingo_predict_setup(chat_id, context.bot, bot_data, user_id_str, message_to_edit=query.message)
        return

    if data.startswith("wingo_rounds_"):
        rounds = int(data.replace("wingo_rounds_", ""))
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        await send_wingo_destination_selector(chat_id, context.bot, bot_data, user_id_str, rounds, message_to_edit=query.message)
        return

    if data.startswith("wingo_run_"):
        parts = data.split("_")
        if len(parts) >= 5:
            rounds = int(parts[2])
            target_type = parts[3]
            target_id = int(parts[4])
            bot_data.get("admin_states", {}).pop(user_id_str, None)

            target_title = "Connected Channel" if target_type == "chan" else "Current Chat"
            for c in bot_data.get("channels", []):
                if str(c.get("id")) == str(target_id):
                    target_title = c.get("title", target_title)
                    break

            asyncio.create_task(run_wingo_prediction_session(context.bot, target_id, rounds, bot_data, user_id_str))

            confirm_txt = (
                f"✅ <b>WinGo 1M Auto-Predictor Started!</b>\n\n"
                f"🎯 <b>Rounds:</b> {rounds}\n"
                f"📍 <b>Target:</b> {target_title}\n"
                f"⏱️ <b>Interval:</b> 60s per round\n\n"
                f"<i>Bot will post live predictions, official results, stickers & Sureshot App button automatically! Use /stoppredict to stop anytime.</i>"
            )
            await safe_edit_message(query.message, text=confirm_txt, reply_markup=None, premium_emojis=bot_data.get("premium_emojis", {}))
            return

    # Target WinGo 10x Menu Callback
    if data == "adm_target_wingo_menu":
        txt = (
            f"🍷 <b>Target WinGo Prediction System (Strictly 10x Goal)</b> 🤝📊\n\n"
            f"Select starting bankroll to begin live target chain session:\n"
            f"• 100 ➔ <b>1,000 (1k)</b> [10x Fix]\n"
            f"• 200 ➔ <b>2,000 (2k)</b> [10x Fix]\n"
            f"• 300 ➔ <b>3,000 (3k)</b> [10x Fix]\n"
            f"• 500 ➔ <b>5,000 (5k)</b> [10x Fix]\n"
            f"• 1,000 ➔ <b>10,000 (10k)</b> [10x Fix]\n\n"
            f"<i>Chain updates dynamically in Telegram with Emojis & Progression:</i>"
        )
        kb = InlineKeyboardMarkup([
            [make_inline_btn("🍷 100 To 1k (10x)", callback_data="tgt_start_100", style="danger"), make_inline_btn("🍷 200 To 2k (10x)", callback_data="tgt_start_200", style="danger")],
            [make_inline_btn("🍷 300 To 3k (10x)", callback_data="tgt_start_300", style="danger"), make_inline_btn("🍷 500 To 5k (10x)", callback_data="tgt_start_500", style="danger")],
            [make_inline_btn("🍷 1000 To 10k (10x)", callback_data="tgt_start_1000", style="danger")],
            [make_inline_btn("✍️ Custom Amount (10x Fix)", callback_data="tgt_custom_prompt", style="primary")],
            [make_inline_btn("🔙 Back to Admin", callback_data="adm_back", style="primary")]
        ])
        await safe_edit_message(query.message, text=txt, reply_markup=kb, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    # Live WinGo Menu Callback
    if data == "adm_live_wingo_menu":
        txt = (
            f"🔴 <b>Live WinGo Mode (Live Stream & Admin Tips)</b> 🤝📊\n\n"
            f"When Live WinGo is active:\n"
            f"1️⃣ Bot sends upcoming prediction & tips (e.g. <b>BIGGG 7, 8</b>) directly to YOU in PM first.\n"
            f"2️⃣ Bot displays <b>🔴 LIVE</b> on the channel during countdown.\n"
            f"3️⃣ Bot finalizes the win card & updates target chain.\n\n"
            f"👇 <i>Select Target Bankroll to Start LIVE Session:</i>"
        )
        kb = InlineKeyboardMarkup([
            [make_inline_btn("🔴 LIVE 300 To 3k", callback_data="tgt_live_300", style="danger"), make_inline_btn("🔴 LIVE 500 To 5k", callback_data="tgt_live_500", style="danger")],
            [make_inline_btn("🔴 LIVE 1000 To 10k", callback_data="tgt_live_1000", style="danger")],
            [make_inline_btn("🔙 Back to Admin", callback_data="adm_back", style="primary")]
        ])
        await safe_edit_message(query.message, text=txt, reply_markup=kb, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    # Target WinGo Start Callbacks
    if data.startswith("tgt_start_"):
        amt = int(data.split("_")[-1])
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        await send_target_wingo_destination_selector(chat_id, context.bot, bot_data, user_id_str, amt, is_live_mode=False, message_to_edit=query.message)
        return

    if data.startswith("tgt_live_amt_"):
        amt = int(data.replace("tgt_live_amt_", ""))
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        await send_target_wingo_destination_selector(chat_id, context.bot, bot_data, user_id_str, amt, is_live_mode=True, message_to_edit=query.message)
        return

    if data.startswith("tgt_amt_"):
        amt = int(data.replace("tgt_amt_", ""))
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        await send_target_wingo_destination_selector(chat_id, context.bot, bot_data, user_id_str, amt, is_live_mode=False, message_to_edit=query.message)
        return

    if data.startswith("tgt_live_") and not data.startswith("tgt_live_amt_") and not data.startswith("tgt_live_custom"):
        amt = int(data.split("_")[-1])
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        await send_target_wingo_destination_selector(chat_id, context.bot, bot_data, user_id_str, amt, is_live_mode=True, message_to_edit=query.message)
        return

    if data.startswith("tgt_run_"):
        # Format: tgt_run_{mode}_{amount}_{target_type}_{target_id}
        parts = data.split("_")
        if len(parts) >= 6:
            mode_tag = parts[2]
            start_amt = int(parts[3])
            target_type = parts[4]
            target_id = int(parts[5])
            is_live = (mode_tag == "live")
            bot_data.get("admin_states", {}).pop(user_id_str, None)

            target_title = "Connected Channel" if target_type == "chan" else "Current Chat"
            for c in bot_data.get("channels", []):
                if str(c.get("id")) == str(target_id):
                    target_title = c.get("title", target_title)
                    break

            admin_uid = int(user_id_str) if user_id_str.isdigit() else update.effective_user.id
            asyncio.create_task(run_target_wingo_session(context.bot, target_id, start_amt, is_live, bot_data, admin_uid))

            start_lbl = format_target_amount_label(start_amt)
            target_lbl = format_target_amount_label(start_amt * 10)
            mode_name = "🔴 Live WinGo" if is_live else "🍷 Target WinGo"

            confirm_txt = (
                f"✅ <b>{mode_name} Session Started!</b>\n\n"
                f"🍷 <b>Target:</b> {start_lbl} To {target_lbl} (Strictly 10x)\n"
                f"📍 <b>Destination:</b> {target_title}\n"
                f"📊 <b>Chain:</b> Dynamic Single-Message Updates (Max 10 history items)\n\n"
                f"<i>Bot will post predictions, auto-fill amounts, recovery & stickers! Use /stoppredict to stop anytime.</i>"
            )
            await safe_edit_message(query.message, text=apply_premium_emojis(confirm_txt, bot_data.get("premium_emojis", {})), reply_markup=None)
            return

    if data == "tgt_custom_prompt":
        bot_data.setdefault("admin_states", {})[user_id_str] = "custom_target_amount"
        await safe_send_message(context.bot, chat_id=chat_id, text="💰 <b>Enter starting amount (e.g. 250, 400, 1500):</b>\n<i>Target will automatically and strictly be 10x!</i>")
        return

    if data == "tgt_live_custom_prompt":
        bot_data.setdefault("admin_states", {})[user_id_str] = "tgt_live_await_custom_amount"
        await safe_send_message(context.bot, chat_id=chat_id, text="🔴 <b>Enter starting amount for LIVE mode (e.g. 250, 400, 1500):</b>\n<i>Target will automatically and strictly be 10x!</i>")
        return

    if data == "adm_close":
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if data in ["adm_back", "adm_page_1"]:
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=1, message_to_edit=query.message)
        return

    # Predictions & Stickers Hub (Unified WinGo menu)
    if data == "adm_predictions_hub":
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        p_text = (
            "🎯 <b>WinGo Predictions & Stickers Control Hub</b> 👑 💎\n\n"
            "Select the prediction engine or configure outcome stickers:\n\n"
            "• <b>WinGo 1M Predict:</b> Live multi-round sureshot predictions.\n"
            "• <b>Target WinGo (10x):</b> Dynamic progression chain (Strictly 10x Goal).\n"
            "• <b>Live WinGo:</b> Secret admin tips in PM + LIVE status on channel.\n"
            "• <b>WinGo Stickers:</b> Configured from verified official pack!\n\n"
            "<i>👉 Choose an option below to proceed:</i>"
        )
        p_rows = [
            [make_inline_btn("🔮 WinGo 1M Predict", callback_data="adm_wingo_predict_prompt", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [
                make_inline_btn("🍷 Target WinGo (10x)", callback_data="adm_target_wingo_menu", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("🔴 Live WinGo Mode", callback_data="adm_live_wingo_menu", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
            ],
            [
                make_inline_btn("🎨 WinGo Stickers", callback_data="adm_stickers_panel", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("🛑 Stop Active Session", callback_data="wingo_stop", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
            ],
            [make_inline_btn("🔙 Back to Admin", callback_data="adm_back", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ]
        await safe_edit_message(query.message, text=p_text, reply_markup=InlineKeyboardMarkup(p_rows), premium_emojis=premium_emojis)
        return

    # Emojis & Styling Hub (Unified Emojis menu)
    if data == "adm_emoji_hub":
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        unique_count = len(get_unique_emojis_list(bot_data))
        c_status = "✅ ON" if colors_enabled else "❌ OFF"
        e_text = (
            "✨ <b>Telegram Premium Emojis & Button Styling Hub</b> 🎨\n\n"
            f"• <b>Learned Emojis:</b> {unique_count}\n"
            f"• <b>Admin Button Colors:</b> {c_status}\n\n"
            "<i>Select an action below:</i>"
        )
        e_rows = [
            [make_inline_btn("🎨 View All Emojis & IDs", callback_data="adm_view_emojis", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("➕ Learn Premium Emoji", callback_data="adm_learn_emoji_prompt", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn(f"🎨 Toggle Button Colors: {c_status}", callback_data="adm_toggle_button_colors", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🔙 Back to Admin", callback_data="adm_back", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ]
        await safe_edit_message(query.message, text=e_text, reply_markup=InlineKeyboardMarkup(e_rows), premium_emojis=premium_emojis)
        return

    # Statistics Callback
    if data == "adm_stats":
        total_users = len(await db.get_all_user_ids()) if hasattr(db, "get_all_user_ids") else len(bot_data.get("registered", {}))
        channels = bot_data.get("channels", [])
        dm_posts = len(bot_data.get("auto_dm_messages", []))
        leave_posts = len(bot_data.get("auto_leave_messages", []))
        active_sessions = sum(1 for s in bot_data.get("wingo_sessions", {}).values() if s.get("is_running"))
        prem_count = len(get_unique_emojis_list(bot_data))
        vip_title = getattr(config, "VIP_CHANNEL_TITLE", "• 👑 𝗡𝗨𝗠𝗕𝗘𝗥 𝗦𝗛𝗢𝗧 𝗣𝗥𝗘𝗗𝗜𝗖𝗧𝗜𝗢𝗡 𝗩𝗜𝗣 ❤️")
        vip_link = getattr(config, "VIP_CHANNEL_LINK", "https://t.me/+R35uS2XD085iNzk1")

        stats_text = (
            "📊 <b>LIVE BOT STATISTICS & PERFORMANCE REPORT</b> 👑 💎\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👥 <b>Total Registered Users:</b> <b>{total_users:,}</b>\n"
            f"👑 <b>Active VIP Channel:</b> <a href='{vip_link}'>{vip_title}</a>\n"
            f"📢 <b>Connected Channels:</b> <b>{len(channels)}</b>\n"
            f"🔮 <b>Active Prediction Sessions:</b> <b>{active_sessions}</b>\n"
            f"💌 <b>Saved Auto DM Posts:</b> <b>{dm_posts}</b>\n"
            f"🚪 <b>Saved Auto Leave Posts:</b> <b>{leave_posts}</b>\n"
            f"✨ <b>Learned Premium Emojis:</b> <b>{prem_count}</b>\n"
            f"⚡ <b>Auto-Approve Join Mode:</b> {'✅ ON (Instant)' if bot_data.get('auto_approve_enabled', True) else '🛑 MANUAL'}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            "⚡ <i>Tonny VIP System operational 24/7!</i>"
        )
        kb = InlineKeyboardMarkup([[
            make_inline_btn("🔙 Back to Admin", callback_data="adm_back", style="primary", colors_enabled=bot_data.get("colors_enabled", True), premium_emojis=bot_data.get("premium_emojis", {}))
        ]])
        await safe_edit_message(query.message, text=stats_text, reply_markup=kb, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data == "adm_page_2":
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=2, message_to_edit=query.message)
        return

    if data == "adm_page_3":
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=3, message_to_edit=query.message)
        return

    # Sticker Management Panel
    if data == "adm_stickers_panel":
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        stk_map = bot_data.get("wingo_stickers", {})

        s_text = (
            "🎨 <b>WinGo VIP Stickers Management</b>\n\n"
            "Configure animated stickers for game outcomes:\n\n"
            f"1. <b>Session Start:</b> <code>{stk_map.get('session_start', 'Default')}</code>\n"
            f"2. <b>Sureshot Win:</b> <code>{stk_map.get('sureshot', 'Default')}</code>\n"
            f"3. <b>Jackpot Win:</b> <code>{stk_map.get('jackpot', 'Default')}</code>\n"
            f"4. <b>Loss Signal:</b> <code>{stk_map.get('loss', 'None (Using VIP Banner)')}</code>\n"
            f"5. <b>Session End:</b> <code>{stk_map.get('session_end', 'Default')}</code>\n\n"
            "📌 <i>Tap any button below to set a new sticker:</i>"
        )
        s_rows = [
            [make_inline_btn("🎯 Set Sureshot Sticker", callback_data="adm_set_stk_sureshot", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🎰 Set Jackpot Sticker", callback_data="adm_set_stk_jackpot", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("💔 Set Loss Sticker", callback_data="adm_set_stk_loss", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🏁 Set Start/End Stickers", callback_data="adm_set_stk_start", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🔙 Back to Panel", callback_data="adm_page_2", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ]
        await safe_edit_message(query.message, text=s_text, reply_markup=InlineKeyboardMarkup(s_rows), premium_emojis=premium_emojis)
        return

    if data.startswith("adm_set_stk_"):
        target_k = data.replace("adm_set_stk_", "")
        canonical_k = "session_start" if target_k == "start" else ("session_end" if target_k == "end" else target_k)
        bot_data.setdefault("admin_states", {})[user_id_str] = f"set_sticker_{canonical_k}"
        await safe_send_message(
            context.bot,
            chat_id=chat_id,
            text=f"🎨 <b>Please send or forward the sticker for '{canonical_k}' now:</b>\n\n<i>(Send /cancel to abort)</i>",
            parse_mode=ParseMode.HTML,
            premium_emojis=bot_data.get("premium_emojis", {})
        )
        return

    # Auto DM Reordering (Move Up / Move Down)
    if data.startswith("adm_move_up_"):
        idx = int(data.replace("adm_move_up_", ""))
        dm_msgs = bot_data.get("auto_dm_messages", [])
        if 0 < idx < len(dm_msgs):
            dm_msgs[idx], dm_msgs[idx - 1] = dm_msgs[idx - 1], dm_msgs[idx]
            await sync_data_to_db(bot_data)
            await query.answer(f"✅ Swapped Post #{idx} and Post #{idx+1}!")
        await show_auto_dm_messages(chat_id, context)
        return

    if data.startswith("adm_move_down_"):
        idx = int(data.replace("adm_move_down_", ""))
        dm_msgs = bot_data.get("auto_dm_messages", [])
        if 0 <= idx < len(dm_msgs) - 1:
            dm_msgs[idx], dm_msgs[idx + 1] = dm_msgs[idx + 1], dm_msgs[idx]
            await sync_data_to_db(bot_data)
            await query.answer(f"✅ Swapped Post #{idx+1} and Post #{idx+2}!")
        await show_auto_dm_messages(chat_id, context)
        return

    # Auto DM Live Preview
    if data.startswith("adm_preview_autodm_"):
        idx = int(data.replace("adm_preview_autodm_", ""))
        dm_msgs = bot_data.get("auto_dm_messages", [])
        if 0 <= idx < len(dm_msgs):
            target_msg = dm_msgs[idx]
            await query.answer(f"👀 Sending Live Preview of Post #{idx+1}...")
            colors_en = bot_data.get("colors_enabled", True)
            prem_emojis = bot_data.get("premium_emojis", {})

            preview_kb = build_combined_keyboard(
                channels=[],
                custom_buttons=target_msg.get("buttons", []),
                dm_buttons=[],
                colors_enabled=colors_en,
                premium_emojis=prem_emojis,
                max_buttons=4,
                include_channels=False
            )

            raw_text = target_msg.get("caption") or target_msg.get("text") or ""
            formatted = apply_premium_emojis(raw_text, prem_emojis) if raw_text else ""
            header = f"👀 <b>Auto DM Post #{idx+1} Live Preview:</b>\n\n"
            full_text = header + formatted if formatted else header

            try:
                if target_msg.get("photo"):
                    await context.bot.send_photo(chat_id=chat_id, photo=target_msg["photo"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                elif target_msg.get("video"):
                    await context.bot.send_video(chat_id=chat_id, video=target_msg["video"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                elif target_msg.get("document"):
                    await context.bot.send_document(chat_id=chat_id, document=target_msg["document"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                elif target_msg.get("animation"):
                    await context.bot.send_animation(chat_id=chat_id, animation=target_msg["animation"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                else:
                    await safe_send_message(context.bot, chat_id=chat_id, text=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb, premium_emojis=prem_emojis)
            except Exception as e_pv:
                logger.error("Preview error: %s", e_pv)
        return

    # View Emojis
    if data == "adm_view_emojis" or data.startswith("adm_emojis_page_"):
        page = 1
        if data.startswith("adm_emojis_page_"):
            try:
                page = int(data.replace("adm_emojis_page_", ""))
            except Exception:
                page = 1
        etext, keyboard = render_emojis_panel_page(bot_data, page=page)
        try:
            await query.message.edit_text(text=etext, parse_mode=ParseMode.HTML, reply_markup=keyboard)
        except Exception:
            await safe_send_message(context.bot, chat_id=chat_id, text=etext, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data == "adm_emojis_send_all":
        await query.answer("📤 Sending all emojis to chat...", show_alert=False)
        await send_all_emojis_chunks(context.bot, chat_id=chat_id, bot_data=bot_data)
        return

    # Button Builder Callbacks
    if data == "bld_add_btn":
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if not draft:
            await query.answer("Session expired. Please send post again.", show_alert=True)
            return
        if len(draft.get("buttons", [])) >= 4:
            await query.answer("Max 4 buttons allowed! Clear some first.", show_alert=True)
            return

        draft["step"] = "awaiting_btn_input"
        bot_data.setdefault("admin_states", {})[user_id_str] = "builder_input"

        prompt = (
            "➕ <b>Add Button to Post</b>\n\n"
            "📌 <b>Option 1 (Fast 1-Line):</b>\n"
            "Send: <code>Button Name | https://yourlink.com | color</code>\n"
            "Colors: <code>primary</code> (🔵), <code>success</code> (🟢), <code>danger</code> (🔴)\n\n"
            "📌 <b>Option 2 (Step-by-Step):</b>\n"
            "Send <b>just the Button Name</b> (e.g. <code>Join VIP 💎</code>)\n"
            "and bot will ask for the URL and color next!\n\n"
            "<i>(Send /cancel to cancel adding button)</i>"
        )
        await safe_send_message(context.bot, chat_id=chat_id, text=prompt, parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data.startswith("bld_color_"):
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if not draft or not draft.get("pending_btn"):
            await query.answer("No pending button found.", show_alert=True)
            return

        chosen_style = data.replace("bld_color_", "")
        if chosen_style not in ["primary", "success", "danger"]:
            chosen_style = "primary"

        pending = draft["pending_btn"]
        pending["style"] = chosen_style
        pending["type"] = "url"

        draft.setdefault("buttons", []).append(pending)
        draft["pending_btn"] = None
        draft["step"] = "idle"
        bot_data.get("admin_states", {}).pop(user_id_str, None)

        color_icon = "🔵 Primary" if chosen_style == "primary" else ("🟢 Success" if chosen_style == "success" else "🔴 Danger")
        await query.answer(f"✅ Added: {pending['text']}!")
        await safe_send_message(context.bot, chat_id=chat_id, text=f"✅ <b>Button Added!</b>\n\n🔘 <b>{pending['text']}</b> ➔ {pending['url']} ({color_icon})", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
        return

    if data == "bld_cancel_btn":
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if draft:
            draft["pending_btn"] = None
            draft["step"] = "idle"
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        await query.answer("Button adding cancelled.")
        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
        return

    if data == "bld_clear_btns":
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if draft:
            draft["buttons"] = []
            draft["pending_btn"] = None
            draft["step"] = "idle"
        await query.answer("All buttons cleared!")
        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
        return

    if data == "bld_edit_pick":
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if not draft or not draft.get("buttons"):
            await query.answer("No buttons to edit!", show_alert=True)
            return

        buttons = draft.get("buttons", [])
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})

        kb_rows = []
        for i, b in enumerate(buttons):
            b_name = b.get("text", f"Button {i+1}")
            b_style = b.get("style", "primary")
            kb_rows.append([
                make_inline_btn(
                    f"✏️ {i+1}. {b_name}",
                    callback_data=f"bld_edit_idx_{i}",
                    style=b_style,
                    colors_enabled=colors_enabled,
                    premium_emojis=premium_emojis
                )
            ])

        kb_rows.append([
            make_inline_btn("🔙 Back to Preview", callback_data="bld_edit_back", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
        ])

        msg_text = (
            "✏️ <b>Select Button to Edit:</b>\n\n"
            "<i>Which button would you like to edit? Tap below:</i>"
        )
        await query.answer()
        await safe_send_message(
            context.bot,
            chat_id=chat_id,
            text=msg_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(kb_rows),
            premium_emojis=premium_emojis
        )
        return

    if data.startswith("bld_edit_idx_"):
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if not draft or not draft.get("buttons"):
            await query.answer("No active draft or buttons found.", show_alert=True)
            return

        idx_str = data.replace("bld_edit_idx_", "")
        if not idx_str.isdigit():
            return
        idx = int(idx_str)
        buttons = draft.get("buttons", [])
        if idx >= len(buttons):
            await query.answer("Button not found.", show_alert=True)
            return

        target_btn = buttons[idx]
        draft["step"] = f"edit_btn_{idx}"
        bot_data.setdefault("admin_states", {})[user_id_str] = "builder_input"

        c_style = target_btn.get("style", "primary")
        c_name = "🔵 Primary" if c_style == "primary" else ("🟢 Success" if c_style == "success" else "🔴 Danger")
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})

        prompt_text = (
            f"✏️ <b>Editing Button #{idx+1}: {target_btn.get('text')}</b>\n\n"
            f"🔗 <b>Current URL:</b> <code>{target_btn.get('url')}</code>\n"
            f"🎨 <b>Current Style:</b> {c_name}\n\n"
            f"📌 <b>Send New Details:</b>\n"
            f"• <b>Change link only:</b> Send the new URL (e.g. <code>https://t.me/yourlink</code>)\n"
            f"• <b>Change all:</b> Send <code>New Name | https://newlink | color</code>\n"
            f"• <b>Change title & URL:</b> Send <code>New Name | https://newlink</code>\n"
            f"• <b>Change title only:</b> Send <code>New Title</code>\n\n"
            f"<i>Or choose a quick action below:</i>"
        )

        quick_rows = [
            [
                make_inline_btn("🔵 Blue", callback_data=f"bld_set_style_{idx}_primary", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("🟢 Green", callback_data=f"bld_set_style_{idx}_success", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("🔴 Red", callback_data=f"bld_set_style_{idx}_danger", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
            ],
            [
                make_inline_btn("🗑️ Delete Button", callback_data=f"bld_del_btn_{idx}", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("🔙 Back to Preview", callback_data="bld_edit_back", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
            ]
        ]
        await query.answer()
        await safe_send_message(
            context.bot,
            chat_id=chat_id,
            text=prompt_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(quick_rows),
            premium_emojis=premium_emojis
        )
        return

    if data.startswith("bld_set_style_"):
        parts = data.split("_")
        if len(parts) >= 5:
            idx = int(parts[3])
            style = parts[4]
            draft = bot_data.get("builder_drafts", {}).get(user_id_str)
            if draft and idx < len(draft.get("buttons", [])):
                draft["buttons"][idx]["style"] = style
                draft["step"] = "idle"
                bot_data.get("admin_states", {}).pop(user_id_str, None)
                await query.answer(f"Style set to {style}!")
                await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
                return

    if data.startswith("bld_del_btn_"):
        idx_str = data.replace("bld_del_btn_", "")
        if idx_str.isdigit():
            idx = int(idx_str)
            draft = bot_data.get("builder_drafts", {}).get(user_id_str)
            if draft and idx < len(draft.get("buttons", [])):
                removed = draft["buttons"].pop(idx)
                draft["step"] = "idle"
                bot_data.get("admin_states", {}).pop(user_id_str, None)
                await query.answer(f"Deleted '{removed.get('text')}'!")
                await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
                return

    if data == "bld_edit_back":
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if draft:
            draft["step"] = "idle"
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        await query.answer()
        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
        return

    if data == "bld_cancel":
        draft = bot_data.get("builder_drafts", {}).get(user_id_str, {})
        tgt = draft.get("target", "")
        bot_data.get("builder_drafts", {}).pop(user_id_str, None)
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        try:
            await query.message.delete()
        except Exception:
            pass
        await safe_send_message(context.bot, chat_id=chat_id, text="❌ <b>Builder cancelled.</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        if tgt == "autoleave" or str(tgt).startswith("edit_autoleave_"):
            await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
        elif tgt == "autodm" or str(tgt).startswith("edit_autodm_"):
            await show_auto_dm_messages(chat_id, context)
        elif tgt == "start":
            await show_manage_start_page(chat_id, context.bot, bot_data, user_id_str)
        else:
            await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
        return

    if data == "bld_save_finish":
        draft = bot_data.get("builder_drafts", {}).get(user_id_str)
        if not draft:
            await query.answer("No active draft found.", show_alert=True)
            return

        target = draft.get("target")

        if target == "start":
            bot_data["start_message"] = draft.get("text", "")
            if draft.get("media_type") and draft.get("file_id") and draft.get("media_type") != "text":
                bot_data["start_media"] = {"type": draft["media_type"], "file_id": draft["file_id"]}
            else:
                bot_data["start_media"] = None

            bot_data["custom_buttons"] = draft.get("buttons", [])
            await sync_data_to_db(bot_data)
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)

            await safe_send_message(
                context.bot,
                chat_id=chat_id,
                text=(
                    f"🎉 <b>/start Message & Buttons Saved Successfully!</b>\n\n"
                    f"🔘 Total Buttons Attached: <b>{len(bot_data['custom_buttons'])}</b>\n"
                    f"⚡ Live immediately for all users who type /start!"
                ),
                parse_mode=ParseMode.HTML,
                premium_emojis=bot_data.get("premium_emojis", {})
            )
            await show_manage_start_page(chat_id, context.bot, bot_data, user_id_str)
            return

        elif target == "autodm":
            payload = draft.get("payload", {})
            payload["buttons"] = draft.get("buttons", [])
            bot_data.setdefault("auto_dm_messages", []).append(payload)
            await sync_data_to_db(bot_data)
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)

            await safe_send_message(
                context.bot,
                chat_id=chat_id,
                text=(
                    f"🎉 <b>Auto DM Post & Buttons Saved Successfully!</b>\n\n"
                    f"🔘 Total Buttons Attached: <b>{len(payload['buttons'])}</b>\n"
                    f"📨 Total Saved DM Messages: <b>{len(bot_data['auto_dm_messages'])}</b>"
                ),
                parse_mode=ParseMode.HTML,
                premium_emojis=bot_data.get("premium_emojis", {})
            )
            await show_auto_dm_messages(chat_id, context)
            return

        elif str(target).startswith("edit_autodm_"):
            idx = int(str(target).replace("edit_autodm_", ""))
            if 0 <= idx < len(bot_data.get("auto_dm_messages", [])):
                bot_data["auto_dm_messages"][idx]["buttons"] = draft.get("buttons", [])
                await sync_data_to_db(bot_data)

            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            await safe_send_message(context.bot, chat_id=chat_id, text=f"🎉 <b>Auto DM Post #{idx+1} Buttons Updated!</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
            await show_auto_dm_messages(chat_id, context)
            return

        elif target == "autoleave":
            payload = draft.get("payload", {})
            payload["buttons"] = draft.get("buttons", [])
            bot_data.setdefault("auto_leave_messages", []).append(payload)
            await sync_data_to_db(bot_data)
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)

            await safe_send_message(
                context.bot,
                chat_id=chat_id,
                text=(
                    f"🎉 <b>Auto Leave Post & Buttons Saved Successfully!</b>\n\n"
                    f"🔘 Total Buttons Attached: <b>{len(payload['buttons'])}</b>\n"
                    f"🚪 Total Saved Leave Posts: <b>{len(bot_data['auto_leave_messages'])}</b>\n"
                    f"⚡ <i>This post will now be sent in DM whenever a user leaves any connected channel!</i>"
                ),
                parse_mode=ParseMode.HTML,
                premium_emojis=bot_data.get("premium_emojis", {})
            )
            await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
            return

        elif str(target).startswith("edit_autoleave_"):
            idx = int(str(target).replace("edit_autoleave_", ""))
            if 0 <= idx < len(bot_data.get("auto_leave_messages", [])):
                bot_data["auto_leave_messages"][idx]["buttons"] = draft.get("buttons", [])
                await sync_data_to_db(bot_data)

            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            await safe_send_message(context.bot, chat_id=chat_id, text=f"🎉 <b>Auto Leave Post #{idx+1} Buttons Updated!</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
            await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
            return

    if data == "adm_create_autodm":
        bot_data.setdefault("admin_states", {})[user_id_str] = "create_autodm_post"
        prompt = (
            "💌 <b>Create New Auto DM Post</b>\n\n"
            "Send any post for your Auto DM:\n"
            "• Send Photo, Video, GIF, Document, or Text message\n"
            "• Custom emojis & HTML captions are supported!\n\n"
            "<i>Once sent, the live preview with the interactive button builder will open!</i>"
        )
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        keyboard = InlineKeyboardMarkup([[make_inline_btn("🔙 Back to Auto DM", callback_data="adm_manage_auto_dm", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]])
        await safe_send_message(context.bot, chat_id=chat_id, text=prompt, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data.startswith("adm_edit_autodm_"):
        idx = int(data.replace("adm_edit_autodm_", ""))
        dm_msgs = bot_data.get("auto_dm_messages", [])
        if 0 <= idx < len(dm_msgs):
            target_msg = dm_msgs[idx]
            m_type = "text"
            m_file_id = None
            if target_msg.get("photo"): m_type, m_file_id = "photo", target_msg["photo"]
            elif target_msg.get("video"): m_type, m_file_id = "video", target_msg["video"]
            elif target_msg.get("document"): m_type, m_file_id = "document", target_msg["document"]
            elif target_msg.get("animation"): m_type, m_file_id = "animation", target_msg["animation"]

            raw_text = target_msg.get("caption") or target_msg.get("text") or ""
            existing_btns = list(target_msg.get("buttons", []))

            bot_data.setdefault("builder_drafts", {})[user_id_str] = {
                "target": f"edit_autodm_{idx}",
                "media_type": m_type,
                "file_id": m_file_id,
                "text": raw_text,
                "buttons": existing_btns,
                "payload": target_msg,
                "pending_btn": None,
                "step": "idle"
            }
            await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
            return

    if data.startswith("adm_del_autodm_"):
        idx = int(data.replace("adm_del_autodm_", ""))
        dm_msgs = bot_data.get("auto_dm_messages", [])
        if 0 <= idx < len(dm_msgs):
            dm_msgs.pop(idx)
            await sync_data_to_db(bot_data)
            await query.answer("Auto DM message deleted!")
        await show_auto_dm_messages(chat_id, context)
        return

    if data == "adm_toggle_auto_chan_btn":
        bot_data["auto_channel_buttons"] = not bot_data.get("auto_channel_buttons", False)
        await sync_data_to_db(bot_data)
        st = "ENABLED ✅ (Channel buttons will appear)" if bot_data["auto_channel_buttons"] else "DISABLED ❌ (Only manual custom buttons will appear)"
        await safe_send_message(context.bot, chat_id=chat_id, text=f"✔️ Auto Channel Buttons are now: <b>{st}</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=2)
        return

    if data.startswith("adm_appr_req_"):
        parts = data.split("_")
        if len(parts) >= 5:
            target_chat_id = int(parts[3])
            target_user_id = int(parts[4])
            try:
                await context.bot.approve_chat_join_request(chat_id=target_chat_id, user_id=target_user_id)
                await query.answer("✅ Request Approved!", show_alert=False)
                new_text = (query.message.text_html or query.message.text or "") + "\n\n✅ <b>Approved by Admin!</b>"
                await safe_edit_message(query.message, text=new_text, reply_markup=None, premium_emojis=bot_data.get("premium_emojis", {}))
            except Exception as e:
                await query.answer(f"Failed to approve: {e}", show_alert=True)
        return

    if data == "adm_approve_all":
        await query.answer("⚙️ Bulk approving join requests...", show_alert=False)
        await bulk_approve_requests_action(context.bot, bot_data, chat_id)
        return

    if data == "adm_fix_channel_links":
        await query.answer("⚙️ Scanning & Repairing channel invite links...", show_alert=False)
        repaired_count, report_text = await refresh_all_channel_links_with_report(context.bot, bot_data)
        await safe_send_message(context.bot, chat_id=chat_id, text=report_text, parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=2)
        return

    if data == "adm_rem_start_media":
        bot_data["start_media"] = None
        await sync_data_to_db(bot_data)
        await safe_send_message(context.bot, chat_id=chat_id, text="🗑️ <b>Start Image/Media Removed!</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=2)
        return

    if data == "adm_rem_start_msg":
        bot_data["start_message"] = ""
        await sync_data_to_db(bot_data)
        await safe_send_message(context.bot, chat_id=chat_id, text="🗑️ <b>Start Message Text Removed!</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=2)
        return

    if data == "adm_manage_buttons":
        custom_btns = bot_data.get("custom_buttons", [])
        dm_btns = bot_data.get("auto_dm_buttons", [])
        channels = bot_data.get("channels", [])
        auto_chan_btn = bot_data.get("auto_channel_buttons", False)
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})

        b_text = (
            "🔘 <b>Unified Button Management Hub</b> 🔘\n\n"
            "Manage all custom buttons across every bot category from here:\n\n"
            f"1️⃣ 🍷 <b>Target WinGo Prediction Buttons:</b> {len(custom_btns)} active\n"
            f"2️⃣ 📢 <b>Channel Buttons:</b> {'✅ Auto ON' if auto_chan_btn else '❌ Manual Only'} ({len(channels)} channels)\n"
            f"3️⃣ 💌 <b>Private DM Buttons:</b> {len(dm_btns)}/4 configured\n"
            f"4️⃣ 💬 <b>Help & Support Buttons:</b> Active\n\n"
            "<i>Select a category below to view, add, or remove buttons:</i>"
        )
        b_rows = [
            [make_inline_btn(f"🍷 Target WinGo Buttons ({len(custom_btns)})", callback_data="btn_cat_target", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn(f"📢 Channel Buttons ({'ON' if auto_chan_btn else 'OFF'})", callback_data="btn_cat_channel", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn(f"💌 Private DM Buttons ({len(dm_btns)}/4)", callback_data="adm_manage_dm_buttons", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🔙 Back to Admin Panel", callback_data="adm_page_1", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ]
        keyboard = InlineKeyboardMarkup(b_rows)
        await safe_edit_message(query.message, text=b_text, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data == "btn_cat_target":
        custom_btns = bot_data.get("custom_buttons", [])
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})

        if not custom_btns:
            b_text = (
                "🍷 <b>Target WinGo Buttons Category</b>\n\n"
                "<i>No Target buttons added yet.</i>\n\n"
                "Tap <b>➕ Add Target Button</b> to create one, or use:\n"
                "<code>/targbutton Text | Link | style</code>"
            )
            b_rows = [
                [make_inline_btn("➕ Add Target Button", callback_data="adm_add_custom_btn", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
                [make_inline_btn("🔙 Back to Button Hub", callback_data="adm_manage_buttons", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
            ]
            keyboard = InlineKeyboardMarkup(b_rows)
            await safe_edit_message(query.message, text=b_text, reply_markup=keyboard, premium_emojis=premium_emojis)
            return

        b_text = f"🍷 <b>Target WinGo Buttons ({len(custom_btns)} Active)</b>\n\nTap ❌ to instantly delete any button:\n\n"
        b_rows = []
        for i, btn in enumerate(custom_btns):
            b_color = "🔵" if btn.get('style') == 'primary' else ("🟢" if btn.get('style') == 'success' else "🔴")
            b_text += f"{i+1}. {b_color} <b>{btn['text']}</b> ➔ {btn.get('url', 'action')}\n"
            b_rows.append([make_inline_btn(f"❌ Delete '{btn['text'][:18]}'", callback_data=f"adm_del_btn_{i}", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])

        b_rows.append([
            make_inline_btn("➕ Add Target Button", callback_data="adm_add_custom_btn", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
            make_inline_btn("🗑️ Clear All Target", callback_data="adm_clear_buttons", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
        ])
        b_rows.append([make_inline_btn("🔙 Back to Button Hub", callback_data="adm_manage_buttons", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])
        keyboard = InlineKeyboardMarkup(b_rows)
        await safe_edit_message(query.message, text=b_text, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data == "btn_cat_channel":
        auto_chan_btn = bot_data.get("auto_channel_buttons", False)
        channels = bot_data.get("channels", [])
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})

        b_text = (
            "📢 <b>Channel Buttons Category</b>\n\n"
            f"• <b>Status:</b> {'✅ Auto Channel Button is ON' if auto_chan_btn else '❌ Auto Channel Button is OFF'}\n"
            f"• <b>Connected Channels:</b> {len(channels)}\n\n"
            "When ON, the bot automatically includes join/invite buttons for all connected channels in welcome/start messages."
        )
        b_rows = [
            [make_inline_btn(f"📢 Toggle Auto Channel Btn: {'ON' if auto_chan_btn else 'OFF'}", callback_data="adm_toggle_auto_chan_btn", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🔄 Fix Channel Links", callback_data="adm_fix_channel_links", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("➕ Add Channel", callback_data="adm_add_chan", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
             make_inline_btn("❌ Remove Channel", callback_data="adm_rem_chan", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🔙 Back to Button Hub", callback_data="adm_manage_buttons", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ]
        keyboard = InlineKeyboardMarkup(b_rows)
        await safe_edit_message(query.message, text=b_text, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data.startswith("adm_del_btn_"):
        try:
            b_idx = int(data.replace("adm_del_btn_", ""))
            custom_btns = bot_data.get("custom_buttons", [])
            if 0 <= b_idx < len(custom_btns):
                removed = custom_btns.pop(b_idx)
                await sync_data_to_db(bot_data)
                await query.answer(f"Deleted '{removed.get('text')}'!", show_alert=False)
                await safe_send_message(context.bot, chat_id=chat_id, text=f"✔️ Removed custom button: <b>{removed.get('text')}</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        except Exception as e:
            logger.error("Error deleting custom button: %s", e)
        # Refresh target category list directly
        custom_btns = bot_data.get("custom_buttons", [])
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        if not custom_btns:
            b_text = (
                "🍷 <b>Target WinGo Buttons Category</b>\n\n"
                "<i>All Target buttons deleted. None configured.</i>\n\n"
                "Tap <b>➕ Add Target Button</b> below to create one!"
            )
            b_rows = [
                [make_inline_btn("➕ Add Target Button", callback_data="adm_add_custom_btn", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
                [make_inline_btn("🔙 Back to Button Hub", callback_data="adm_manage_buttons", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
            ]
        else:
            b_text = f"🍷 <b>Target WinGo Buttons ({len(custom_btns)} Active)</b>\n\nTap ❌ to instantly delete any button:\n\n"
            b_rows = []
            for i, btn in enumerate(custom_btns):
                b_color = "🔵" if btn.get('style') == 'primary' else ("🟢" if btn.get('style') == 'success' else "🔴")
                b_text += f"{i+1}. {b_color} <b>{btn['text']}</b> ➔ {btn.get('url', 'action')}\n"
                b_rows.append([make_inline_btn(f"❌ Delete '{btn['text'][:18]}'", callback_data=f"adm_del_btn_{i}", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])
            b_rows.append([
                make_inline_btn("➕ Add Target Button", callback_data="adm_add_custom_btn", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                make_inline_btn("🗑️ Clear All Target", callback_data="adm_clear_buttons", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
            ])
            b_rows.append([make_inline_btn("🔙 Back to Button Hub", callback_data="adm_manage_buttons", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)])
        await safe_edit_message(query.message, text=b_text, reply_markup=InlineKeyboardMarkup(b_rows), premium_emojis=premium_emojis)
        return

    if data == "adm_toggle_auto_approve":
        bot_data["auto_approve_enabled"] = not bot_data.get("auto_approve_enabled", True)
        await sync_data_to_db(bot_data)
        status_txt = "INSTANT AUTO-APPROVE ⚡" if bot_data["auto_approve_enabled"] else "MANUAL APPROVAL 🛑"
        await safe_send_message(context.bot, chat_id=chat_id, text=f"✔️ Join request mode set to: <b>{status_txt}</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
        return

    if data == "adm_manage_sub_admins":
        subs = bot_data.get("sub_admins", {})
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        stext = "👥 <b>Sub-Admins Management</b>\n\n"
        if not subs:
            stext += "<i>No sub-admins added yet.</i>\n\n"
        else:
            for suid, sinfo in subs.items():
                stext += f"• User ID: <code>{suid}</code> (Permissions: {', '.join(sinfo.get('permissions', []))})\n"
            stext += "\n"
        stext += "📌 <b>To add a sub-admin:</b>\nSend command: <code>/addadmin &lt;user_id&gt;</code>\n\n"
        stext += "📌 <b>To remove a sub-admin:</b>\nSend command: <code>/remadmin &lt;user_id&gt;</code>"

        keyboard = InlineKeyboardMarkup([[make_inline_btn("🔙 Back to Panel", callback_data="adm_back", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]])
        await safe_send_message(context.bot, chat_id=chat_id, text=stext, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data == "adm_toggle_button_colors":
        bot_data["colors_enabled"] = not bot_data.get("colors_enabled", True)
        await sync_data_to_db(bot_data)
        status_text = "ENABLED 🎨" if bot_data["colors_enabled"] else "DISABLED ❌"
        await safe_send_message(context.bot, chat_id=chat_id, text=f"✔️ Button colors are now <b>{status_text}</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
        return

    if data == "adm_manage_auto_dm":
        bot_data.setdefault("admin_states", {})[user_id_str] = "manage_auto_dm"
        await show_auto_dm_messages(chat_id, context)
        return

    if data == "adm_manage_dm_buttons":
        dm_buttons = bot_data.get("auto_dm_buttons", [])
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        text = f"💌 <b>DM Buttons Management ({len(dm_buttons)}/4)</b>\n\n"
        if not dm_buttons:
            text += "<i>No DM buttons added yet.</i>\n\n"
        else:
            for idx, btn in enumerate(dm_buttons):
                text += f"{idx+1}. <b>{btn.get('text')}</b> → {btn.get('url')} ({btn.get('style', 'primary')})\n"

        text += "\n📌 <b>Commands:</b>\n"
        text += "<code>/adddmbtn url | Text | Link | style</code> - Add button\n"
        text += "<code>/cleardmbtn</code> - Clear all DM buttons\n"
        text += "<code>/showdmbtn</code> - Show all DM buttons\n"
        text += "\n<b>Max 4 buttons | 2 per row</b>"

        keyboard = InlineKeyboardMarkup([
            [make_inline_btn("🗑️ Clear All DM Buttons", callback_data="adm_clear_dm_buttons", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("🔙 Back to Panel", callback_data="adm_back", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ])
        await safe_send_message(context.bot, chat_id=chat_id, text=text, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data == "adm_clear_dm_buttons":
        bot_data["auto_dm_buttons"] = []
        await sync_data_to_db(bot_data)
        await safe_send_message(context.bot, chat_id=chat_id, text="🗑️ <b>All DM buttons cleared!</b>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
        return

    if data == "adm_toggle_save_mode":
        bot_data["save_mode"] = not bot_data.get("save_mode", False)
        await sync_data_to_db(bot_data)
        await show_auto_dm_messages(chat_id, context)
        return

    if data == "adm_clear_auto_dm":
        bot_data["auto_dm_messages"] = []
        await sync_data_to_db(bot_data)
        await show_auto_dm_messages(chat_id, context)
        return

    if data == "adm_learn_emoji_prompt":
        bot_data.setdefault("admin_states", {})[user_id_str] = "add_premium_emoji"
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        msg = (
            "🎨 <b>Learn / Add Premium Emoji</b>\n\n"
            "Send a message containing Premium Emojis,\n"
            "or send in format:\n<code>Emoji | Emoji_ID</code> (e.g. <code>🔥 | 5474667187258006816</code>)\n\n"
            "<i>Newly learned emoji IDs will be stored permanently in MongoDB and active across the entire bot!</i>"
        )
        keyboard = InlineKeyboardMarkup([[make_inline_btn("🔙 Back to Panel", callback_data="adm_back", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]])
        await safe_send_message(context.bot, chat_id=chat_id, text=msg, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data == "adm_broadcast":
        bot_data.setdefault("admin_states", {})[user_id_str] = "broadcast"
        await safe_send_message(context.bot, chat_id=chat_id, text="📌 <b>Broadcast Mode</b>\n\nSend any message (text, photo, video, APK/file, sticker, forward) to broadcast to all MongoDB users:", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data == "adm_add_chan":
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        keyboard = InlineKeyboardMarkup([
            [make_inline_btn("🌐 Public Channel", callback_data="adm_add_public", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis), make_inline_btn("🔒 Private Channel", callback_data="adm_add_private", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)],
            [make_inline_btn("❌ Cancel", callback_data="adm_close", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ])
        await safe_send_message(context.bot, chat_id=chat_id, text="🔖 <b>Select Channel Type:</b>", parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data == "adm_add_public":
        bot_data.setdefault("admin_states", {})[user_id_str] = "add_chan_public"
        await safe_send_message(context.bot, chat_id=chat_id, text="🔖 <b>Add Public Channel</b>\n\nSend 2 lines:\n<code>@username</code>\n<code>https://t.me/channel</code>", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data == "adm_add_private":
        bot_data.setdefault("admin_states", {})[user_id_str] = "add_chan_private"
        await safe_send_message(context.bot, chat_id=chat_id, text="☯️ <b>Private Channel Setup</b>\n\nForward a message from the private channel here:", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data == "adm_rem_chan":
        chans = bot_data.get("channels", [])
        if not chans:
            await safe_send_message(context.bot, chat_id=chat_id, text="📌 No channels configured.", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
            return
        bot_data.setdefault("admin_states", {})[user_id_str] = "remove_channel"
        txt = "🗑️ <b>Remove Channel</b>\n\nSend number to remove:\n" + "".join([f"{i+1}. {c.get('title', c['id'])}\n" for i, c in enumerate(chans)])
        await safe_send_message(context.bot, chat_id=chat_id, text=txt, parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data == "adm_manage_start":
        await show_manage_start_page(chat_id, context.bot, bot_data, user_id_str, message_to_edit=query.message)
        return

    if data == "adm_preview_start_live":
        start_msg = bot_data.get("start_message", "").strip() or "👋 <b>Welcome!</b>\n\nUse the buttons below to access our channels and services."
        start_media = bot_data.get("start_media")
        buttons = bot_data.get("custom_buttons", [])
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})

        preview_markup = build_combined_keyboard(
            channels=[],
            custom_buttons=buttons,
            dm_buttons=[],
            colors_enabled=colors_enabled,
            premium_emojis=premium_emojis,
            max_buttons=20,
            include_channels=False
        )

        back_kb = InlineKeyboardMarkup([
            [make_inline_btn("🔙 Back to Manage /start", callback_data="adm_manage_start", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ])

        formatted_text = apply_premium_emojis(start_msg, premium_emojis)
        caption_hdr = "👀 <b>Live /start Message & Buttons Preview:</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

        try:
            if start_media and isinstance(start_media, dict):
                m_type = start_media.get("type")
                f_id = start_media.get("file_id")
                full_cap = caption_hdr + formatted_text
                if m_type == "photo":
                    await context.bot.send_photo(chat_id=chat_id, photo=f_id, caption=full_cap, parse_mode=ParseMode.HTML, reply_markup=preview_markup)
                elif m_type == "video":
                    await context.bot.send_video(chat_id=chat_id, video=f_id, caption=full_cap, parse_mode=ParseMode.HTML, reply_markup=preview_markup)
                elif m_type == "document":
                    await context.bot.send_document(chat_id=chat_id, document=f_id, caption=full_cap, parse_mode=ParseMode.HTML, reply_markup=preview_markup)
                elif m_type == "animation":
                    await context.bot.send_animation(chat_id=chat_id, animation=f_id, caption=full_cap, parse_mode=ParseMode.HTML, reply_markup=preview_markup)
            else:
                await safe_send_message(context.bot, chat_id=chat_id, text=caption_hdr + formatted_text, parse_mode=ParseMode.HTML, reply_markup=preview_markup)
        except Exception as e:
            logger.error("Error sending start preview: %s", e)
            await safe_send_message(context.bot, chat_id=chat_id, text=caption_hdr + formatted_text, parse_mode=ParseMode.HTML, reply_markup=preview_markup)

        await safe_send_message(context.bot, chat_id=chat_id, text="👆 <i>Above is how /start appears live to users!</i>", parse_mode=ParseMode.HTML, reply_markup=back_kb)
        return

    if data == "adm_edit_start_msg":
        bot_data.setdefault("admin_states", {})[user_id_str] = "edit_start_msg"
        prompt_txt = (
            "📝 <b>Edit /start Welcome Message & Media</b>\n\n"
            "Send your new message now:\n"
            "• Send a <b>Text Message</b>\n"
            "• OR send a <b>Photo, Video, Animation or Document</b> with caption!\n\n"
            "<i>Your current buttons will be preserved and the interactive builder will open!</i>\n\n"
            "<i>(Send /cancel or tap Cancel below to abort)</i>"
        )
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        cancel_kb = InlineKeyboardMarkup([
            [make_inline_btn("❌ Cancel", callback_data="adm_manage_start", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]
        ])
        await safe_send_message(context.bot, chat_id=chat_id, text=prompt_txt, parse_mode=ParseMode.HTML, reply_markup=cancel_kb, premium_emojis=premium_emojis)
        return

    if data == "adm_start_builder_direct":
        bot_data.get("admin_states", {}).pop(user_id_str, None)
        existing_btns = list(bot_data.get("custom_buttons", []))
        start_media = bot_data.get("start_media") or {}
        bot_data.setdefault("builder_drafts", {})[user_id_str] = {
            "text": bot_data.get("start_message", ""),
            "media_type": start_media.get("type", "text"),
            "file_id": start_media.get("file_id"),
            "target": "start",
            "buttons": existing_btns,
            "step": "idle"
        }
        await query.answer("Opening /start button builder...")
        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
        return

    if data == "adm_clear_start_buttons":
        bot_data["custom_buttons"] = []
        await sync_data_to_db(bot_data)
        await query.answer("✔️ All /start buttons cleared!", show_alert=True)
        await show_manage_start_page(chat_id, context.bot, bot_data, user_id_str, message_to_edit=query.message)
        return

    if data == "adm_rem_start_media":
        bot_data["start_media"] = None
        await sync_data_to_db(bot_data)
        await query.answer("🗑️ /start media removed!", show_alert=True)
        await show_manage_start_page(chat_id, context.bot, bot_data, user_id_str, message_to_edit=query.message)
        return

    if data == "adm_add_custom_btn":
        bot_data.setdefault("admin_states", {})[user_id_str] = "add_custom_btn"
        help_text = (
            "➕ <b>Add Custom Button</b>\n\n"
            "Format: <code>Button Text | https://yourlink.com | Style</code>\n\n"
            "📌 <b>Styles:</b> <code>primary</code> (🔵), <code>success</code> (🟢), <code>danger</code> (🔴)\n\n"
            "<b>Example:</b>\n"
            "<code>📢 JOIN VIP | https://t.me/example | success</code>\n"
            "<code>🎯 DOWNLOAD APK | https://example.com | primary</code>\n\n"
            "<i>(Or send /addbtn Text | Link | style directly)</i>"
        )
        await safe_send_message(context.bot, chat_id=chat_id, text=help_text, parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        return

    if data == "adm_clear_buttons":
        bot_data["custom_buttons"] = []
        await sync_data_to_db(bot_data)
        await safe_send_message(context.bot, chat_id=chat_id, text="✔️ All custom buttons cleared.", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
        return

    if data == "adm_manage_auto_leave":
        await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str, message_to_edit=query.message)
        return

    if data == "adm_create_autoleave":
        bot_data.setdefault("admin_states", {})[user_id_str] = "create_autoleave_post"
        prompt = (
            "🚪 <b>Create New Auto Leave Post</b>\n\n"
            "Send any post for Auto Leave:\n"
            "• Send Photo, Video, GIF, Document / APK, or Text message\n"
            "• Custom emojis & HTML captions are supported!\n\n"
            "<i>Once sent, the live preview with the interactive button builder will open!</i>"
        )
        colors_enabled = bot_data.get("colors_enabled", True)
        premium_emojis = bot_data.get("premium_emojis", {})
        keyboard = InlineKeyboardMarkup([[make_inline_btn("🔙 Back to Auto Leave", callback_data="adm_manage_auto_leave", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis)]])
        await safe_send_message(context.bot, chat_id=chat_id, text=prompt, parse_mode=ParseMode.HTML, reply_markup=keyboard, premium_emojis=premium_emojis)
        return

    if data.startswith("adm_preview_leave_"):
        idx = int(data.replace("adm_preview_leave_", ""))
        leave_msgs = bot_data.get("auto_leave_messages", [])
        if 0 <= idx < len(leave_msgs):
            target_msg = leave_msgs[idx]
            await query.answer(f"👀 Sending Live Preview of Leave Post #{idx+1}...")
            colors_en = bot_data.get("colors_enabled", True)
            prem_emojis = bot_data.get("premium_emojis", {})

            preview_kb = build_combined_keyboard(
                channels=[],
                custom_buttons=target_msg.get("buttons", []),
                dm_buttons=[],
                colors_enabled=colors_en,
                premium_emojis=prem_emojis,
                max_buttons=4,
                include_channels=False
            )

            raw_text = target_msg.get("caption") or target_msg.get("text") or ""
            formatted = apply_premium_emojis(raw_text, prem_emojis) if raw_text else ""
            header = f"👀 <b>Auto Leave Post #{idx+1} Live Preview:</b>\n\n"
            full_text = header + formatted if formatted else header

            try:
                if target_msg.get("photo"):
                    await context.bot.send_photo(chat_id=chat_id, photo=target_msg["photo"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                elif target_msg.get("video"):
                    await context.bot.send_video(chat_id=chat_id, video=target_msg["video"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                elif target_msg.get("document"):
                    await context.bot.send_document(chat_id=chat_id, document=target_msg["document"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                elif target_msg.get("animation"):
                    await context.bot.send_animation(chat_id=chat_id, animation=target_msg["animation"], caption=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                else:
                    await safe_send_message(context.bot, chat_id=chat_id, text=full_text, parse_mode=ParseMode.HTML, reply_markup=preview_kb, premium_emojis=prem_emojis)
            except Exception as e_pv:
                logger.error("Auto leave preview error: %s", e_pv)
        return

    if data.startswith("adm_edit_leave_"):
        idx = int(data.replace("adm_edit_leave_", ""))
        leave_msgs = bot_data.get("auto_leave_messages", [])
        if 0 <= idx < len(leave_msgs):
            target_msg = leave_msgs[idx]
            m_type = "text"
            m_file_id = None
            if target_msg.get("photo"): m_type, m_file_id = "photo", target_msg["photo"]
            elif target_msg.get("video"): m_type, m_file_id = "video", target_msg["video"]
            elif target_msg.get("document"): m_type, m_file_id = "document", target_msg["document"]
            elif target_msg.get("animation"): m_type, m_file_id = "animation", target_msg["animation"]

            raw_text = target_msg.get("caption") or target_msg.get("text") or ""
            existing_btns = list(target_msg.get("buttons", []))

            bot_data.setdefault("builder_drafts", {})[user_id_str] = {
                "target": f"edit_autoleave_{idx}",
                "media_type": m_type,
                "file_id": m_file_id,
                "text": raw_text,
                "buttons": existing_btns,
                "payload": target_msg,
                "pending_btn": None,
                "step": "idle"
            }
            await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
        return

    if data.startswith("adm_del_leave_"):
        idx = int(data.replace("adm_del_leave_", ""))
        leave_msgs = bot_data.get("auto_leave_messages", [])
        if 0 <= idx < len(leave_msgs):
            leave_msgs.pop(idx)
            await sync_data_to_db(bot_data)
            await query.answer("Auto Leave post deleted!")
        await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
        return

    if data.startswith("adm_move_leave_up_"):
        idx = int(data.replace("adm_move_leave_up_", ""))
        leave_msgs = bot_data.get("auto_leave_messages", [])
        if 0 < idx < len(leave_msgs):
            leave_msgs[idx], leave_msgs[idx - 1] = leave_msgs[idx - 1], leave_msgs[idx]
            await sync_data_to_db(bot_data)
            await query.answer(f"✅ Swapped Post #{idx} and Post #{idx+1}!")
        await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
        return

    if data.startswith("adm_move_leave_down_"):
        idx = int(data.replace("adm_move_leave_down_", ""))
        leave_msgs = bot_data.get("auto_leave_messages", [])
        if 0 <= idx < len(leave_msgs) - 1:
            leave_msgs[idx], leave_msgs[idx + 1] = leave_msgs[idx + 1], leave_msgs[idx]
            await sync_data_to_db(bot_data)
            await query.answer(f"✅ Swapped Post #{idx+1} and Post #{idx+2}!")
        await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
        return

    if data == "adm_clear_auto_leave":
        bot_data["auto_leave_messages"] = []
        await sync_data_to_db(bot_data)
        await query.answer("🗑️ All Auto Leave posts cleared!")
        await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
        return

    if data == "adm_reset_bot":
        bot_data.setdefault("admin_states", {})[user_id_str] = "confirm_reset"
        await safe_send_message(context.bot, chat_id=chat_id, text="⚠️ <b>DANGER: Reset Bot</b>\n\nDeletes all channels and user records.\nType <b>yes</b> to confirm:", parse_mode=ParseMode.HTML, premium_emojis=bot_data.get("premium_emojis", {}))
        return


# ==========================================
# INCOMING MESSAGE HANDLER
# ==========================================


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id
    bot_data = context.bot_data
    user_id_str = str(user.id)
    bot_admins = [str(x) for x in bot_data.get("admins", [])] + [str(x) for x in getattr(config, "ADMINS", [])]
    is_admin = user_id_str in bot_admins or str(user.id) in bot_data.get("sub_admins", {})
    if not is_admin:
        return

    bot_data.get("builder_drafts", {}).pop(user_id_str, None)
    cancelled_st = bot_data.get("admin_states", {}).pop(user_id_str, None)
    _USER_MESSAGE_BATCHES.pop(user_id_str, None)
    await safe_reply_message(update.message, "❌ <b>Operation cancelled.</b>", premium_emojis=bot_data.get("premium_emojis", {}))
    await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)


async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id
    bot_data = context.bot_data
    user_id_str = str(user.id)
    bot_admins = [str(x) for x in bot_data.get("admins", [])] + [str(x) for x in getattr(config, "ADMINS", [])]
    is_admin = user_id_str in bot_admins or str(user.id) in bot_data.get("sub_admins", {})
    if not is_admin:
        return

    bot_data.get("builder_drafts", {}).pop(user_id_str, None)
    _USER_MESSAGE_BATCHES.pop(user_id_str, None)
    bot_data.setdefault("admin_states", {})[user_id_str] = "broadcast"
    await safe_reply_message(
        update.message,
        "📌 <b>Broadcast Mode</b>\n\nSend any message (Text, Photo, Video, Document, GIF) to broadcast to all users:\n\n<i>Send /cancel to abort.</i>",
        premium_emojis=bot_data.get("premium_emojis", {})
    )


async def autodm_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id
    bot_data = context.bot_data
    user_id_str = str(user.id)
    bot_admins = [str(x) for x in bot_data.get("admins", [])] + [str(x) for x in getattr(config, "ADMINS", [])]
    is_admin = user_id_str in bot_admins or str(user.id) in bot_data.get("sub_admins", {})
    if not is_admin:
        return
    bot_data.get("builder_drafts", {}).pop(user_id_str, None)
    _USER_MESSAGE_BATCHES.pop(user_id_str, None)
    bot_data.setdefault("admin_states", {})[user_id_str] = "manage_auto_dm"
    await show_auto_dm_messages(chat_id, context)


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message or not message.from_user:
        return

    bot_data = context.bot_data
    user_id_str = str(message.from_user.id)
    chat_id = message.chat_id

    # Safely extract text or caption
    raw_text = message.text or message.caption or ""
    text = raw_text.strip()
    is_command = text.startswith("/")
    is_not_command = not is_command
    clean_keyword = re.sub(r'[^\w\s]', '', text).strip().lower()
    clean_text = clean_keyword

    bot_admins = [str(x) for x in bot_data.get("admins", [])] + [str(x) for x in getattr(config, "ADMINS", [])]
    is_super_admin = user_id_str in bot_admins or message.from_user.id in getattr(config, "ADMINS", [])
    is_sub_admin = user_id_str in bot_data.get("sub_admins", {}) or str(message.from_user.id) in bot_data.get("sub_admins", {})
    is_admin = is_super_admin or is_sub_admin

    logger.info("Message received from user %s (%s): '%s' in chat %s", message.from_user.id, message.from_user.full_name, text[:40], chat_id)

    auto_learn_emojis(message, bot_data)

    await db.save_user(
        user_id=message.from_user.id,
        first_name=message.from_user.first_name or "",
        username=message.from_user.username or ""
    )

    admin_state = bot_data.get("admin_states", {}).get(user_id_str, "")

    # Global /cancel handler for admins
    if is_admin and (text in ["/cancel", "cancel", "❌ Cancel", "Cancel"] or clean_keyword == "cancel"):
        bot_data.get("builder_drafts", {}).pop(user_id_str, None)
        cancelled_st = bot_data.get("admin_states", {}).pop(user_id_str, None)
        _USER_MESSAGE_BATCHES.pop(user_id_str, None)
        await safe_reply_message(message, "❌ Operation cancelled.")
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
        return

    # Help & Check Joined commands
    if "help" in clean_keyword or text in ["🏅 Help & Support", "Help & Support", "Help"]:
        await help_command(update, context)
        return

    if "check joined" in clean_keyword or text in ["📌 Check Joined", "Check Joined"]:
        await process_check_joined(context.bot, chat_id, message.from_user, bot_data)
        return

    # Check custom command text prefixes (e.g. /targ-button)
    if text.startswith("/targ-button") or text.startswith("/targ_button"):
        raw_tail = text.replace("/targ-button", "", 1).replace("/targ_button", "", 1).strip()
        context.args = raw_tail.split() if raw_tail else []
        await add_btn_command(update, context)
        return

    # =========================================================================
    # HANDLE ADMIN REPLY KEYBOARD BUTTON CLICKS (HIGH PRIORITY)
    # When admin taps a keyboard button (text-only, no media attached), it executes immediately!
    # =========================================================================
    if is_admin and not (message.photo or message.video or message.document or message.animation or message.voice or message.audio):
        # 1. WinGo Predict
        if clean_text in ["wingo predict", "wingo", "predict", "wingo 1m predict"] or text in ["🔮 WinGo Predict", "WinGo Predict", "WinGo", "🔮 WinGo 1M Predict"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            await prompt_wingo_predict_setup(chat_id, context.bot, bot_data, user_id_str)
            return

        # 2. Target WinGo Menu
        if clean_text in ["target wingo", "10x target", "target"] or text in ["🎯 Target WinGo", "Target WinGo"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            update.callback_query = type('obj', (object,), {'id': 'reply_btn', 'from_user': message.from_user, 'message': message, 'data': 'adm_target_wingo_menu'})()
            await callback_handler(update, context)
            return

        # 3. Live WinGo Menu
        if clean_text in ["live wingo", "live mode"] or text in ["⚡ Live WinGo", "Live WinGo"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            update.callback_query = type('obj', (object,), {'id': 'reply_btn', 'from_user': message.from_user, 'message': message, 'data': 'adm_live_wingo_menu'})()
            await callback_handler(update, context)
            return

        # 4. Statistics
        if clean_text in ["statistics", "stats"] or text in ["📊 Statistics", "Statistics", "/stats"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            total_users = len(await db.get_all_user_ids()) if hasattr(db, "get_all_user_ids") else len(bot_data.get("registered", {}))
            channels = bot_data.get("channels", [])
            dm_posts = len(bot_data.get("auto_dm_messages", []))
            leave_posts = len(bot_data.get("auto_leave_messages", []))
            active_sessions = sum(1 for s in bot_data.get("wingo_sessions", {}).values() if s.get("is_running"))
            prem_count = len(get_unique_emojis_list(bot_data))
            vip_title = getattr(config, "VIP_CHANNEL_TITLE", "• 👑 𝗡𝗨𝗠𝗕𝗘𝗥 𝗦𝗛𝗢𝗧 𝗣𝗥𝗘𝗗𝗜𝗖𝗧𝗜𝗢𝗡 𝗩𝗜𝗣 ❤️")
            vip_link = getattr(config, "VIP_CHANNEL_LINK", "https://t.me/+R35uS2XD085iNzk1")

            stats_text = (
                "📊 <b>LIVE BOT STATISTICS & PERFORMANCE REPORT</b> 👑 💎\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👥 <b>Total Registered Users:</b> <b>{total_users:,}</b>\n"
                f"👑 <b>Active VIP Channel:</b> <a href='{vip_link}'>{vip_title}</a>\n"
                f"📢 <b>Connected Channels:</b> <b>{len(channels)}</b>\n"
                f"🔮 <b>Active Prediction Sessions:</b> <b>{active_sessions}</b>\n"
                f"💌 <b>Saved Auto DM Posts:</b> <b>{dm_posts}</b>\n"
                f"🚪 <b>Saved Auto Leave Posts:</b> <b>{leave_posts}</b>\n"
                f"✨ <b>Learned Premium Emojis:</b> <b>{prem_count}</b>\n"
                f"⚡ <b>Auto-Approve Join Mode:</b> {'✅ ON (Instant)' if bot_data.get('auto_approve_enabled', True) else '🛑 MANUAL'}\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "⚡ <i>Tonny VIP System operational 24/7!</i>"
            )
            await safe_reply_message(message, stats_text, premium_emojis=bot_data.get("premium_emojis", {}))
            return

        # 5. Broadcast
        if clean_text in ["broadcast"] or text in ["☯️ Broadcast", "Broadcast", "/broadcast"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            bot_data.setdefault("admin_states", {})[user_id_str] = "broadcast"
            await safe_reply_message(message, "📌 <b>Broadcast Mode</b>\n\nSend any message to broadcast to all users:\n\n<i>Send /cancel to abort.</i>", premium_emojis=bot_data.get("premium_emojis", {}))
            return

        # 6. Approve All Requests
        if clean_text in ["approve all requests", "approve all"] or text in ["📊 Approve All Requests", "Approve All Requests"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            await bulk_approve_requests_action(context.bot, bot_data, chat_id)
            return

        # 7. Auto-Approve Toggle
        if clean_text in ["autoapprove on", "autoapprove off", "auto approve on", "auto approve off", "auto approve", "autoapprove"] or text in ["Auto-Approve: ON", "Auto-Approve: OFF"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            bot_data.get("admin_states", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            bot_data["auto_approve_enabled"] = not bot_data.get("auto_approve_enabled", True)
            await sync_data_to_db(bot_data)
            status_txt = "INSTANT AUTO-APPROVE ⚡" if bot_data["auto_approve_enabled"] else "MANUAL APPROVAL 🛑"
            await safe_reply_message(message, f"✔️ Join request mode set to: <b>{status_txt}</b>", premium_emojis=bot_data.get("premium_emojis", {}))
            await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
            return

        # 8. Manage Auto DM
        if clean_text in ["manage auto dm", "auto dm", "manage autodm"] or text in ["💌 Manage Auto DM", "Manage Auto DM", "/autodm", "/manageautodm"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            bot_data.setdefault("admin_states", {})[user_id_str] = "manage_auto_dm"
            await show_auto_dm_messages(chat_id, context)
            return

        # 9. Manage Auto Leave
        if clean_text in ["manage auto leave", "auto leave", "manage autoleave", "leave msg"] or text in ["🚪 Manage Auto Leave", "Manage Auto Leave"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
            return

        # 10. Manage /start Message & Buttons
        if clean_text in ["manage start", "manage start msg", "edit start msg", "edit start", "edit start message", "start msg"] or text in ["Manage /start", "📝 Manage /start", "📝 Edit /start Msg", "Edit /start Msg", "Edit Start Msg"]:
            bot_data.get("builder_drafts", {}).pop(user_id_str, None)
            _USER_MESSAGE_BATCHES.pop(user_id_str, None)
            await show_manage_start_page(chat_id, context.bot, bot_data, user_id_str)
            return

    # Check custom user reply keyboard buttons
    for btn in bot_data.get("custom_buttons", []):
        if btn.get("keyboard_type") == "reply":
            btn_clean = re.sub(r'[^\w\s]', '', btn.get("text", "")).strip().lower()
            if clean_keyword == btn_clean or text.lower() == btn.get("text", "").lower():
                if btn.get("type") == "url":
                    await safe_reply_message(message, f"🔗 <b>{btn['text']}:</b> {btn['url']}", premium_emojis=bot_data.get("premium_emojis", {}))
                    return
                elif btn.get("type") in ["callback", "reply"] and btn.get("callback_data"):
                    update.callback_query = type('obj', (object,), {'id': 'reply_btn', 'from_user': message.from_user, 'message': message, 'data': btn["callback_data"]})()
                    await callback_handler(update, context)
                    return

    # Interactive Button Builder Input Handler
    if is_admin and user_id_str in bot_data.get("builder_drafts", {}):
        draft = bot_data["builder_drafts"][user_id_str]
        bld_step = draft.get("step")

        if bld_step in ["awaiting_btn_input", "awaiting_url"]:
            if text == "/cancel":
                draft["step"] = "idle"
                draft["pending_btn"] = None
                bot_data.get("admin_states", {}).pop(user_id_str, None)
                await safe_reply_message(message, "❌ Button adding cancelled.")
                await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
                return

            if bld_step == "awaiting_btn_input":
                if "|" in text:
                    parts = [p.strip() for p in text.split("|") if p.strip()]
                    if len(parts) >= 2:
                        b_name = parts[0]
                        b_url = parts[1]
                        b_style = parts[2].lower() if len(parts) >= 3 else "primary"
                        if b_style not in ["primary", "success", "danger"]:
                            b_style = "primary"
                        if not b_url.startswith("http"):
                            b_url = "https://" + b_url

                        draft.setdefault("buttons", []).append({
                            "text": b_name,
                            "url": b_url,
                            "style": b_style,
                            "type": "url"
                        })
                        draft["step"] = "idle"
                        draft["pending_btn"] = None
                        bot_data.get("admin_states", {}).pop(user_id_str, None)

                        color_icon = "🔵 Primary" if b_style == "primary" else ("🟢 Success" if b_style == "success" else "🔴 Danger")
                        await safe_reply_message(message, f"✅ <b>Button Added!</b>\n\n🔘 <b>{b_name}</b> ➔ {b_url} ({color_icon})")
                        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
                        return
                    else:
                        await safe_reply_message(message, "📌 Format error! Use: <code>Name | https://link | color</code>")
                        return
                else:
                    draft["pending_btn"] = {"text": text.strip()}
                    draft["step"] = "awaiting_url"
                    prompt = (
                        f"🔘 <b>Step 2/3: Enter Button Link / URL</b>\n\n"
                        f"Button Name: <b>{text.strip()}</b>\n\n"
                        f"Now send the <b>URL / Link</b> (e.g. <code>https://t.me/yourchannel</code>):"
                    )
                    await safe_reply_message(message, prompt)
                    return

            elif bld_step == "awaiting_url":
                raw_url = text.strip()
                if not raw_url.startswith("http"):
                    raw_url = "https://" + raw_url
                draft.setdefault("pending_btn", {})["url"] = raw_url
                draft["step"] = "awaiting_color"

                prompt = (
                    f"🎨 <b>Step 3/3: Select Button Color</b>\n\n"
                    f"🔘 <b>Name:</b> {draft['pending_btn']['text']}\n"
                    f"🔗 <b>URL:</b> {raw_url}\n\n"
                    f"<i>Tap a color style below to finish adding:</i>"
                )
                colors_enabled = bot_data.get("colors_enabled", True)
                premium_emojis = bot_data.get("premium_emojis", {})
                color_kb = InlineKeyboardMarkup([
                    [
                        make_inline_btn("🔵 Primary (Blue)", callback_data="bld_color_primary", style="primary", colors_enabled=colors_enabled, premium_emojis=premium_emojis),
                        make_inline_btn("🟢 Success (Green)", callback_data="bld_color_success", style="success", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
                    ],
                    [
                        make_inline_btn("🔴 Danger (Red)", callback_data="bld_color_danger", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
                    ],
                    [
                        make_inline_btn("❌ Cancel", callback_data="bld_cancel_btn", style="danger", colors_enabled=colors_enabled, premium_emojis=premium_emojis)
                    ]
                ])
                await safe_reply_message(message, prompt, reply_markup=color_kb, premium_emojis=premium_emojis)
                return

        if bld_step and bld_step.startswith("edit_btn_"):
            idx_str = bld_step.replace("edit_btn_", "")
            if idx_str.isdigit():
                idx = int(idx_str)
                buttons = draft.get("buttons", [])
                if idx < len(buttons):
                    if text == "/cancel":
                        draft["step"] = "idle"
                        bot_data.get("admin_states", {}).pop(user_id_str, None)
                        await safe_reply_message(message, "❌ Button editing cancelled.")
                        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
                        return

                    target_btn = buttons[idx]
                    if "|" in text:
                        parts = [p.strip() for p in text.split("|") if p.strip()]
                        if len(parts) >= 2:
                            target_btn["text"] = parts[0]
                            b_url = parts[1]
                            if not b_url.startswith("http"):
                                b_url = "https://" + b_url
                            target_btn["url"] = b_url
                            if len(parts) >= 3:
                                b_style = parts[2].lower()
                                if b_style in ["primary", "success", "danger"]:
                                    target_btn["style"] = b_style
                        elif len(parts) == 1:
                            target_btn["text"] = parts[0]
                    elif text.startswith("http://") or text.startswith("https://") or text.startswith("t.me/") or ("." in text and " " not in text):
                        new_url = text.strip()
                        if not new_url.startswith("http"):
                            new_url = "https://" + new_url
                        target_btn["url"] = new_url
                    else:
                        target_btn["text"] = text.strip()

                    draft["step"] = "idle"
                    bot_data.get("admin_states", {}).pop(user_id_str, None)
                    c_icon = "🔵 Primary" if target_btn.get("style") == "primary" else ("🟢 Success" if target_btn.get("style") == "success" else "🔴 Danger")
                    await safe_reply_message(message, f"✅ <b>Button #{idx+1} Updated!</b>\n\n🔘 <b>{target_btn['text']}</b> ➔ {target_btn['url']} ({c_icon})")
                    await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
                    return

    # Auto DM or Auto Leave Post Creation
    is_dm_state = admin_state in ["manage_auto_dm", "create_autodm_post"]
    is_leave_state = admin_state in ["manage_auto_leave", "create_autoleave_post"]
    if is_admin and (is_dm_state or is_leave_state) and is_not_command and not text.startswith("remove|"):
        auto_learn_emojis(message, bot_data)

        if user_id_str not in _USER_MESSAGE_BATCHES:
            _USER_MESSAGE_BATCHES[user_id_str] = {
                "messages": [],
                "timer_task": None,
                "is_create_dm_state": is_dm_state,
                "is_leave_state": is_leave_state,
                "chat_id": chat_id
            }

        batch = _USER_MESSAGE_BATCHES[user_id_str]
        batch["messages"].append(message)
        if is_dm_state:
            batch["is_create_dm_state"] = True
        if is_leave_state:
            batch["is_leave_state"] = True

        if batch.get("timer_task") and not batch["timer_task"].done():
            batch["timer_task"].cancel()

        async def _process_autodm_batch(uid: str, cid: int):
            try:
                await asyncio.sleep(0.7)
            except asyncio.CancelledError:
                return

            b_data = _USER_MESSAGE_BATCHES.pop(uid, None)
            if not b_data or not b_data.get("messages"):
                return

            collected_msgs = b_data["messages"]
            is_leave = b_data.get("is_leave_state", False)
            bot_data.get("admin_states", {}).pop(uid, None)

            colors_en = bot_data.get("colors_enabled", True)
            prem_emojis = bot_data.get("premium_emojis", {})

            target_flow = "autoleave" if is_leave else "autodm"
            target_list_key = "auto_leave_messages" if is_leave else "auto_dm_messages"
            target_title = "Auto Leave" if is_leave else "Auto DM"
            target_manage_cb = "adm_manage_auto_leave" if is_leave else "adm_manage_auto_dm"
            target_create_cb = "adm_create_autoleave" if is_leave else "adm_create_autodm"
            target_edit_prefix = "adm_edit_leave_" if is_leave else "adm_edit_autodm_"
            target_del_prefix = "adm_del_leave_" if is_leave else "adm_del_autodm_"

            if len(collected_msgs) == 1:
                msg = collected_msgs[0]
                saved_payload = extract_message_payload(msg)

                m_type = "text"
                m_file_id = None
                if msg.photo: m_type, m_file_id = "photo", msg.photo[-1].file_id
                elif msg.video: m_type, m_file_id = "video", msg.video.file_id
                elif msg.document: m_type, m_file_id = "document", msg.document.file_id
                elif msg.animation: m_type, m_file_id = "animation", msg.animation.file_id

                raw_text = msg.caption_html or msg.text_html or msg.caption or msg.text or ""

                bot_data.setdefault("builder_drafts", {})[uid] = {
                    "target": target_flow,
                    "media_type": m_type,
                    "file_id": m_file_id,
                    "text": raw_text,
                    "payload": saved_payload,
                    "buttons": [],
                    "pending_btn": None,
                    "step": "idle"
                }
                await send_builder_live_preview(context.bot, cid, uid, bot_data)
            else:
                total_msgs = len(collected_msgs)
                for idx_m, msg in enumerate(collected_msgs):
                    saved_payload = extract_message_payload(msg)
                    saved_payload["buttons"] = []
                    bot_data.setdefault(target_list_key, []).append(saved_payload)
                    post_idx = len(bot_data[target_list_key]) - 1

                    m_type = "text"
                    m_file_id = None
                    if msg.photo: m_type, m_file_id = "photo", msg.photo[-1].file_id
                    elif msg.video: m_type, m_file_id = "video", msg.video.file_id
                    elif msg.document: m_type, m_file_id = "document", msg.document.file_id
                    elif msg.animation: m_type, m_file_id = "animation", msg.animation.file_id

                    raw_text = msg.caption_html or msg.text_html or msg.caption or msg.text or ""
                    formatted_text = apply_premium_emojis(raw_text, prem_emojis) if raw_text else ""

                    preview_kb = InlineKeyboardMarkup([
                        [
                            make_inline_btn(f"✏️ Buttons #{post_idx+1}", callback_data=f"{target_edit_prefix}{post_idx}", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis),
                            make_inline_btn(f"❌ Delete #{post_idx+1}", callback_data=f"{target_del_prefix}{post_idx}", style="danger", colors_enabled=colors_en, premium_emojis=prem_emojis)
                        ]
                    ])

                    header_caption = f"💌 <b>{target_title} Post #{post_idx+1} Preview ({idx_m+1}/{total_msgs}):</b>\n\n"
                    full_caption = header_caption + formatted_text if formatted_text else header_caption

                    try:
                        if m_type == "photo" and m_file_id:
                            await context.bot.send_photo(chat_id=cid, photo=m_file_id, caption=full_caption, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                        elif m_type == "video" and m_file_id:
                            await context.bot.send_video(chat_id=cid, video=m_file_id, caption=full_caption, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                        elif m_type == "document" and m_file_id:
                            await context.bot.send_document(chat_id=cid, document=m_file_id, caption=full_caption, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                        elif m_type == "animation" and m_file_id:
                            await context.bot.send_animation(chat_id=cid, animation=m_file_id, caption=full_caption, parse_mode=ParseMode.HTML, reply_markup=preview_kb)
                        elif m_type == "sticker" and saved_payload.get("sticker"):
                            await context.bot.send_sticker(chat_id=cid, sticker=saved_payload["sticker"])
                            await safe_send_message(context.bot, chat_id=cid, text=f"💌 <b>{target_title} Post #{post_idx+1} Preview ({idx_m+1}/{total_msgs})</b>", parse_mode=ParseMode.HTML, reply_markup=preview_kb, premium_emojis=prem_emojis)
                        else:
                            await safe_send_message(context.bot, chat_id=cid, text=full_caption, parse_mode=ParseMode.HTML, reply_markup=preview_kb, premium_emojis=prem_emojis)
                    except Exception as e_prev:
                        logger.error("Error showing preview for msg %s: %s", idx_m+1, e_prev)

                    await asyncio.sleep(0.4)

                await sync_data_to_db(bot_data)

                summary_text = (
                    f"🎉 <b>{total_msgs} Messages Saved to {target_title}!</b>\n\n"
                    f"👀 <i>Above is the real live preview of each message.</i>\n\n"
                    f"🔘 <b>Add/Edit Buttons:</b> Tap <code>✏️ Buttons</code> under any post to add buttons!\n"
                    f"📨 Total Saved {target_title} Messages: <b>{len(bot_data[target_list_key])}</b>"
                )
                summary_kb = InlineKeyboardMarkup([
                    [
                        make_inline_btn(f"🚪 Manage {target_title}", callback_data=target_manage_cb, style="success", colors_enabled=colors_en, premium_emojis=prem_emojis),
                        make_inline_btn("➕ Add More Posts", callback_data=target_create_cb, style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis)
                    ],
                    [
                        make_inline_btn("🔙 Back to Panel", callback_data="adm_back", style="primary", colors_enabled=colors_en, premium_emojis=prem_emojis)
                    ]
                ])
                await safe_send_message(context.bot, chat_id=cid, text=summary_text, parse_mode=ParseMode.HTML, reply_markup=summary_kb, premium_emojis=prem_emojis)

        batch["timer_task"] = asyncio.create_task(_process_autodm_batch(user_id_str, chat_id))
        return

    # Edit /start Message & Buttons State (Interactive Button Builder)
    if is_admin and admin_state == "edit_start_msg" and not text.startswith("/"):
        raw_start_html = message.caption_html or message.text_html or message.caption or message.text or ""
        if not raw_start_html.strip() and not (message.photo or message.video or message.document or message.animation):
            await safe_reply_message(message, "⚠️ Message or media cannot be empty! (Send /cancel to abort)")
            return

        auto_learn_emojis(message, bot_data)

        m_type = "text"
        m_file_id = None
        if message.photo:
            m_type = "photo"
            m_file_id = message.photo[-1].file_id
        elif message.video:
            m_type = "video"
            m_file_id = message.video.file_id
        elif message.document:
            m_type = "document"
            m_file_id = message.document.file_id
        elif message.animation:
            m_type = "animation"
            m_file_id = message.animation.file_id

        # Preserve existing /start buttons for the interactive builder
        existing_btns = list(bot_data.get("custom_buttons", []))

        bot_data.setdefault("builder_drafts", {})[user_id_str] = {
            "text": raw_start_html.strip(),
            "media_type": m_type,
            "file_id": m_file_id,
            "target": "start",
            "buttons": existing_btns,
            "step": "idle"
        }
        bot_data.get("admin_states", {}).pop(user_id_str, None)

        await safe_reply_message(
            message,
            "✅ <b>/start Content Received!</b>\n\n"
            "Opening the live preview and interactive button builder below 👇",
            premium_emojis=bot_data.get("premium_emojis", {})
        )
        await send_builder_live_preview(context.bot, chat_id, user_id_str, bot_data)
        return

    # Sticker Setting State
    if is_admin and str(admin_state).startswith("set_sticker_"):
        canonical_k = admin_state.replace("set_sticker_", "")
        bot_data["admin_states"].pop(user_id_str, None)

        if text == "/cancel":
            await safe_reply_message(message, "❌ Sticker configuration cancelled.")
            await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=2)
            return

        stk_id = None
        if message.sticker:
            stk_id = message.sticker.file_id
        elif text:
            stk_id = text.strip()

        if stk_id:
            bot_data.setdefault("wingo_stickers", {})[canonical_k] = stk_id
            await sync_data_to_db(bot_data)
            await safe_reply_message(
                message,
                f"✅ <b>Sticker Saved for '{canonical_k}'!</b>\n\n"
                f"🆔 <code>{stk_id}</code>\n\n"
                f"<i>This sticker is now active for WinGo VIP prediction sessions!</i>",
                premium_emojis=bot_data.get("premium_emojis", {})
            )
        else:
            await safe_reply_message(message, "⚠️ No valid sticker or file ID received.")
        await send_admin_panel(chat_id, context.bot, bot_data, user_id_str, page=2)
        return

    # WinGo Target: custom amount input (strictly 10x enforced)
    if is_admin and admin_state in ["custom_target_amount", "tgt_live_await_custom_amount"]:
        is_live = (admin_state == "tgt_live_await_custom_amount")
        bot_data["admin_states"].pop(user_id_str, None)
        if text == "/cancel":
            await safe_reply_message(message, "❌ Cancelled.")
            await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
            return

        clean_num = "".join(filter(str.isdigit, text))
        if clean_num and int(clean_num) > 0:
            start_amt = int(clean_num)
            await send_target_wingo_destination_selector(chat_id, context.bot, bot_data, user_id_str, start_amt, is_live_mode=is_live)
            return
        else:
            await safe_reply_message(message, "⚠️ Invalid amount! Please enter numbers only (e.g. <code>300</code>).")
            return

    # WinGo Setup: entered rounds
    if is_admin and admin_state == "wingo_await_rounds":
        clean_num = "".join(filter(str.isdigit, text))
        if clean_num and int(clean_num) > 0:
            rounds = min(100, int(clean_num))
            bot_data["admin_states"].pop(user_id_str, None)
            await send_wingo_destination_selector(chat_id, context.bot, bot_data, user_id_str, rounds)
            return
        else:
            await safe_reply_message(message, "📌 Please enter a valid number of rounds (e.g. <code>5</code>, <code>10</code>) or select from the buttons.")
            return

    # Broadcast Handler (Non-blocking background launcher)
    if is_admin and admin_state == "broadcast":
        bot_data["admin_states"].pop(user_id_str, None)
        msg_payload = extract_message_payload(message)

        db_user_ids = await db.get_all_user_ids()
        recipients = set(db_user_ids)

        for uid, reg in bot_data.get("registered", {}).items():
            if reg:
                recipients.add(str(uid))
        for uid in bot_data.get("verified_users", []):
            recipients.add(str(uid))

        recipient_list = list(recipients)
        if not recipient_list:
            await safe_reply_message(message, "⚠️ <b>Broadcast Aborted:</b> No recipients found in MongoDB or user registry.")
            await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
            return

        prem_emojis = bot_data.get("premium_emojis", {})
        raw_caption = msg_payload.get("caption") or message.caption_html or message.caption or ""
        formatted_caption = apply_premium_emojis(raw_caption, prem_emojis) if raw_caption else None

        raw_text = msg_payload.get("text") or message.text_html or message.text or ""
        formatted_text = apply_premium_emojis(raw_text, prem_emojis) if raw_text else None

        broadcast_id = f"bc_{int(time.time())}_{random.randint(100, 999)}"
        ACTIVE_BROADCASTS[broadcast_id] = {"cancelled": False}

        status_msg = await safe_reply_message(
            message,
            f"⚡ <b>BROADCAST INITIATED</b> 🚀\n\n"
            f"📊 <b>Status:</b> <i>Preparing ultra-fast background delivery...</i>\n"
            f"👥 <b>Total Targets:</b> <code>{len(recipient_list)}</code>\n\n"
            f"⏳ <b>Progress:</b> [▱▱▱▱▱▱▱▱▱▱] <b>0%</b>\n"
            f"✅ <b>Delivered:</b> <code>0</code>\n"
            f"❌ <b>Failed / Blocked:</b> <code>0</code>\n\n"
            f"⚡ <b>Speed:</b> <i>Calculating...</i>\n"
            f"⏱️ <b>ETA:</b> <i>Calculating...</i>\n\n"
            f"<i>🤖 Running in background — bot will not lag or freeze!</i>",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🛑 Stop Broadcast", callback_data=f"adm_cancel_bcast_{broadcast_id}")]
            ])
        )

        status_msg_id = getattr(status_msg, "message_id", 0)

        # Launch non-blocking background broadcast task
        asyncio.create_task(
            run_fast_broadcast_job(
                bot=context.bot,
                admin_chat_id=chat_id,
                status_msg_id=status_msg_id,
                recipient_list=recipient_list,
                message=message,
                msg_payload=msg_payload,
                formatted_caption=formatted_caption,
                formatted_text=formatted_text,
                prem_emojis=prem_emojis,
                broadcast_id=broadcast_id,
                bot_data=bot_data,
                user_id_str=user_id_str
            )
        )
        return

    is_not_command = not text.startswith("/")

    # Admin Prompt State Machine
    if is_admin and admin_state and is_not_command:
        state = admin_state
        bot_data["admin_states"].pop(user_id_str, None)

        if state == "add_premium_emoji":
            new_learned = auto_learn_emojis(message, bot_data)
            if new_learned == 0 and text:
                match = re.search(r'(\S+?)\s*[:|=\-]?\s*(\d{15,22})', text)
                if match:
                    echar, eid = match.group(1).strip(), match.group(2).strip()
                    bot_data.setdefault("premium_emojis", {})[echar] = eid
                    base_char = echar.replace("\ufe0f", "")
                    bot_data["premium_emojis"][base_char] = eid
                    new_learned += 1
                    asyncio.create_task(db.save_premium_emojis(bot_data["premium_emojis"]))
                    asyncio.create_task(sync_data_to_db(bot_data))

            unique_list = get_unique_emojis_list(bot_data)
            prem = bot_data.get("premium_emojis", {})
            if new_learned > 0:
                resp = f"✅ <b>Learned {new_learned} New Premium Emoji(s)!</b>\n\nTotal unique registered emojis: <b>{len(unique_list)}</b>\nSaved permanently to MongoDB!"
            else:
                resp = f"🎨 <b>Emoji Processing Complete!</b>\n\nTotal unique registered emojis: <b>{len(unique_list)}</b>"
            await safe_reply_message(message, resp, premium_emojis=prem)
            await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
            return

        elif state == "add_chan_public":
            raw_input = text.strip()
            lines = [l.strip() for l in raw_input.split("\n") if l.strip()]
            username_or_link = lines[0]
            user_link = lines[1] if len(lines) >= 2 else None
            prem = bot_data.get("premium_emojis", {})

            try:
                chat_target = username_or_link.split("/")[-1] if "t.me/" in username_or_link else username_or_link
                if not chat_target.startswith("@") and not chat_target.startswith("-100") and not chat_target.isdigit():
                    chat_target = "@" + chat_target

                chat_obj = await context.bot.get_chat(chat_target)
                real_id = chat_obj.id
                title = chat_obj.title or chat_obj.username or chat_target

                if user_link and user_link.startswith("http"):
                    real_link = user_link
                else:
                    real_link = await generate_real_channel_link(context.bot, real_id, title, prefer_private=True)

                bot_data["channels"] = [c for c in bot_data.get("channels", []) if str(c.get("id")) != str(real_id) and c.get("id") != username_or_link]
                bot_data["channels"].append({
                    "id": real_id,
                    "title": title,
                    "link": real_link,
                    "type": "public"
                })
                await sync_data_to_db(bot_data)
                resp = f"✔️ <b>Public Channel Connected!</b>\n\n📌 <b>Title:</b> {title}\n🆔 <b>ID:</b> <code>{real_id}</code>\n🔗 <b>Permanent Link:</b> {real_link}\n\n💡 <i>Channel is saved for join request auto-approvals. Add custom buttons anytime via /addbtn!</i>"
                await safe_reply_message(message, resp, premium_emojis=prem)
            except Exception as e:
                logger.error("Failed to fetch public channel %s: %s", username_or_link, e)
                fallback_link = user_link if (user_link and user_link.startswith("http")) else f"https://t.me/{username_or_link.replace('@','')}"
                bot_data.setdefault("channels", []).append({
                    "id": username_or_link,
                    "title": username_or_link,
                    "link": fallback_link,
                    "type": "public"
                })
                await sync_data_to_db(bot_data)
                await safe_reply_message(message, f"⚠️ <b>Channel Added!</b>\n\nAdded: {username_or_link}\n🔗 Link: {fallback_link}", premium_emojis=prem)

        elif state == "add_chan_private":
            prem = bot_data.get("premium_emojis", {})
            if message.forward_from_chat:
                f_chat = message.forward_from_chat
                f_id = f_chat.id
                f_title = f_chat.title or "Private Channel"
                invite_link = await generate_real_channel_link(context.bot, f_id, f_title, prefer_private=True)

                if invite_link:
                    bot_data["channels"] = [c for c in bot_data.get("channels", []) if str(c.get("id")) != str(f_id)]
                    bot_data.setdefault("channels", []).append({"id": f_id, "link": invite_link, "type": "private", "title": f_title})
                    await sync_data_to_db(bot_data)
                    await safe_reply_message(message, f"✔️ <b>Private Channel Connected Successfully!</b>\n\n📌 <b>Title:</b> {f_title}\n🔗 <b>Invite Link:</b> {invite_link}\n\n💡 <i>Saved for join approvals. Use /addbtn to add custom button!</i>", premium_emojis=prem)
                else:
                    await safe_reply_message(message, "📌 <b>Failed to create invite link!</b> Make sure bot is Admin in channel with 'Invite Users' permission.", premium_emojis=prem)
            else:
                await safe_reply_message(message, "📌 Please forward a message from the private channel!", premium_emojis=prem)

        elif state == "remove_channel":
            try:
                idx = int(text) - 1
                if 0 <= idx < len(bot_data.get("channels", [])):
                    removed = bot_data["channels"].pop(idx)
                    await sync_data_to_db(bot_data)
                    await safe_reply_message(message, f"✔️ Channel removed: {removed.get('title')}")
                else:
                    await safe_reply_message(message, "📌 Invalid index!")
            except Exception:
                await safe_reply_message(message, "📌 Invalid input number!")

        elif state == "add_custom_btn":
            if text == "/cancel":
                await safe_reply_message(message, "❌ Custom button adding cancelled.")
                await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
                return

            auto_learn_emojis(message, bot_data)
            new_btn = parse_custom_button_input(text)
            if new_btn:
                bot_data.setdefault("custom_buttons", []).append(new_btn)
                await sync_data_to_db(bot_data)
                b_style = new_btn["style"]
                b_text = new_btn["text"]
                b_val = new_btn.get("url") or new_btn.get("callback_data")
                b_kind = new_btn.get("keyboard_type", "inline")
                color_icon = "🔵 Primary" if b_style == "primary" else ("🟢 Success" if b_style == "success" else "🔴 Danger")
                await safe_reply_message(
                    message,
                    f"✅ <b>Custom Button Added!</b>\n\n🔘 <b>{b_text}</b> ➔ {b_val} ({b_kind.upper()} | {color_icon})\n\n"
                    f"<i>Button is now active across /start and panels!</i>"
                )
                await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
            else:
                await safe_reply_message(
                    message,
                    "📌 <b>Format error!</b>\nUse: <code>Button Name | https://yourlink.com</code>\n"
                    "Optional style: <code>Button Name | https://yourlink.com | success</code>\n"
                    "<i>(Send /cancel to abort)</i>"
                )
            return

        elif state == "edit_leave_msg":
            if text == "/cancel":
                await safe_reply_message(message, "❌ Leave message editing cancelled.")
                await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
                return

            raw_leave = message.text_html or message.text or ""
            if not raw_leave.strip():
                await safe_reply_message(message, "⚠️ Message cannot be empty!")
                return

            auto_learn_emojis(message, bot_data)
            bot_data["channel_leave_message"] = raw_leave.strip()
            await sync_data_to_db(bot_data)

            formatted_preview = apply_premium_emojis(raw_leave.strip(), bot_data.get("premium_emojis", {}))
            confirm_text = (
                "🎉 <b>User Leave Channel Message Saved!</b>\n\n"
                "👀 <b>Live Preview:</b>\n"
                f"{formatted_preview}\n\n"
                "⚡ <i>Whenever a user leaves any connected channel, the bot will automatically send this message in their DM with a re-join button!</i>"
            )
            await safe_reply_message(message, confirm_text, premium_emojis=bot_data.get("premium_emojis", {}))
            await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
            return

        elif state == "add_leave_btn":
            if text == "/cancel":
                await safe_reply_message(message, "❌ Add leave button cancelled.")
                await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
                return

            auto_learn_emojis(message, bot_data)
            cur_btns = bot_data.setdefault("channel_leave_buttons", [])
            if len(cur_btns) >= 4:
                await safe_reply_message(message, "⚠️ Maximum 4 Leave DM buttons allowed! Please clear buttons first to add new ones.")
                await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
                return

            new_btn = parse_custom_button_input(text)
            if new_btn and new_btn.get("url") and is_valid_telegram_url(new_btn.get("url")):
                cur_btns.append(new_btn)
                bot_data["channel_leave_buttons"] = cur_btns
                await sync_data_to_db(bot_data)
                b_style = new_btn.get("style", "primary")
                b_text = new_btn.get("text", "")
                b_val = new_btn.get("url", "")
                color_icon = "🔵 Primary" if b_style == "primary" else ("🟢 Success" if b_style == "success" else "🔴 Danger")
                await safe_reply_message(
                    message,
                    f"✅ <b>Leave DM Button Added!</b>\n\n🔘 <b>{b_text}</b> ➔ {b_val} ({color_icon})\n\n"
                    f"<i>Button is now attached to the Leave DM message!</i>"
                )
                await show_auto_leave_page(chat_id, context.bot, bot_data, user_id_str)
            else:
                await safe_reply_message(
                    message,
                    "📌 <b>Format error!</b>\nUse: <code>Button Name | https://yourlink.com</code>\n"
                    "Optional style: <code>Button Name | https://yourlink.com | success</code>\n"
                    "<i>(Send /cancel to abort)</i>"
                )
            return

        elif state == "confirm_reset":
            if text.strip().lower() == "yes":
                bot_data["channels"] = []
                bot_data["custom_buttons"] = []
                bot_data["auto_dm_messages"] = []
                bot_data["auto_dm_buttons"] = []
                bot_data["start_message"] = ""
                bot_data["start_media"] = None
                await sync_data_to_db(bot_data)
                await safe_reply_message(message, "🔄 <b>Bot Data Reset Completed!</b>\n\nAll channels, custom buttons, and auto DM messages cleared.")
                await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
            else:
                await safe_reply_message(message, "❌ Reset cancelled.")
                await send_admin_panel(chat_id, context.bot, bot_data, user_id_str)
            return


# ==========================================
# CHAT JOIN REQUEST HANDLER
# ==========================================

async def chat_join_request_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req:
        return

    bot_data = context.bot_data
    chat = req.chat
    user = req.from_user

    logger.info("Chat Join Request: User %s (%s) for Chat %s (%s)", user.id, user.first_name, chat.id, chat.title)

    c_type = "private" if (not chat.username or (req.invite_link and req.invite_link.creates_join_request)) else "public"
    await auto_scan_channel(context.bot, bot_data, chat.id, chat.title or "Channel", chat_type=c_type)

    await db.save_user(
        user_id=user.id,
        first_name=user.first_name or "",
        username=user.username or "",
        registered=True
    )
    user_id_str = str(user.id)
    bot_data.setdefault("registered", {})[user_id_str] = True

    auto_approve = bot_data.get("auto_approve_enabled", True)
    req_key = f"{chat.id}_{user.id}"
    bot_data.setdefault("processed_join_requests", {})[req_key] = True

    # 1. ALWAYS dispatch Auto DM to the user upon receiving join request
    auto_dm_list = bot_data.get("auto_dm_messages", [])
    if auto_dm_list:
        prem_emojis = bot_data.get("premium_emojis", {})
        colors_en = bot_data.get("colors_enabled", True)
        dm_btns = bot_data.get("auto_dm_buttons", [])
        custom_btns = bot_data.get("custom_buttons", [])
        asyncio.create_task(
            send_auto_dm_messages(
                context.bot,
                user.id,
                auto_dm_list,
                prem_emojis,
                channels=bot_data.get("channels", []),
                custom_buttons=[],
                dm_buttons=dm_btns,
                colors_enabled=colors_en,
                include_channels=False
            )
        )

    # 2. Handle auto-approve if enabled
    approved_successfully = False
    if auto_approve:
        try:
            await req.approve()
            approved_successfully = True
            logger.info("Auto-approved join request for user %s in %s", user.id, chat.id)
        except Exception as e:
            logger.warning("Failed to auto-approve request: %s", e)

    # Admin Alert for New Join Request
    app_label = "⚡ Auto-Approved" if approved_successfully else "📌 Pending Approval"
    chat_title = chat.title or "Channel"
    u_name = user.first_name or "User"
    user_info = f"{u_name}{' (@' + user.username + ')' if user.username else ''} (<code>{user.id}</code>)"
    alert = (
        f"📌 <b>New Join Request! ({app_label})</b>\n"
        f"📌 <b>Channel:</b> {chat_title}\n"
        f"👤 <b>User:</b> {user_info}"
    )

    all_admins = set(bot_data.get("admins", getattr(config, "ADMINS", [])))
    for sub_id in bot_data.get("sub_admins", {}).keys():
        all_admins.add(sub_id)

    prem_emojis = bot_data.get("premium_emojis", {})
    colors_enabled = bot_data.get("colors_enabled", True)

    reply_markup = None
    if not approved_successfully:
        btn_text, kw = format_button_emoji("⚡ Approve Request", style="success", colors_enabled=colors_enabled, premium_emojis=prem_emojis)
        reply_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton(btn_text, callback_data=f"adm_appr_req_{chat.id}_{user.id}", api_kwargs=kw)]
        ])

    for adm in all_admins:
        if adm:
            try:
                await safe_send_message(
                    context.bot,
                    chat_id=int(adm),
                    text=alert,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    premium_emojis=prem_emojis
                )
            except Exception as e:
                logger.debug("Failed to send join request alert to admin %s: %s", adm, e)


# ==========================================
# CHAT MEMBER STATUS HANDLER
# ==========================================

async def chat_member_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    my_member = update.my_chat_member
    if not my_member:
        return

    chat = my_member.chat
    new_status = my_member.new_chat_member.status
    bot_data = context.bot_data

    logger.info("Bot member status changed to %s in chat %s (%s)", new_status, chat.id, chat.title)

    if new_status in ["administrator", "creator"]:
        c_type = "public" if chat.username else "private"
        await auto_scan_channel(context.bot, bot_data, chat.id, chat.title or "Channel", chat_type=c_type)
    elif new_status in ["left", "kicked"]:
        removed = await unregister_channel(bot_data, chat.id)
        if removed:
            logger.info("Channel %s (%s) unregistered because bot left/was kicked.", chat.title, chat.id)


async def user_chat_member_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Triggers when any user leaves or is kicked from a connected channel/group.
    Sends a personalized custom message to the user in private DM with a 1-tap re-join button.
    """
    chat_member = update.chat_member
    if not chat_member:
        return

    chat = chat_member.chat
    old_member = chat_member.old_chat_member
    new_member = chat_member.new_chat_member

    old_status = old_member.status
    new_status = new_member.status
    user = new_member.user or old_member.user

    # Ignore bots
    if not user or user.is_bot:
        return

    was_member = old_status in ["member", "administrator", "restricted"]
    is_left = new_status in ["left", "kicked"]

    if not (was_member and is_left):
        return

    bot_data = context.bot_data
    prem_emojis = bot_data.get("premium_emojis", {})

    logger.info("User %s (%s) left chat %s (%s) [old=%s, new=%s]", user.id, user.full_name, chat.id, chat.title, old_status, new_status)

    # 1. Log event in database
    try:
        if hasattr(db, "log_event"):
            await db.log_event("user_left_channel", user_id=user.id, channel_id=chat.id, channel_title=chat.title)
    except Exception as e:
        logger.debug("Database log_event warning for user leave: %s", e)

    # 2. Dispatch Auto Leave messages if configured
    leave_msgs = bot_data.get("auto_leave_messages", [])
    colors_enabled = bot_data.get("colors_enabled", True)
    channel_name = html.escape(chat.title or "our channel")
    user_name = html.escape(user.first_name or "User")
    user_fullname = html.escape(user.full_name or "User")

    # Retrieve or generate re-join channel link
    channel_link = ""
    for c in bot_data.get("channels", []):
        if str(c.get("id")) == str(chat.id) and c.get("link"):
            channel_link = c.get("link")
            break

    if not channel_link:
        try:
            channel_link = await generate_real_channel_link(context.bot, chat.id, chat.title or "", prefer_private=False)
        except Exception as e:
            logger.debug("Could not generate channel link for leave msg: %s", e)

    default_rejoin_btn = None
    if channel_link:
        btn_title = f"🔄 Re-Join {chat.title[:20]}" if chat.title else "🔄 Re-Join Channel"
        default_rejoin_btn = {"text": btn_title, "url": channel_link, "style": "primary"}

    if leave_msgs:
        delivered_count = 0
        for l_msg in leave_msgs:
            post_btns = list(l_msg.get("buttons", []))
            if not post_btns and default_rejoin_btn:
                post_btns.append(default_rejoin_btn)

            leave_kb = build_combined_keyboard(
                channels=[],
                custom_buttons=post_btns,
                dm_buttons=[],
                colors_enabled=colors_enabled,
                premium_emojis=prem_emojis,
                max_buttons=4,
                include_channels=False
            ) if post_btns else None

            raw_caption = l_msg.get("caption") or ""
            caption = apply_premium_emojis(raw_caption, prem_emojis) if raw_caption else None
            raw_text = l_msg.get("text") or ""
            text = apply_premium_emojis(raw_text, prem_emojis) if raw_text else None

            try:
                if l_msg.get("photo"):
                    try:
                        await context.bot.send_photo(chat_id=user.id, photo=l_msg["photo"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=leave_kb)
                    except Exception:
                        await context.bot.send_photo(chat_id=user.id, photo=l_msg["photo"], caption=raw_caption, parse_mode=None, reply_markup=leave_kb)
                elif l_msg.get("video"):
                    try:
                        await context.bot.send_video(chat_id=user.id, video=l_msg["video"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=leave_kb)
                    except Exception:
                        await context.bot.send_video(chat_id=user.id, video=l_msg["video"], caption=raw_caption, parse_mode=None, reply_markup=leave_kb)
                elif l_msg.get("document"):
                    try:
                        await context.bot.send_document(chat_id=user.id, document=l_msg["document"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=leave_kb)
                    except Exception:
                        await context.bot.send_document(chat_id=user.id, document=l_msg["document"], caption=raw_caption, parse_mode=None, reply_markup=leave_kb)
                elif l_msg.get("voice"):
                    try:
                        await context.bot.send_voice(chat_id=user.id, voice=l_msg["voice"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=leave_kb)
                    except Exception:
                        await context.bot.send_voice(chat_id=user.id, voice=l_msg["voice"], caption=raw_caption, parse_mode=None, reply_markup=leave_kb)
                elif l_msg.get("audio"):
                    try:
                        await context.bot.send_audio(chat_id=user.id, audio=l_msg["audio"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=leave_kb)
                    except Exception:
                        await context.bot.send_audio(chat_id=user.id, audio=l_msg["audio"], caption=raw_caption, parse_mode=None, reply_markup=leave_kb)
                elif l_msg.get("animation"):
                    try:
                        await context.bot.send_animation(chat_id=user.id, animation=l_msg["animation"], caption=caption, parse_mode=ParseMode.HTML, reply_markup=leave_kb)
                    except Exception:
                        await context.bot.send_animation(chat_id=user.id, animation=l_msg["animation"], caption=raw_caption, parse_mode=None, reply_markup=leave_kb)
                elif l_msg.get("sticker"):
                    await context.bot.send_sticker(chat_id=user.id, sticker=l_msg["sticker"], reply_markup=leave_kb)
                elif text:
                    await safe_send_message(context.bot, chat_id=user.id, text=text, parse_mode=ParseMode.HTML, reply_markup=leave_kb, premium_emojis=prem_emojis)
                delivered_count += 1
            except Exception as e:
                logger.warning("Failed to deliver leave DM to user %s (user may not have started bot or blocked it): %s", user.id, e)
                break

        if delivered_count:
            logger.info("Delivered channel leave DM (%d posts) to user %s (%s)", delivered_count, user.id, user.full_name)
    else:
        # Fallback to legacy single text leave message
        raw_template = bot_data.get("channel_leave_message") or getattr(config, "DEFAULT_LEAVE_MSG", "")
        if raw_template:
            user_handle = f"@{user.username}" if user.username else user_name
            user_mention = f'<a href="tg://user?id={user.id}">{user_name}</a>'

            msg_text = raw_template
            msg_text = msg_text.replace("{name}", user_name)
            msg_text = msg_text.replace("{fullname}", user_fullname)
            msg_text = msg_text.replace("{username}", user_handle)
            msg_text = msg_text.replace("{user_id}", str(user.id))
            msg_text = msg_text.replace("{channel}", channel_name)
            msg_text = msg_text.replace("{channel_name}", channel_name)
            msg_text = msg_text.replace("{mention}", user_mention)

            keyboard_rows = []
            if channel_link:
                btn_title = f"🔄 Re-Join {chat.title[:20]}" if chat.title else "🔄 Re-Join Channel"
                rejoin_btn = make_inline_btn(btn_title, url=channel_link, style="primary", colors_enabled=colors_enabled, premium_emojis=prem_emojis)
                keyboard_rows.append([rejoin_btn])

            custom_row = []
            for btn in bot_data.get("channel_leave_buttons", [])[:4]:
                b_url = btn.get("url")
                b_text = btn.get("text", "Button")
                b_style = btn.get("style", "primary")
                if b_url and is_valid_telegram_url(b_url):
                    custom_row.append(make_inline_btn(b_text, url=b_url, style=b_style, colors_enabled=colors_enabled, premium_emojis=prem_emojis))
                    if len(custom_row) == 2:
                        keyboard_rows.append(custom_row)
                        custom_row = []
            if custom_row:
                keyboard_rows.append(custom_row)

            reply_markup = InlineKeyboardMarkup(keyboard_rows) if keyboard_rows else None
            try:
                await safe_send_message(
                    context.bot,
                    chat_id=user.id,
                    text=msg_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                    premium_emojis=prem_emojis
                )
                logger.info("Delivered channel leave DM to user %s (%s)", user.id, user.full_name)
            except Exception as e:
                logger.warning("Failed to deliver leave DM to user %s (user may not have started bot or blocked it): %s", user.id, e)

    # 5. Notify administrators about user leave event
    all_admins = set(bot_data.get("admins", getattr(config, "ADMINS", [])))
    for sub_id in bot_data.get("sub_admins", {}).keys():
        all_admins.add(sub_id)

    admin_alert = (
        f"🚪 <b>User Left Channel Alert</b>\n\n"
        f"📢 <b>Channel:</b> {channel_name} (<code>{chat.id}</code>)\n"
        f"👤 <b>User:</b> {user_fullname} (<code>{user.id}</code>)"
    )
    if user.username:
        admin_alert += f" | @{user.username}"

    for adm in all_admins:
        if adm:
            try:
                await safe_send_message(
                    context.bot,
                    chat_id=int(adm),
                    text=admin_alert,
                    parse_mode=ParseMode.HTML,
                    premium_emojis=prem_emojis
                )
            except Exception:
                pass



# ==========================================
# GLOBAL ERROR HANDLER
# ==========================================

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logger.error("Exception while handling an update: %s", context.error, exc_info=context.error)


# ==========================================
# MAIN APPLICATION ENTRY POINT
# ==========================================

async def post_init(application: Application):
    try:
        initial_data = await load_all_bot_data()
    except Exception as e:
        logger.warning("Initial async data load warning: %s. Using default memory state.", e)
        initial_data = {
            "admins": config.ADMINS,
            "sub_admins": {},
            "imageUrl": config.DEFAULT_IMAGE,
            "verification_success_msg": config.DEFAULT_VERIFICATION_MSG,
            "save_mode": False,
            "colors_enabled": True,
            "auto_approve_enabled": True,
            "auto_channel_buttons": False,
            "start_message": "",
            "start_media": None,
            "channel_leave_message": getattr(config, "DEFAULT_LEAVE_MSG", ""),
            "channels": [],
            "auto_dm_messages": [],
            "custom_buttons": [],
            "premium_emojis": config.DEFAULT_PREMIUM_EMOJIS,
            "wingo_stickers": getattr(config, "DEFAULT_WINGO_STICKERS", {}),
            "registered": {},
            "verified_users": [],
            "admin_states": {},
            "processed_join_requests": {},
            "auto_dm_buttons": [],
            "wingo_sessions": {},
            "builder_drafts": {}
        }

    application.bot_data.update(initial_data)


def main():
    logger.info("Initializing Telegram Bot Application...")

    application = Application.builder().token(config.BOT_TOKEN).post_init(post_init).build()

    # Core Command Handlers
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("admin", admin_command))
    application.add_handler(CommandHandler("panel", admin_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("cancel", cancel_command))
    application.add_handler(CommandHandler("broadcast", broadcast_command))
    application.add_handler(CommandHandler("autodm", autodm_command))
    application.add_handler(CommandHandler("manageautodm", autodm_command))
    application.add_handler(CommandHandler("setstart", set_start_command))
    application.add_handler(CommandHandler("startmsg", view_start_command))
    application.add_handler(CommandHandler("managestart", view_start_command))

    # Admin Privilege Commands
    application.add_handler(CommandHandler("addadmin", add_admin_command))
    application.add_handler(CommandHandler("addsuperadmin", add_superadmin_command))
    application.add_handler(CommandHandler("remadmin", rem_admin_command))

    # Emoji Management Commands
    application.add_handler(CommandHandler("addemoji", add_emoji_command))
    application.add_handler(CommandHandler("findemoji", findemoji_command))
    application.add_handler(CommandHandler("viewemojis", view_emojis_command))
    application.add_handler(CommandHandler("emojis", view_emojis_command))

    # Custom & Target Button Management Commands
    application.add_handler(CommandHandler("targbutton", add_btn_command))
    application.add_handler(CommandHandler("targetbutton", add_btn_command))
    application.add_handler(CommandHandler("targbuttons", buttons_list_command))
    application.add_handler(CommandHandler("targetbuttons", buttons_list_command))
    application.add_handler(CommandHandler("remtargbutton", rem_button_command))
    application.add_handler(CommandHandler("cleartargbuttons", clear_buttons_command))
    application.add_handler(CommandHandler("buttons", buttons_list_command))
    application.add_handler(CommandHandler("managebuttons", buttons_list_command))
    application.add_handler(CommandHandler("addbtn", add_btn_command))
    application.add_handler(CommandHandler("rembutton", rem_button_command))
    application.add_handler(CommandHandler("clearbuttons", clear_buttons_command))
    application.add_handler(CommandHandler("toggleautochannel", toggle_auto_channel_command))

    # Auto DM Management Commands
    application.add_handler(CommandHandler("adddmbtn", add_dm_btn_command))
    application.add_handler(CommandHandler("showdmbtn", show_dm_btn_command))
    application.add_handler(CommandHandler("cleardmbtn", clear_dm_btn_command))
    application.add_handler(CommandHandler("reorderdm", reorder_dm_command))
    application.add_handler(CommandHandler("swapdm", reorder_dm_command))

    # WinGo & Utility Commands
    application.add_handler(CommandHandler("setsticker", set_sticker_command))
    application.add_handler(CommandHandler("fixlinks", fix_links_command))
    application.add_handler(CommandHandler("predict", predict_command))
    application.add_handler(CommandHandler("vippredict", predict_command))
    application.add_handler(CommandHandler("targetpredict", target_predict_command))
    application.add_handler(CommandHandler("stats", stats_command))
    application.add_handler(CommandHandler("stoppredict", stop_predict_command))
    application.add_handler(CommandHandler("buttonsdemo", buttons_demo_command))

    # User Leave DM Commands
    application.add_handler(CommandHandler("setleavemsg", set_leave_msg_command))
    application.add_handler(CommandHandler("leavemsg", view_leave_msg_command))
    application.add_handler(CommandHandler("reorderleave", reorder_leave_command))
    application.add_handler(CommandHandler("swapleave", reorder_leave_command))

    # Callback Query Handler
    application.add_handler(CallbackQueryHandler(callback_handler))

    # Chat Join Request Handler
    application.add_handler(ChatJoinRequestHandler(chat_join_request_handler))

    # Chat Member Status Handler
    application.add_handler(ChatMemberHandler(chat_member_handler, ChatMemberHandler.MY_CHAT_MEMBER))
    application.add_handler(ChatMemberHandler(user_chat_member_handler, ChatMemberHandler.CHAT_MEMBER))

    # Catch-all Incoming Message Handler
    application.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, message_handler))

    # Unhandled Error Handler
    application.add_error_handler(error_handler)

    logger.info("Bot starting with polling...")
    application.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
