import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.redis import RedisStorage

from redis.asyncio import Redis

from src.config import settings
from src.handlers import (
    auth,
    broadcast,
    car_complaint,
    car_photo_recognition,
    car_search,
    info,
    parking,
    passes,
)
from src.logging_config import setup_logging
from src.middleware import StateRecoveryMiddleware
from src.services.stream_listener import listen_redis_stream

logger = logging.getLogger(__name__)


async def main():
    redis_client = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    redis_storage = RedisStorage(redis=redis_client)

    bot = Bot(token=settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
    dp = Dispatcher(storage=redis_storage)

    dp["redis"] = redis_client

    recovery = StateRecoveryMiddleware()
    dp.message.outer_middleware(recovery)
    dp.callback_query.outer_middleware(recovery)

    dp.include_router(auth.router)
    dp.include_router(broadcast.router)
    dp.include_router(car_complaint.router)
    dp.include_router(passes.router)
    dp.include_router(info.router)
    dp.include_router(parking.router)
    dp.include_router(car_photo_recognition.router)
    dp.include_router(car_search.router)

    stream_task = asyncio.create_task(
        listen_redis_stream(bot, redis_client, redis_storage)
    )

    await bot.delete_webhook(drop_pending_updates=True)

    print('Bot is starting...')
    try:
        await dp.start_polling(bot)
    finally:
        from src.api import api_client
        await api_client.close()
        stream_task.cancel()
        await bot.session.close()
        await redis_client.close()


if __name__ == "__main__":
    try:
        setup_logging()
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped!")
