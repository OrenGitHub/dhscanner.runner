import asyncio
import aiohttp

from logger.client import Logger, Relay
from workers.codegen import main
from workqueue.interface import Stage
from storage.postgres import PostgresStorage
from workqueue.streams import RedisStreamsQueue
from coordinator.current import get_coordinator_between_workers

async def run() -> None:
    session = aiohttp.ClientSession()
    async with Logger(Relay(session)).start() as logger:
        storage = PostgresStorage(logger)
        if coordinator := get_coordinator_between_workers(logger):
            async with aiohttp.ClientSession() as http_session:
                worker = main.Codegen(
                    logger,
                    storage,
                    coordinator,
                    RedisStreamsQueue(logger),
                    Stage.Codegen,
                    main.MAX_NUM_CONCURRENT_FILES,
                    http_session
                )
                await worker.worker_loop()

if __name__ == '__main__':
    asyncio.run(run())
