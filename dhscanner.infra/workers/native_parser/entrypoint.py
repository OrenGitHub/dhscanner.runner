from logger.client import Logger
from workers.native_parser import main
from coordinator.interface import Status
from storage.postgres import PostgresStorage
from coordinator.current import get_coordinator_between_workers

if __name__ == '__main__':
    logger = Logger()
    storage = PostgresStorage(logger)
    if coordinator := get_coordinator_between_workers(logger):
        worker = main.NativeParser(
            logger,
            storage,
            coordinator,
            Status.WaitingForNativeParsing
        )
        worker.check_in()
