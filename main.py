import asyncio
import html
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("bot")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DB_PATH = os.getenv("DB_PATH", "bot.db")  # Railway Volume bo'lsa: /data/bot.db
ADMIN_IDS = {int(x) for x in os.environ["ADMIN_IDS"].split(",") if x.strip()}

DEFAULT_WELCOME = (
    "🎉 <b>Tabriklaymiz!</b>\n\n"
    "Siz barcha kanallarga a'zo bo'ldingiz. Botdan to'liq foydalanishingiz mumkin."
)
NOT_JOINED_MSG = (
    "❌ Siz shu guruhlarga qo'shilmadingiz, iltimos guruhlarga qo'shilib "
    "keyin savollaringizni bering.\n\n"
    "A'zo bo'lgach, <b>✅ Tasdiqlash</b> tugmasini bosing yoki xabaringizni qayta yuboring:"
)

# O'zbekiston vaqti (UTC+5, yozgi/qishki vaqt yo'q). Reklama vaqtlari shu bo'yicha.
TZ = timezone(timedelta(hours=5))

db: aiosqlite.Connection = None  # type: ignore
running_ads: set[int] = set()  # hozir yuborilayotgan reklamalar (ikki marta ketmasligi uchun)
known_groups: set[int] = set()


# ───────────────────────── DATABASE (SQLite) ─────────────────────────
async def init_db():
    global db
    folder = os.path.dirname(DB_PATH)
    if folder:
        os.makedirs(folder, exist_ok=True)
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.executescript(
        """
        CREATE TABLE IF NOT EXISTS channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER UNIQUE NOT NULL,
            title TEXT,
            url TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            full_name TEXT,
            verified INTEGER DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS groups (
            chat_id INTEGER PRIMARY KEY,
            title TEXT,
            is_admin INTEGER DEFAULT 0,
            active INTEGER DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS ads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target TEXT NOT NULL,            -- 'groups' | 'users'
            content_type TEXT NOT NULL,      -- 'text' | 'photo' | 'video'
            text TEXT,
            file_id TEXT,
            mode TEXT NOT NULL,              -- 'daily' | 'interval'
            schedule TEXT NOT NULL,          -- daily: '08:00,20:00'  interval: daqiqalar soni
            active INTEGER DEFAULT 1,
            last_sent REAL,
            sent_count INTEGER DEFAULT 0,
            last_result TEXT
        );
        """
    )
    try:  # eski bazalar uchun migratsiya
        await db.execute("ALTER TABLE users ADD COLUMN blocked INTEGER DEFAULT 0")
        await db.commit()
    except Exception:
        pass
    await db.execute(
        "INSERT OR IGNORE INTO settings(key, value) VALUES('welcome', ?)",
        (DEFAULT_WELCOME,),
    )
    await db.commit()


async def get_channels():
    cur = await db.execute("SELECT * FROM channels ORDER BY id")
    return await cur.fetchall()


async def add_channel(chat_id: int, title: str, url: str):
    await db.execute(
        "INSERT INTO channels(chat_id, title, url) VALUES(?,?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, url=excluded.url",
        (chat_id, title, url),
    )
    await db.commit()


async def delete_channel(cid: int):
    await db.execute("DELETE FROM channels WHERE id=?", (cid,))
    await db.commit()


async def get_welcome() -> tuple[str, str | None]:
    cur = await db.execute(
        "SELECT key, value FROM settings WHERE key IN ('welcome', 'welcome_photo')"
    )
    rows = dict(await cur.fetchall())
    return rows.get("welcome", DEFAULT_WELCOME), rows.get("welcome_photo")


async def set_welcome(text: str, photo_id: str | None = None):
    await db.execute(
        "INSERT INTO settings(key, value) VALUES('welcome', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (text,),
    )
    if photo_id:
        await db.execute(
            "INSERT INTO settings(key, value) VALUES('welcome_photo', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (photo_id,),
        )
    else:
        await db.execute("DELETE FROM settings WHERE key='welcome_photo'")
    await db.commit()


async def upsert_user(user_id: int, name: str):
    await db.execute(
        "INSERT INTO users(user_id, full_name) VALUES(?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET full_name=excluded.full_name, blocked=0",
        (user_id, name),
    )
    await db.commit()


async def mark_verified(user_id: int):
    await db.execute("UPDATE users SET verified=1 WHERE user_id=?", (user_id,))
    await db.commit()


