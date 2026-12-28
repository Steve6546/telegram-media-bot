"""Webhook transport test using a local aiohttp test server and simulated updates."""
from __future__ import annotations

from datetime import datetime, timezone

from aiogram.types import Chat, Message, Update, User
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from tests.support import open_test_app

SECRET = "webhook_test_secret_123"


async def test_webhook_endpoint_verifies_secret_and_dispatches(tmp_path, caps) -> None:
    async with open_test_app(tmp_path, caps) as app:
        web_app = web.Application()
        handler = SimpleRequestHandler(
            dispatcher=app.dp, bot=app.bot, handle_in_background=False, secret_token=SECRET
        )
        handler.register(web_app, path="/telegram/webhook")
        client = TestClient(TestServer(web_app))
        await client.start_server()
        try:
            update = Update(
                update_id=1,
                message=Message(
                    message_id=10,
                    date=datetime.now(timezone.utc),
                    chat=Chat(id=4242, type="private"),
                    from_user=User(id=4242, is_bot=False, first_name="HookUser"),
                    text="/start",
                ),
            )
            payload = update.model_dump(mode="json", exclude_none=True)

            bad = await client.post("/telegram/webhook", json=payload)
            assert bad.status in {401, 403}
            assert not app.session.methods("SendMessage")

            bad2 = await client.post(
                "/telegram/webhook", json=payload, headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}
            )
            assert bad2.status in {401, 403}
            assert not app.session.methods("SendMessage")

            good = await client.post(
                "/telegram/webhook", json=payload, headers={"X-Telegram-Bot-Api-Secret-Token": SECRET}
            )
            assert good.status == 200
            sends = app.session.methods("SendMessage")
            assert len(sends) == 1
            assert "أهلاً بك" in sends[0].text
            assert sends[0].chat_id == 4242
        finally:
            await client.close()
