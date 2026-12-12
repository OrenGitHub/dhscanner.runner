from logger.client import Logger
from workers.kbgen import main
from coordinator.interface import Status
from storage.postgres import PostgresStorage
from coordinator.current import get_coordinator_between_workers

if __name__ == '__main__':
    logger = Logger()
    storage = PostgresStorage(logger)
    if coordinator := get_coordinator_between_workers(logger):
        worker = main.Kbgen(
            logger,
            storage,
            coordinator,
            Status.WaitingForKbgen
        )
        worker.check_in()
