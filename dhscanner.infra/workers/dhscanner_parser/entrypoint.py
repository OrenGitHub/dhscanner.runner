import asyncio
import aiohttp

from logger.client import Logger
from workers.dhscanner_parser import main
from coordinator.interface import Status
from storage.postgres import PostgresStorage
from coordinator.current import get_coordinator_between_workers

async def run() -> None:
    session = aiohttp.ClientSession()
    logger = Logger(session)
    storage = PostgresStorage(logger)
    if coordinator := get_coordinator_between_workers(logger):
        worker = main.DhscannerParser(
            logger,
            storage,
            coordinator,
            Status.WaitingForDhscannerParsing
        )
        await worker.worker_loop()

if __name__ == '__main__':
    asyncio.run(run())