async def stats():
    total = (await (await db.execute("SELECT count(*) FROM users")).fetchone())[0]
    ok = (await (await db.execute("SELECT count(*) FROM users WHERE verified=1")).fetchone())[0]
    ch = (await (await db.execute("SELECT count(*) FROM channels")).fetchone())[0]
    return total, ok, ch


async def count_groups() -> int:
    return (await (await db.execute("SELECT count(*) FROM groups WHERE active=1")).fetchone())[0]


# ───────────────────────── HELPERS ─────────────────────────
async def not_joined(bot: Bot, user_id: int):
    """Foydalanuvchi a'zo bo'lmagan kanallar ro'yxati."""
    missing = []
    for ch in await get_channels():
        try:
            m = await bot.get_chat_member(ch["chat_id"], user_id)
            joined = m.status in (
                ChatMemberStatus.MEMBER,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.CREATOR,
            ) or (m.status == ChatMemberStatus.RESTRICTED and getattr(m, "is_member", False))
            if not joined:
                missing.append(ch)
        except Exception as e:
            # Bot kanaldan chiqarilgan bo'lsa foydalanuvchini bloklamaymiz
            log.warning("Tekshirib bo'lmadi %s: %s", ch["chat_id"], e)
    return missing


async def send_welcome(target: Message):
    text, photo_id = await get_welcome()
    if photo_id:
        await target.answer_photo(photo=photo_id, caption=text)
    else:
        await target.answer(text)


def channels_kb(channels):
    kb = InlineKeyboardBuilder()
    for ch in channels:
        kb.button(text=f"📢 {ch['title']}", url=ch["url"])
    kb.button(text="✅ Tasdiqlash", callback_data="check_sub")
    kb.adjust(1)
    return kb.as_markup()


def admin_menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Kanal qo'shish", callback_data="adm:add")
    kb.button(text="📋 Kanallar ro'yxati", callback_data="adm:list")
    kb.button(text="✏️ Xabarni tahrirlash", callback_data="adm:edit")
    kb.button(text="👁 Xabarni ko'rish", callback_data="adm:preview")
    kb.button(text="📣 Reklamalar", callback_data="adm:ads")
    kb.button(text="📊 Statistika", callback_data="adm:stats")
    kb.adjust(1)
    return kb.as_markup()


def back_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Admin menyu", callback_data="adm:menu")
    return kb.as_markup()


# ───────────────────────── USER HANDLERS ─────────────────────────
user_router = Router()


@user_router.message(CommandStart(), F.chat.type == "private")
async def cmd_start(message: Message, bot: Bot):
    await upsert_user(message.from_user.id, message.from_user.full_name)
    missing = await not_joined(bot, message.from_user.id)
    if missing:
        await message.answer(
            "👋 Botdan foydalanish uchun quyidagi kanallarga a'zo bo'ling, "
            "so'ng <b>✅ Tasdiqlash</b> tugmasini bosing:",
            reply_markup=channels_kb(missing),
        )
    else:
        await mark_verified(message.from_user.id)
        await send_welcome(message)


@user_router.callback_query(F.data == "check_sub")
async def check_sub(call: CallbackQuery, bot: Bot):
    missing = await not_joined(bot, call.from_user.id)
    if missing:
        await call.answer("❌ Hali hamma kanallarga a'zo bo'lmadingiz!", show_alert=True)
        try:
            await call.message.edit_reply_markup(reply_markup=channels_kb(missing))
        except Exception:
            pass
        return
    await mark_verified(call.from_user.id)
    await call.answer("✅ Tasdiqlandi!")
    try:
        await call.message.delete()
    except Exception:
        pass
    await send_welcome(call.message)  # ← admin tahrirlaydigan xabar


@user_router.message(F.chat.type == "private")
async def any_user_message(message: Message, bot: Bot):
    if not message.from_user:
        return
    await upsert_user(message.from_user.id, message.from_user.full_name)
    missing = await not_joined(bot, message.from_user.id)
    if missing:
        await message.answer(NOT_JOINED_MSG, reply_markup=channels_kb(missing))
    else:
        await mark_verified(message.from_user.id)
        await send_welcome(message)


# ───────────────────────── ADMIN HANDLERS ─────────────────────────
admin_router = Router()
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))


class AddChannel(StatesGroup):
    waiting_channel = State()
    waiting_link = State()


