from logger.client import Logger
from workers.codegen import main
from coordinator.interface import Status
from storage.postgres import PostgresStorage
from coordinator.current import get_coordinator_between_workers

if __name__ == '__main__':
    logger = Logger()
    storage = PostgresStorage(logger)
    if coordinator := get_coordinator_between_workers(logger):
        worker = main.Codegen(
            logger,
            storage,
            coordinator,
            Status.WaitingForCodegen
        )
        worker.check_in()
