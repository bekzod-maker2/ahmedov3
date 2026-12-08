import asyncio
import logging
import os
import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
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

db: aiosqlite.Connection = None  # type: ignore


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
        """
    )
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
        "ON CONFLICT(user_id) DO UPDATE SET full_name=excluded.full_name",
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
        f"✅ Tasdiqlaganlar: {ok}\n📢 Kanallar: {ch}",
        reply_markup=back_kb(),
    )
    await call.answer()


# ───────────────────────── MAIN ─────────────────────────
async def main():
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin_router)  # admin birinchi
    dp.include_router(user_router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