class EditMsg(StatesGroup):
    waiting_text = State()


@admin_router.message(Command("admin"))
async def admin_cmd(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("🛠 <b>Admin panel</b>", reply_markup=admin_menu_kb())


@admin_router.callback_query(F.data == "adm:menu")
async def admin_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text("🛠 <b>Admin panel</b>", reply_markup=admin_menu_kb())
    await call.answer()


# ---- kanal qo'shish
@admin_router.callback_query(F.data == "adm:add")
async def adm_add(call: CallbackQuery, state: FSMContext):
    await state.set_state(AddChannel.waiting_channel)
    await call.message.edit_text(
        "Kanalni qo'shish uchun:\n"
        "• kanaldan biror postni <b>forward</b> qiling, yoki\n"
        "• <code>@kanal_username</code> yoki <code>-100...</code> ID yuboring.\n\n"
        "⚠️ Bot avval o'sha kanalga <b>admin</b> qilib qo'shilgan bo'lishi shart.",
        reply_markup=back_kb(),
    )
    await call.answer()


@admin_router.message(AddChannel.waiting_channel)
async def adm_add_channel(message: Message, state: FSMContext, bot: Bot):
    chat = None
    try:
        origin = message.forward_origin
        if origin and origin.type == "channel":
            chat = await bot.get_chat(origin.chat.id)
        elif message.text:
            chat = await bot.get_chat(message.text.strip())
    except Exception as e:
        await message.answer(f"❌ Kanal topilmadi: <code>{e}</code>", reply_markup=back_kb())
        return
    if not chat:
        await message.answer("❌ Kanalni aniqlab bo'lmadi, qayta urining.", reply_markup=back_kb())
        return
    try:
        me = await bot.get_chat_member(chat.id, bot.id)
        if me.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
            raise ValueError("bot admin emas")
    except Exception:
        await message.answer(
            "❌ Bot bu kanalda admin emas. Avval botni kanalga admin qiling, keyin qayta yuboring.",
            reply_markup=back_kb(),
        )
        return
    if chat.username:
        url = f"https://t.me/{chat.username}"
    else:
        url = chat.invite_link
        if not url:
            try:
                url = await bot.export_chat_invite_link(chat.id)
            except Exception:
                url = None
    if url:
        await add_channel(chat.id, chat.title or str(chat.id), url)
        await state.clear()
        await message.answer(f"✅ Qo'shildi: <b>{chat.title}</b>", reply_markup=admin_menu_kb())
    else:
        await state.update_data(chat_id=chat.id, title=chat.title)
        await state.set_state(AddChannel.waiting_link)
        await message.answer("Bu yopiq kanal. Taklif havolasini (https://t.me/+...) yuboring:")


@admin_router.message(AddChannel.waiting_link)
async def adm_add_link(message: Message, state: FSMContext):
    link = (message.text or "").strip()
    if not link.startswith("https://t.me/"):
        await message.answer("❌ Havola https://t.me/ bilan boshlanishi kerak.")
        return
    data = await state.get_data()
    await add_channel(data["chat_id"], data["title"], link)
    await state.clear()
    await message.answer(f"✅ Qo'shildi: <b>{data['title']}</b>", reply_markup=admin_menu_kb())


# ---- kanallar ro'yxati / o'chirish
@admin_router.callback_query(F.data == "adm:list")
async def adm_list(call: CallbackQuery):
    channels = await get_channels()
    if not channels:
        await call.message.edit_text("Hozircha kanal yo'q.", reply_markup=back_kb())
        return
    await call.answer()
    kb = InlineKeyboardBuilder()
    for ch in channels:
        kb.button(text=f"🗑 {ch['title']}", callback_data=f"adm:del:{ch['id']}")
    kb.button(text="⬅️ Admin menyu", callback_data="adm:menu")
    kb.adjust(1)
    await call.message.edit_text(
        "📋 Majburiy kanallar (o'chirish uchun bosing):", reply_markup=kb.as_markup()
    )
    await call.answer()


@admin_router.callback_query(F.data.startswith("adm:del:"))
async def adm_del(call: CallbackQuery):
    await delete_channel(int(call.data.split(":")[2]))
    await call.answer("O'chirildi")
    await adm_list(call)


# ---- xabarni tahrirlash
@admin_router.callback_query(F.data == "adm:edit")
async def adm_edit(call: CallbackQuery, state: FSMContext):
    await state.set_state(EditMsg.waiting_text)
    await call.message.edit_text(
        "✏️ Yangi xabar matnini yuboring (yoki <b>rasm bilan birga</b> matn yuboring).\n"
        "Formatlash (qalin, kursiv, havola, emoji) saqlanadi.\n\n"
        "<b>Hozirgi xabar:</b>",
    )
    text, photo_id = await get_welcome()
    if photo_id:
        await call.message.answer_photo(photo=photo_id, caption=text, reply_markup=back_kb())
    else:
        await call.message.answer(text, reply_markup=back_kb())
    await call.answer()


@admin_router.message(EditMsg.waiting_text, F.photo | F.text)
async def adm_edit_save(message: Message, state: FSMContext):
    if message.photo:
        photo_id = message.photo[-1].file_id
        caption = message.html_text or ""
        await set_welcome(caption, photo_id)
        await state.clear()
        await message.answer("✅ Rasm va matn saqlandi. Ko'rinishi:")
        await message.answer_photo(photo=photo_id, caption=caption, reply_markup=admin_menu_kb())
    else:
        await set_welcome(message.html_text, None)
        await state.clear()
        await message.answer("✅ Matn saqlandi. Ko'rinishi:")
        await message.answer(message.html_text, reply_markup=admin_menu_kb())


@admin_router.callback_query(F.data == "adm:preview")
async def adm_preview(call: CallbackQuery):
    text, photo_id = await get_welcome()
    if photo_id:
        await call.message.answer_photo(photo=photo_id, caption=text, reply_markup=back_kb())
    else:
        await call.message.answer(text, reply_markup=back_kb())
    await call.answer()


@admin_router.callback_query(F.data == "adm:stats")
async def adm_stats(call: CallbackQuery):
    total, ok, ch = await stats()
    await call.message.edit_text(
        f"📊 <b>Statistika</b>\n\n👥 Foydalanuvchilar: {total}\n"
        f"✅ Tasdiqlaganlar: {ok}\n📢 Kanallar: {ch}\n👥 Reklama guruhlari: {await count_groups()}",
        reply_markup=back_kb(),
    )
    await call.answer()



# ───────────────────────── REKLAMA TIZIMI ─────────────────────────
def parse_times(raw: str) -> list[str] | None:
    """'8:00, 20:30' -> ['08:00', '20:30']"""
    out = []
    for part in re.split(r"[,\s;]+", raw.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", part)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            return None
        out.append(f"{int(m[1]):02d}:{m[2]}")
    return sorted(set(out)) or None


def parse_interval(raw: str) -> int | None:
    """'3h' / '3 soat' / '45m' / '3' (soat) -> daqiqalar soni (5..10080)"""
    m = re.fullmatch(r"(\d+)\s*(h|soat|m|min|daqiqa)?", raw.strip().lower())
    if not m:
        return None
    n = int(m[1])
    mins = n if m[2] in ("m", "min", "daqiqa") else n * 60
    return mins if 5 <= mins <= 10080 else None


def schedule_text(ad) -> str:
    if ad["mode"] == "daily":
        return "🕗 Har kuni: " + ", ".join(ad["schedule"].split(","))
    mins = int(ad["schedule"])
    if mins % 60 == 0:
        return f"⏱ Har {mins // 60} soatda"
    return f"⏱ Har {mins} daqiqada"


def is_due(ad, now: datetime) -> bool:
    last = ad["last_sent"] or now.timestamp()
    if ad["mode"] == "interval":
        return now.timestamp() - last >= int(ad["schedule"]) * 60
    last_dt = datetime.fromtimestamp(last, TZ)
    for t in ad["schedule"].split(","):
        h, m = map(int, t.split(":"))
        for day_shift in (0, -1):  # bugungi va kecha (yarim tun atrofi uchun)
            slot = (now + timedelta(days=day_shift)).replace(
                hour=h, minute=m, second=0, microsecond=0
            )
            # vaqti kelgan, hali yuborilmagan va 15 daqiqadan ko'p kechikmagan bo'lsa
            if last_dt < slot <= now and now - slot <= timedelta(minutes=15):
                return True
    return False


async def get_ads():
    return await (await db.execute("SELECT * FROM ads ORDER BY id")).fetchall()


async def get_ad(ad_id: int):
    return await (await db.execute("SELECT * FROM ads WHERE id=?", (ad_id,))).fetchone()


async def upsert_group(chat_id: int, title: str, is_admin: bool, active: bool = True):
    await db.execute(
        "INSERT INTO groups(chat_id, title, is_admin, active) VALUES(?,?,?,?) "
        "ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title, "
        "is_admin=excluded.is_admin, active=excluded.active",
        (chat_id, title, int(is_admin), int(active)),
    )
    await db.commit()


async def send_ad_to(bot: Bot, chat_id: int, ad, reply_markup=None):
    t = ad["content_type"]
    if t == "photo":
        await bot.send_photo(chat_id, ad["file_id"], caption=ad["text"] or None, reply_markup=reply_markup)
    elif t == "video":
        await bot.send_video(chat_id, ad["file_id"], caption=ad["text"] or None, reply_markup=reply_markup)
    else:
        await bot.send_message(chat_id, ad["text"], reply_markup=reply_markup)


async def broadcast_ad(bot: Bot, ad_id: int) -> tuple[int, int, int] | None:
    """Reklamani maqsadli auditoriyaga yuboradi. (yuborildi, xato, jami) qaytaradi."""
    if ad_id in running_ads:
        return None
    running_ads.add(ad_id)
    try:
        ad = await get_ad(ad_id)
        if not ad:
            return None
        await db.execute("UPDATE ads SET last_sent=? WHERE id=?", (time.time(), ad_id))
        await db.commit()

        if ad["target"] == "groups":
            rows = await (await db.execute("SELECT chat_id FROM groups WHERE active=1")).fetchall()
        else:
            rows = await (await db.execute("SELECT user_id FROM users WHERE blocked=0")).fetchall()
        ids = [r[0] for r in rows]

        ok = fail = 0
        for cid in ids:
            for attempt in range(2):
                try:
                    await send_ad_to(bot, cid, ad)
                    ok += 1
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                    continue  # bir marta qayta urinadi
                except TelegramMigrateToChat as e:  # guruh superguruhga aylangan
                    await db.execute("UPDATE groups SET active=0 WHERE chat_id=?", (cid,))
                    await upsert_group(e.migrate_to_chat_id, "—", False)
                    fail += 1
                except TelegramForbiddenError:  # bot chiqarilgan / user botni bloklagan
                    if ad["target"] == "groups":
                        await db.execute("UPDATE groups SET active=0 WHERE chat_id=?", (cid,))
                    else:
                        await db.execute("UPDATE users SET blocked=1 WHERE user_id=?", (cid,))
                    await db.commit()
                    fail += 1
                except TelegramBadRequest as e:
                    msg = str(e).lower()
                    if "chat not found" in msg or "deactivated" in msg:
                        tbl, col = ("groups", "chat_id") if ad["target"] == "groups" else ("users", "user_id")
                        flag = "active=0" if ad["target"] == "groups" else "blocked=1"
                        await db.execute(f"UPDATE {tbl} SET {flag} WHERE {col}=?", (cid,))
                        await db.commit()
                    log.warning("Reklama #%s -> %s: %s", ad_id, cid, e)
                    fail += 1
                except Exception as e:
                    log.warning("Reklama #%s -> %s xato: %s", ad_id, cid, e)
                    fail += 1
                break
            await asyncio.sleep(0.05 if ad["target"] == "groups" else 0.04)  # Telegram limitidan oshmaslik uchun

        stamp = datetime.now(TZ).strftime("%d.%m %H:%M")
        result = f"{stamp} — ✅ {ok}, ❌ {fail} (jami {len(ids)})"
        await db.execute(
            "UPDATE ads SET sent_count=sent_count+?, last_result=? WHERE id=?",
            (ok, result, ad_id),
        )
        await db.commit()
        log.info("Reklama #%s: %s", ad_id, result)
        return ok, fail, len(ids)
    finally:
        running_ads.discard(ad_id)


async def ads_scheduler(bot: Bot):
    """Har 20 soniyada reklamalar jadvalini tekshiradi."""
    while True:
        try:
            await asyncio.sleep(20)
            now = datetime.now(TZ)
            for ad in await get_ads():
                if ad["active"] and ad["id"] not in running_ads and is_due(ad, now):
                    asyncio.create_task(broadcast_ad(bot, ad["id"]))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Scheduler xatosi")


# ---- guruhlarni avtomatik aniqlash
groups_router = Router()


@groups_router.my_chat_member(F.chat.type.in_({"group", "supergroup"}))
async def on_my_chat_member(event: ChatMemberUpdated):
    status = event.new_chat_member.status
    present = status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER)
    await upsert_group(
        event.chat.id,
        event.chat.title or str(event.chat.id),
        status == ChatMemberStatus.ADMINISTRATOR,
        present,
    )
    if present:
        known_groups.add(event.chat.id)
    else:
        known_groups.discard(event.chat.id)


@groups_router.message(F.chat.type.in_({"group", "supergroup"}))
async def track_group(message: Message, bot: Bot):
    """Bot qo'shilgandan oldingi guruhlar ham birinchi xabardan keyin ro'yxatga tushadi."""
    if message.chat.id in known_groups:
        return
    known_groups.add(message.chat.id)
    try:
        me = await bot.get_chat_member(message.chat.id, bot.id)
        is_admin = me.status == ChatMemberStatus.ADMINISTRATOR
    except Exception:
        is_admin = False
    await upsert_group(message.chat.id, message.chat.title or str(message.chat.id), is_admin)



# ---- ADMIN PANEL: reklamalar
class AddAd(StatesGroup):
    waiting_content = State()
    waiting_mode = State()
    waiting_schedule = State()


async def safe_edit(call: CallbackQuery, text: str, kb):
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


def ad_card(ad) -> str:
    target = "👥 Guruhlarga" if ad["target"] == "groups" else "👤 Bot foydalanuvchilariga"
    kinds = {"text": "matn", "photo": "rasm + matn", "video": "video + matn"}
    return (
        f"📣 <b>Reklama #{ad['id']}</b>\n\n"
        f"🎯 Kimga: {target}\n"
        f"🧩 Turi: {kinds.get(ad['content_type'], ad['content_type'])}\n"
        f"{schedule_text(ad)}  <i>(Toshkent vaqti)</i>\n"
        f"📌 Holat: {'✅ Yoqilgan' if ad['active'] else '⏸ To‘xtatilgan'}\n"
        f"📤 Jami yuborilgan xabarlar: {ad['sent_count']}\n"
        f"🕒 Oxirgi yuborish: {ad['last_result'] or '—'}"
    )


def ad_kb(ad):
    i = ad["id"]
    kb = InlineKeyboardBuilder()
    kb.button(text="⏸ To'xtatish" if ad["active"] else "▶️ Yoqish", callback_data=f"adm:ad:tg:{i}")
    kb.button(text="🕒 Vaqtni o'zgartirish", callback_data=f"adm:ad:sc:{i}")
    kb.button(text="🚀 Hozir yuborish", callback_data=f"adm:ad:now:{i}")
    kb.button(text="👁 Ko'rish", callback_data=f"adm:ad:pv:{i}")
    kb.button(text="🗑 O'chirish", callback_data=f"adm:ad:rm:{i}")
    kb.button(text="⬅️ Reklamalar", callback_data="adm:ads")
    kb.adjust(2, 2, 1, 1)
    return kb.as_markup()


@admin_router.callback_query(F.data == "adm:ads")
async def ads_menu(call: CallbackQuery, state: FSMContext):
    await state.clear()
    ads = await get_ads()
    kb = InlineKeyboardBuilder()
    for ad in ads:
        icon = "✅" if ad["active"] else "⏸"
        who = "👥" if ad["target"] == "groups" else "👤"
        kb.button(
            text=f"{icon} #{ad['id']} {who} {schedule_text(ad)[2:]}",
            callback_data=f"adm:ad:v:{ad['id']}",
        )
    kb.button(text="➕ Yangi reklama", callback_data="adm:ad:new")
    kb.button(text="👥 Bot guruhlari", callback_data="adm:groups")
    kb.button(text="⬅️ Admin menyu", callback_data="adm:menu")
    kb.adjust(1)
    text = "📣 <b>Reklamalar</b>\n\n" + (
        "Reklamani ko'rish/boshqarish uchun ustiga bosing." if ads else "Hozircha reklama yo'q."
    )
    await safe_edit(call, text, kb.as_markup())
    await call.answer()


@admin_router.callback_query(F.data == "adm:groups")
async def ads_groups(call: CallbackQuery):
    rows = await (
        await db.execute("SELECT * FROM groups WHERE active=1 ORDER BY title LIMIT 50")
    ).fetchall()
    lines = [
        f"• {html.escape(r['title'] or str(r['chat_id']))} — {'🛡 admin' if r['is_admin'] else '👤 a’zo'}"
        for r in rows
    ]
    text = f"👥 <b>Bot turgan guruhlar: {len(rows)}</b>\n\n" + (
        "\n".join(lines)
        if lines
        else "Hozircha yo'q. Botni guruhga qo'shing (admin qilish tavsiya etiladi)."
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Reklamalar", callback_data="adm:ads")
    await safe_edit(call, text, kb.as_markup())
    await call.answer()


@admin_router.callback_query(F.data.startswith("adm:ad:v:"))
async def ad_view(call: CallbackQuery):
    ad = await get_ad(int(call.data.split(":")[3]))
    if not ad:
        await call.answer("Topilmadi", show_alert=True)
        return
    await safe_edit(call, ad_card(ad), ad_kb(ad))
    await call.answer()


# -- yangi reklama
@admin_router.callback_query(F.data == "adm:ad:new")
async def ad_new(call: CallbackQuery, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="👥 Guruhlarga", callback_data="adm:ad:t:groups")
    kb.button(text="👤 Bot foydalanuvchilariga", callback_data="adm:ad:t:users")
    kb.button(text="⬅️ Reklamalar", callback_data="adm:ads")
    kb.adjust(1)
    await safe_edit(call, "🎯 Reklama kimlarga yuboriladi?", kb.as_markup())
    await call.answer()


@admin_router.callback_query(F.data.startswith("adm:ad:t:"))
async def ad_target(call: CallbackQuery, state: FSMContext):
    await state.set_data({"target": call.data.split(":")[3]})
    await state.set_state(AddAd.waiting_content)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Bekor qilish", callback_data="adm:ads")
    await safe_edit(
        call,
        "📝 Reklama xabarini yuboring:\n"
        "• oddiy <b>matn</b>, yoki\n• <b>rasm</b> / <b>video</b> + izoh (caption).\n\n"
        "Formatlash (qalin, kursiv, havola, emoji) saqlanadi. "
        "Rasm/video izohi 1024 belgigacha bo'lishi mumkin.",
        kb.as_markup(),
    )
    await call.answer()


@admin_router.message(AddAd.waiting_content, F.photo | F.video | F.text)
async def ad_content(message: Message, state: FSMContext):
    if message.photo:
        ctype, fid = "photo", message.photo[-1].file_id
    elif message.video:
        ctype, fid = "video", message.video.file_id
    else:
        ctype, fid = "text", None
    if ctype != "text" and len(message.caption or "") > 1024:
        await message.answer("❌ Izoh 1024 belgidan oshmasligi kerak. Qisqartirib qayta yuboring.")
        return
    await state.update_data(content_type=ctype, file_id=fid, text=message.html_text or "")
    await state.set_state(AddAd.waiting_mode)
    await message.answer("⏰ Reklama qanday yuborilsin?", reply_markup=mode_kb())


def mode_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="🕗 Har kuni aniq vaqtda", callback_data="adm:ad:m:daily")
    kb.button(text="⏱ Har N soat/daqiqada", callback_data="adm:ad:m:interval")
    kb.button(text="❌ Bekor qilish", callback_data="adm:ads")
    kb.adjust(1)
    return kb.as_markup()


@admin_router.callback_query(AddAd.waiting_mode, F.data.startswith("adm:ad:m:"))
async def ad_mode(call: CallbackQuery, state: FSMContext):
    mode = call.data.split(":")[3]
    await state.update_data(mode=mode)
    await state.set_state(AddAd.waiting_schedule)
    if mode == "daily":
        text = (
            "🕗 Vaqt(lar)ni yuboring (Toshkent vaqti, <code>SS:DD</code>).\n"
            "Bir nechta bo'lsa vergul bilan:\n\n"
            "<code>08:00</code>\n<code>08:00, 14:00, 20:30</code>"
        )
    else:
        text = (
            "⏱ Oraliqni yuboring (kamida 5 daqiqa):\n\n"
            "<code>3h</code> — har 3 soatda\n<code>45m</code> — har 45 daqiqada\n"
            "<code>3</code> — raqam yolg'iz bo'lsa soat hisoblanadi"
        )
    await safe_edit(call, text, None)
    await call.answer()


@admin_router.message(AddAd.waiting_schedule, F.text)
async def ad_schedule(message: Message, state: FSMContext):
    data = await state.get_data()
    if data["mode"] == "daily":
        times = parse_times(message.text)
        if not times:
            await message.answer("❌ Format noto'g'ri. Masalan: <code>08:00</code> yoki <code>08:00, 20:00</code>")
            return
        schedule = ",".join(times)
    else:
        mins = parse_interval(message.text)
        if not mins:
            await message.answer("❌ Format noto'g'ri yoki juda kam. Masalan: <code>3h</code> yoki <code>45m</code> (5 daqiqadan 7 kungacha).")
            return
        schedule = str(mins)

    now = time.time()  # birinchi yuborish hozirdan keyingi jadval bo'yicha bo'ladi
    if data.get("edit_id"):
        ad_id = data["edit_id"]
        await db.execute(
            "UPDATE ads SET mode=?, schedule=?, last_sent=? WHERE id=?",
            (data["mode"], schedule, now, ad_id),
        )
    else:
        cur = await db.execute(
            "INSERT INTO ads(target, content_type, text, file_id, mode, schedule, last_sent) "
            "VALUES(?,?,?,?,?,?,?)",
            (data["target"], data["content_type"], data["text"], data["file_id"],
             data["mode"], schedule, now),
        )
        ad_id = cur.lastrowid
    await db.commit()
    await state.clear()
    ad = await get_ad(ad_id)
    await message.answer("✅ Saqlandi!\n\n" + ad_card(ad), reply_markup=ad_kb(ad))


# -- mavjud reklamani boshqarish
@admin_router.callback_query(F.data.startswith("adm:ad:tg:"))
async def ad_toggle(call: CallbackQuery):
    ad_id = int(call.data.split(":")[3])
    await db.execute("UPDATE ads SET active = 1 - active WHERE id=?", (ad_id,))
    await db.commit()
    ad = await get_ad(ad_id)
    await safe_edit(call, ad_card(ad), ad_kb(ad))
    await call.answer("Holat o'zgardi")


@admin_router.callback_query(F.data.startswith("adm:ad:sc:"))
async def ad_resched(call: CallbackQuery, state: FSMContext):
    await state.set_data({"edit_id": int(call.data.split(":")[3])})
    await state.set_state(AddAd.waiting_mode)
    await safe_edit(call, "⏰ Yangi jadval turini tanlang:", mode_kb())
    await call.answer()


@admin_router.callback_query(F.data.startswith("adm:ad:pv:"))
async def ad_preview(call: CallbackQuery, bot: Bot):
    ad_id = int(call.data.split(":")[3])
    ad = await get_ad(ad_id)
    if not ad:
        await call.answer("Topilmadi", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="⬅️ Reklamaga qaytish", callback_data=f"adm:ad:v:{ad_id}")
    await send_ad_to(bot, call.message.chat.id, ad, reply_markup=kb.as_markup())
    await call.answer()


@admin_router.callback_query(F.data.startswith("adm:ad:now:"))
async def ad_now(call: CallbackQuery, bot: Bot):
    ad_id = int(call.data.split(":")[3])
    if ad_id in running_ads:
        await call.answer("⏳ Bu reklama hozir yuborilmoqda", show_alert=True)
        return
    await call.answer("🚀 Yuborish boshlandi...")

    async def run():
        res = await broadcast_ad(bot, ad_id)
        if res:
            ok, fail, total = res
            await call.message.answer(
                f"📣 Reklama #{ad_id} yuborildi\n✅ {ok}  ❌ {fail}  (jami {total})"
            )

    asyncio.create_task(run())


@admin_router.callback_query(F.data.startswith("adm:ad:rm:"))
async def ad_delete(call: CallbackQuery, state: FSMContext):
    await db.execute("DELETE FROM ads WHERE id=?", (int(call.data.split(":")[3]),))
    await db.commit()
    await call.answer("O'chirildi")
    await ads_menu(call, state)


# ───────────────────────── MAIN ─────────────────────────
async def main():
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)  # admin birinchi
    dp.include_router(groups_router)  # guruhlarni kuzatish
    dp.include_router(user_router)
    await bot.delete_webhook(drop_pending_updates=True)
    scheduler = asyncio.create_task(ads_scheduler(bot))
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.cancel()


if __name__ == "__main__":
    asyncio.run(main())
