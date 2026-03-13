import asyncio
import io
from aiogram import Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, BufferedInputFile
import qrcode
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import SessionPasswordNeededError
from db.database import db_conn
from db.models import (
    create_account, list_accounts, get_account,
    list_proxies, get_proxy,
)
from config import API_ID, API_HASH

router = Router()

# Temporary storage for in-progress auth clients (QR flow)
_pending_clients: dict[int, TelegramClient] = {}  # chat_id → client
# 2FA after QR: chat_id → client
_pending_2fa_qr: dict[int, TelegramClient] = {}
# Set by main.py after pool is created
_pool_ref = None


class AddAccount(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_password = State()  # 2FA (phone flow)
    waiting_password_qr = State()  # 2FA after QR — handled via _pending_2fa_qr


def _make_qr_image(url: str) -> bytes:
    qr = qrcode.QRCode(version=1, box_size=6, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf.getvalue()


async def _qr_login_wait(chat_id: int, client: TelegramClient, qr_login, bot):
    try:
        await qr_login.wait(timeout=90)
        me = await client.get_me()
        phone = getattr(me, "phone", None) or f"user_{me.id}"
        await _save_account_qr(bot, chat_id, client, phone)
    except asyncio.TimeoutError:
        await client.disconnect()
        _pending_clients.pop(chat_id, None)
        await bot.send_message(
            chat_id,
            "⏱ Время вышло. QR-код истёк. Отправь /add_account для нового.",
        )
    except SessionPasswordNeededError:
        _pending_2fa_qr[chat_id] = client
        _pending_clients.pop(chat_id, None)
        await bot.send_message(
            chat_id,
            "🔐 Включена двухфакторная аутентификация. Введи пароль:",
        )
    except Exception as e:
        await client.disconnect()
        _pending_clients.pop(chat_id, None)
        await bot.send_message(chat_id, f"❌ Ошибка: {e}")


async def _save_account_qr(bot, chat_id: int, client: TelegramClient, phone: str):
    session_string = client.session.save()
    with db_conn() as conn:
        acc_id = create_account(conn, phone=phone, api_id=API_ID,
                                api_hash=API_HASH, session_string=session_string)
        proxies = list_proxies(conn)
        proxy = None

    _pending_clients.pop(chat_id, None)
    proxy_hint = " Привязать прокси: /set_proxy" if proxies else ""
    await bot.send_message(
        chat_id,
        f"✅ Аккаунт #{acc_id} ({phone}) добавлен!{proxy_hint}",
    )
    if _pool_ref:
        await _pool_ref.add(acc_id, session_string, API_ID, API_HASH, proxy=proxy)
    await client.disconnect()


@router.message(Command("accounts"))
async def cmd_accounts(message: Message):
    with db_conn() as conn:
        accounts = list_accounts(conn)
    if not accounts:
        await message.answer("Аккаунты не добавлены. /add_account — добавить.")
        return
    lines = ["👤 <b>Аккаунты:</b>\n"]
    for a in accounts:
        icon = {"active": "✅", "needs_relogin": "🔄", "banned": "❌"}.get(a["status"], "⬜")
        proxy = f" → прокси #{a['proxy_id']}" if a.get("proxy_id") else ""
        lines.append(f"{icon} #{a['id']} {a['phone']}{proxy}")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("add_account"))
async def cmd_add_account(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("⏳ Генерирую QR-код...")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    try:
        qr_login = await client.qr_login()
    except Exception as e:
        await client.disconnect()
        await message.answer(f"❌ Ошибка: {e}")
        return

    _pending_clients[message.chat.id] = client
    qr_bytes = _make_qr_image(qr_login.url)
    photo = BufferedInputFile(qr_bytes, filename="qr.png")
    await message.answer_photo(
        photo=photo,
        caption=(
            "📱 <b>Вход по QR-коду</b>\n\n"
            "1. Открой Telegram на телефоне\n"
            "2. Настройки → Устройства → Подключить рабочий стол\n"
            "3. Отсканируй этот QR-код\n\n"
            "Жду ~90 сек. Если не успеешь — отправь /add_account снова."
        ),
        parse_mode="HTML",
    )
    asyncio.create_task(_qr_login_wait(message.chat.id, client, qr_login, message.bot))


@router.message(lambda m: m.chat.id in _pending_2fa_qr and m.text)
async def process_2fa_after_qr(message: Message, state: FSMContext):
    client = _pending_2fa_qr.pop(message.chat.id)
    try:
        await client.sign_in(password=message.text.strip())
    except Exception as e:
        await client.disconnect()
        await message.answer(f"❌ Неверный пароль: {e}")
        return
    me = await client.get_me()
    phone = me.phone or f"user_{me.id}"
    await _save_account_qr(message.bot, message.chat.id, client, phone)


@router.message(Command("set_proxy"))
async def cmd_set_proxy(message: Message):
    """Usage: /set_proxy <account_id> <proxy_id>"""
    parts = message.text.strip().split()
    if len(parts) < 3:
        await message.answer("Использование: /set_proxy <account_id> <proxy_id>")
        return
    try:
        acc_id, proxy_id = int(parts[1]), int(parts[2])
    except ValueError:
        await message.answer("❌ ID должны быть числами.")
        return
    with db_conn() as conn:
        conn.execute("UPDATE accounts SET proxy_id=? WHERE id=?", (proxy_id, acc_id))
        conn.commit()
        acc = get_account(conn, acc_id)
        proxy = get_proxy(conn, proxy_id)
    if _pool_ref and acc and acc.get("session_string"):
        await _pool_ref.remove(acc_id)
        await _pool_ref.add(acc_id, acc["session_string"], acc["api_id"], acc["api_hash"],
                            proxy=proxy)
        await message.answer(f"✅ Прокси #{proxy_id} привязан к аккаунту #{acc_id} и применён.")
    else:
        await message.answer(f"✅ Прокси #{proxy_id} привязан к аккаунту #{acc_id}. "
                             f"Вступит в силу при следующем перезапуске.")
