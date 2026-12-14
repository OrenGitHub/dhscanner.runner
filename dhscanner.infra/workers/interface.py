import os
import abc
import enum
import socket
import typing
import asyncio
import dataclasses

from logger.client import Logger
from storage.interface import Storage
from coordinator.interface import Coordinator, Status
from workqueue.interface import Item, Stage, WorkQueue

class JobDescription(str, enum.Enum):
    NATIVE_PARSER = 'NATIVE_PARSER'
    DHSCANNER_PARSER = 'DHSCANNER_PARSER'

@dataclasses.dataclass(frozen=True)
class AbstractWorker(abc.ABC):

    the_logger_dude: Logger
    the_storage_guy: Storage
    the_coordinator: Coordinator
    status: Status

    @typing.final
    def check_in(self) -> None:
        asyncio.run(self.worker_loop())

    @typing.final
    async def worker_loop(self) -> None:
        while True:
            job_ids = await self.the_coordinator.get_jobs_waiting_for(self.status)
            await self.worker_loop_internal(job_ids)
            await self.mark_jobs_finished(job_ids)
            await asyncio.sleep(1)

    @typing.final
    async def worker_loop_internal(self, job_ids: list[str]) -> None:
        tasks = [self.run(job_id) for job_id in job_ids]
        await asyncio.gather(*tasks)

    @abc.abstractmethod
    async def run(self, job_id: str) -> None:
        ...

    @abc.abstractmethod
    async def mark_jobs_finished(self, job_ids: list[str]) -> None:
        ...

@dataclasses.dataclass(frozen=True)
class AbstractItemWorker(abc.ABC):
    '''
    One of any number of worker processes of a stage : `concurrency` loops
    each take an item of the stage from the work queue, run it and ack it.
    The ack that leaves no item of the job finishes the stage for that job.
    '''

    the_logger_dude: Logger
    the_storage_guy: Storage
    the_coordinator: Coordinator
    the_work_queue: WorkQueue
    stage: Stage
    concurrency: int

    @typing.final
    async def worker_loop(self) -> None:
        consumer = f'{socket.gethostname()}-{os.getpid()}'
        await asyncio.gather(*(self.consume(consumer) for _ in range(self.concurrency)))

    @typing.final
    async def consume(self, consumer: str) -> None:
        while True:
            if item := await self.the_work_queue.take(self.stage, consumer):
                await self.run(item)
                if await self.the_work_queue.ack(item) == 0:
                    await self.stage_finished(item.job_id)

    @abc.abstractmethod
    async def run(self, item: Item) -> None:
        ...

    @abc.abstractmethod
    async def stage_finished(self, job_id: str) -> None:
        ...
