"""Отправка сохранённых ответов ПК-агента в Telegram."""

import asyncio
import base64
import logging

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from chat_state import finish_telegram_delivery, retry_telegram_delivery, take_telegram_delivery
from eva_agent_registry import notify_app


logger = logging.getLogger(__name__)
DELIVERY_TIMEOUT_SECONDS = 60


def build_forget_keyboard(user_row_id: int | None, assistant_row_id: int) -> InlineKeyboardMarkup:
    """Кнопка «Забыть» с ID сохранённых реплик."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Забыть", callback_data=f"forget:{user_row_id or 0}:{assistant_row_id}"),
    ]])


async def deliver_telegram_reply(bot: Bot, request_id: int | None = None) -> bool:
    """Выполняет одну попытку. Возвращает False, если подходящего задания нет."""
    delivery = await take_telegram_delivery(request_id)
    if delivery is None:
        return False

    screenshot_from_app = delivery.origin == "app" and bool(delivery.image_base64)
    try:
        async with asyncio.timeout(DELIVERY_TIMEOUT_SECONDS):
            if delivery.image_base64:
                photo = BufferedInputFile(
                    base64.b64decode(delivery.image_base64, validate=True), filename="screenshot.png",
                )
                sent = await bot.send_photo(delivery.owner_id, photo=photo, caption=delivery.text or "Ева")
            else:
                sent = await bot.send_message(delivery.owner_id, delivery.text or "Ева")
    except TelegramRetryAfter as exc:
        await retry_telegram_delivery(delivery.request_id, exc.retry_after)
        if screenshot_from_app and request_id is not None:
            await notify_app(delivery.owner_id, "system", "Скриншот ожидает отправки в Telegram.")
    except (ValueError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramUnauthorizedError) as exc:
        logger.warning("Отправка ответа на запрос %s отклонена (%s)", delivery.request_id, type(exc).__name__)
        await finish_telegram_delivery(delivery, "failed")
        if screenshot_from_app:
            await notify_app(delivery.owner_id, "system", "⚠️ Не удалось отправить скриншот в Telegram.")
    except Exception as exc:
        logger.warning("Доставка в Telegram не подтверждена для запроса %s (%s)", delivery.request_id, type(exc).__name__)
        await finish_telegram_delivery(delivery, "unknown")
        if screenshot_from_app:
            await notify_app(delivery.owner_id, "system", "⚠️ Не удалось подтвердить отправку скриншота в Telegram.")
    else:
        linked = await finish_telegram_delivery(
            delivery, "sent", tg_message_id=sent.message_id, tg_sent_at=sent.date,
        )
        if linked and delivery.assistant_message_id is not None:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=delivery.owner_id, message_id=sent.message_id,
                    reply_markup=build_forget_keyboard(delivery.user_message_id, delivery.assistant_message_id),
                )
            except Exception as exc:
                logger.warning("Не удалось добавить «Забыть» к ответу на запрос %s (%s)", delivery.request_id, type(exc).__name__)
        if screenshot_from_app:
            await notify_app(delivery.owner_id, "system", "Скриншот отправлен в Telegram.")
    return True


async def dispatch_pending_telegram_replies(bot: Bot) -> None:
    while await deliver_telegram_reply(bot):
        pass
