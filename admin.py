"""Admin actions affect only the newly deployed bot."""

import asyncio
import secrets
import sqlite3
import time
from dataclasses import dataclass

from aiogram import F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters import Command
from aiogram.types import Message

router = Router()
store = None
admins = set()
pending = {}


@dataclass(frozen=True)
class Draft:
    preview_id: int
    token: str
    expires: float


drafts: dict[int, Draft] = {}
broadcasts = {}
running = {}
ADMIN_MENU = """Меню администратора:

🔸 /broadcast - отправить сообщение пользователям бота
🔸 /statistics - показать статистику бота
🔸 /set_start_msg - изменить стартовое сообщение бота
🔸 /set_inline - активировать инлайн-режим
🔸 /referral_system_menu - меню системы реферальных ссылок"""


def allowed(event):
    return event.from_user and event.from_user.id in admins


@router.message(Command("cancel"))
async def cancel(message):
    user = message.from_user.id
    task = running.get(user)
    if task and task is not asyncio.current_task():
        task.cancel()
    if message.chat.type == "private":
        pending.pop(user, None)
        drafts.pop(user, None)
        if user in broadcasts:
            broadcasts[user].cancel()
    await message.answer("Отменено. Уже отправленные сообщения останутся в чатах.")


@router.message(Command("id"))
async def identity(message):
    await message.answer(f"Ваш Telegram ID: {message.from_user.id}\nID чата: {message.chat.id}")


@router.message(
    Command(
        "admin", "statistics", "broadcast", "set_start_msg", "set_inline", "referral_system_menu"
    )
)
async def command(message):
    if not allowed(message):
        await message.answer("Эта команда доступна только администратору.")
        return
    if message.chat.type != "private":
        await message.answer("Открой личный чат с ботом для управления.")
        return
    action = (message.text or message.caption or "").split()[0].split("@")[0][1:]
    if action == "admin":
        await message.answer(ADMIN_MENU)
    elif action == "statistics":
        users, groups = store.stats()
        await message.answer(f"Личные чаты: {users}\nГруппы и другие чаты: {groups}")
    elif action in {"broadcast", "set_start_msg"}:
        drafts.pop(message.from_user.id, None)
        pending[message.from_user.id] = action
        await message.answer(
            "Отправь сообщение для рассылки."
            if action == "broadcast"
            else "Отправь новый текст приветствия (до 4096 символов).\n/cancel — отменить"
        )
    elif action == "set_inline":
        await message.answer(
            "Инлайн-поиск: " + ("включён" if store.get("inline", True) else "выключен"),
            reply_markup={
                "inline_keyboard": [
                    [
                        {"text": "Включить", "callback_data": "admin:inline:1"},
                        {"text": "Выключить", "callback_data": "admin:inline:0"},
                    ]
                ]
            },
        )
        await message.answer(
            "Для первого включения активируй /setinline у @BotFather. Bot API не может изменить эту настройку сам."
        )
    else:
        await referral_menu(message)


async def referral_menu(message):
    labels = [
        ("➕ Создать реферальную ссылку", "create"),
        ("🗑 Удалить реферальную ссылку", "delete"),
        ("📈 Статистика по реферальной ссылке", "one"),
        ("📊 Статистика по всем ссылкам", "all"),
        ("Выход", "exit"),
    ]
    await message.answer(
        "Меню системы реферальных ссылок:",
        reply_markup={
            "inline_keyboard": [
                [{"text": name, "callback_data": f"admin:ref:{action}"}] for name, action in labels
            ]
        },
    )


async def broadcast(call, draft):
    user = call.from_user.id
    sent = failed = 0
    for recipient in store.iter_recipients():
        try:
            try:
                await call.bot.copy_message(recipient, user, draft.preview_id)
            except TelegramRetryAfter as error:
                await asyncio.sleep(error.retry_after)
                await call.bot.copy_message(recipient, user, draft.preview_id)
            sent += 1
        except TelegramForbiddenError:
            store.blocked(recipient)
            failed += 1
        except TelegramAPIError as error:
            failed += 1
            if isinstance(error, TelegramRetryAfter):
                await asyncio.sleep(error.retry_after)
        await asyncio.sleep(0.05)
    await call.message.answer(f"Отправлено: {sent}. Ошибок: {failed}.")


