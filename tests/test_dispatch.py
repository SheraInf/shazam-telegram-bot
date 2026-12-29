"""Drive real aiogram filters and middleware without connecting to Telegram."""

import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Dispatcher
from aiogram.types import Update

import admin
import bot
from store import Store


class DispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_commands_and_referral(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        store.ref("launch", "Launch")
        api = AsyncMock()
        api.id = 99
        app = Dispatcher()
        app.include_router(admin.router)
        app.include_router(bot.dp)
        app.message.outer_middleware(bot.track_chat)
        with (
            patch.object(bot, "db", store),
            patch.object(admin, "store", store),
            patch.object(admin, "admins", {1}),
        ):
            for i, (text, expected) in enumerate(
                [
                    ("/start ref_launch", "Привет"),
                    ("/help", "12 секунд"),
                    ("/admin", "Меню администратора"),
                    ("/statistics", "1"),
                    ("/set_start_msg", "новый текст"),
                    ("Добро пожаловать", "сохранено"),
                    ("/start", "Добро пожаловать"),
                ]
            ):
                update = Update.model_validate(
                    {
                        "update_id": i,
                        "message": {
                            "message_id": i + 1,
                            "date": 0,
                            "chat": {"id": 1, "type": "private"},
                            "from": {"id": 1, "is_bot": False, "first_name": "Test"},
                            "text": text,
                        },
                    },
                    context={"bot": api},
                )
                api.reset_mock()
                await app.feed_update(api, update)
                self.assertIn(expected, api.await_args_list[0].args[0].text)
            self.assertEqual(store.refs()[0][3], 1)
