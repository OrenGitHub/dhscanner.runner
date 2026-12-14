import abc
import enum
import typing
import dataclasses

from logger.client import Logger

class Stage(str, enum.Enum):
    '''
    The pipeline stages whose items go through the work queue
    ( one queue per stage ), the rest still poll the coordinator.
    '''

    Codegen = 'codegen'
    Kbgen = 'kbgen'

@dataclasses.dataclass(frozen=True)
class Item:
    '''
    One unit of work of one job : a pointer to it ( `fields` ), never its content.
    '''

    stage: Stage
    item_id: str
    job_id: str
    fields: dict[str, str]

@dataclasses.dataclass(frozen=True)
class WorkQueue(abc.ABC):
    '''
    Competing consumers with acks : any number of workers `take` items of a
    stage, an item taken is in flight until its worker `ack`s it, and one
    that is never acked ( its worker died ) is handed out again.
    '''

    logger: Logger

    @abc.abstractmethod
    async def put(self, stage: Stage, job_id: str, items: list[dict[str, str]]) -> None:
        '''
        Enqueues every item of the job for the stage, after setting the
        number of items left of the job to `len(items)`.
        '''

    @abc.abstractmethod
    async def take(self, stage: Stage, consumer: str) -> typing.Optional[Item]:
        '''
        The next item of the stage, `None` when there is none for a while.
        '''

    @abc.abstractmethod
    async def ack(self, item: Item) -> typing.Optional[int]:
        '''
        Marks the item done and returns the number of items left of its job
        for its stage : exactly one ack of a job gets `0`. `None` when the
        item was already acked ( handed out twice ) or the ack failed.
        '''