@router.callback_query(F.data.startswith("admin:"))
async def callback(call):
    if (
        not allowed(call)
        or not isinstance(call.message, Message)
        or call.message.chat.type != "private"
        or call.message.chat.id != call.from_user.id
    ):
        await call.answer("Нет доступа.", show_alert=True)
        return
    action = call.data.split(":")[1:]
    user = call.from_user.id
    if len(action) != 2:
        await call.answer("Неизвестное действие.", show_alert=True)
        return
    if action[0] == "send":
        draft = drafts.get(user)
        if not draft or draft.token != action[1] or draft.expires <= time.monotonic():
            await call.answer("Подтверждение устарело. Создай новую рассылку.", show_alert=True)
            return
        if broadcasts:
            await call.answer("Уже идёт рассылка.", show_alert=True)
            return
        drafts.pop(user)
        broadcasts[user] = asyncio.current_task()
        try:
            await call.answer()
            await broadcast(call, draft)
        finally:
            broadcasts.pop(user, None)
        return
    await call.answer()
    if action[0] == "inline" and action[1] in ("0", "1"):
        store.set("inline", action[1] == "1")
        await call.message.answer("Настройка сохранена.")
    elif action[0] == "ref":
        operation = action[1]
        if operation == "exit":
            pending.pop(user, None)
            await call.message.answer("Отменено.")
        elif operation in {"create", "delete", "one"}:
            pending[user] = "ref_" + operation
            await call.message.answer(
                "Отправь код ссылки: латиница, цифры, _ или -.\n/cancel — отменить"
            )
        elif operation == "all":
            rows = store.refs()
            result = (
                "\n".join(
                    f"{code}: {count}" + ("" if active else " (отключена)")
                    for code, name, active, count in rows
                )
                or "Ссылок пока нет."
            )
            for offset in range(0, len(result), 4000):
                await call.message.answer(result[offset : offset + 4000])


async def waiting_for_input(message):
    if (
        not allowed(message)
        or message.chat.type != "private"
        or (message.text or "").startswith("/")
    ):
        return False
    action = pending.get(message.from_user.id)
    return bool(action and not action.startswith("preview_"))


@router.message(waiting_for_input)
async def input_value(message):
    user = message.from_user.id
    action = pending.get(user, "")
    if action == "broadcast":
        token = secrets.token_hex(12)
        pending[user] = "preview_" + token
        try:
            preview = await message.copy_to(message.chat.id)
        except TelegramBadRequest:
            await message.answer("Не удалось скопировать сообщение. Начни заново с /broadcast.")
            return
        finally:
            current = pending.get(user) == "preview_" + token
            if current:
                pending.pop(user)
        if not current:
            return
        drafts[user] = Draft(preview.message_id, token, time.monotonic() + 600)
        await message.answer(
            f"Получателей сейчас: {store.stats()[0]}. Подтверди отправку в течение 10 минут.",
            reply_markup={
                "inline_keyboard": [[{"text": "Отправить", "callback_data": f"admin:send:{token}"}]]
            },
        )
        await message.answer("/cancel — отменить")
    elif action == "set_start_msg":
        if not message.text:
            await message.answer("Нужен текст приветствия.")
            return
        store.set("welcome", message.text)
        pending.pop(user)
        await message.answer("Приветствие сохранено.")
    elif action.startswith("ref_"):
        code = (message.text or "").strip()
        pending.pop(user, None)
        try:
            if action == "ref_create":
                store.ref(code, code)
                username = (await message.bot.get_me()).username
                await message.answer(f"https://t.me/{username}?start=ref_{code}")
            elif action == "ref_delete":
                changed = store.disable_ref(code)
                await message.answer(
                    "Ссылка отключена. Статистика сохранена."
                    if changed
                    else "Активная ссылка не найдена."
                )
            else:
                rows = [row for row in store.refs() if row[0] == code]
                await message.answer(
                    f"Новых пользователей: {rows[0][3]}" if rows else "Ссылка не найдена."
                )
        except (ValueError, sqlite3.IntegrityError):
            pending[user] = action
            await message.answer("Некорректный или уже существующий код. Попробуй другой.")
