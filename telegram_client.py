"""Telegram transport for local tokens and cloud-managed HTTPS secrets."""

import os
from urllib.parse import quote

import aiohttp
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.utils.token import TokenValidationError, validate_token


class EnvironmentSession(AiohttpSession):
    """Honor HTTPS_PROXY, NO_PROXY and the system CA bundle in managed environments."""

    async def create_session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=True)
        return self._session


async def create_bot(token):
    managed_proxy = os.getenv("CODEX_PROXY_CERT") and os.getenv("HTTPS_PROXY")
    try:
        validate_token(token)
    except TokenValidationError:
        if not managed_proxy:
            raise SystemExit("Неверный формат BOT_TOKEN. Проверь настройки окружения.") from None
    else:
        return Bot(token=token, session=EnvironmentSession() if managed_proxy else None)

    # The proxy substitutes the secret only on requests to Telegram. Resolve the
    # numeric ID for aiogram locally. Both API and file URLs use the bound value.
    binding = quote(token, safe="")
    api = TelegramAPIServer(
        base=f"https://api.telegram.org/bot{binding}/{{method}}",
        file=f"https://api.telegram.org/file/bot{binding}/{{path}}",
    )
    session = EnvironmentSession(api=api)
    try:
        client = await session.create_session()
        async with client.get(
            api.api_url("", "getMe"), allow_redirects=False, timeout=aiohttp.ClientTimeout(total=12)
        ) as response:
            if response.status != 200:
                raise SystemExit(
                    f"Telegram getMe: HTTP {response.status}. Проверь BOT_TOKEN и доступ к api.telegram.org."
                )
            profile = (await response.json())["result"]
            if not profile.get("is_bot"):
                raise SystemExit("Telegram не подтвердил аккаунт бота.")
            return Bot(token=f"{int(profile['id'])}:proxy", session=session)
    except BaseException:
        await session.close()
        raise
