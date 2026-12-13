import typing
import asyncio
import dataclasses

from datetime import timedelta

import redis
import redis.asyncio

from common.language import Language
from logger.models import Context, LogMessage
from workqueue.interface import Item, Stage, WorkQueue

REDIS_HOST: typing.Final[str] = 'mq'
REDIS_PORT: typing.Final[int] = 6379

# one consumer group per stream : every worker process of a stage is
# a consumer of it, so each item is handed to exactly one of them
GROUP: typing.Final[str] = 'workers'

# how long `take` waits for a new item before returning `None`
BLOCK_MS: typing.Final[int] = 1000

# an item in flight that long is taken to belong to a dead worker and is
# handed out again ( the slowest callables so far took 90 - 149 s )
RECLAIM_IDLE_MS: typing.Final[int] = 30 * 60 * 1000

# items per round trip when enqueueing a job ( 52k callables for Discourse )
PUT_BATCH_SIZE: typing.Final[int] = 1000

# ack + delete + decrement as one step : the counter goes down once per
# item even when it was handed out twice, and only the ack that takes it
# to 0 sees 0. Acked entries are deleted, so a stream holds only the
# items not done yet.
ACK_SCRIPT: typing.Final[str] = '''
if redis.call('XACK', KEYS[1], ARGV[1], ARGV[2]) == 0 then
    return -1
end
redis.call('XDEL', KEYS[1], ARGV[2])
return redis.call('DECR', KEYS[2])
'''

# ( stream name, its entries ) as xreadgroup replies
Entries = tuple[str, list[tuple[str, typing.Optional[dict[str, str]]]]]

def stream(stage: Stage) -> str:
    return f'workqueue:{stage.value}'

def remaining(stage: Stage, job_id: str) -> str:
    return f'{job_id}:remaining:{stage.value}'

@dataclasses.dataclass(frozen=True)
class RedisStreamsQueue(WorkQueue):
    '''
    One redis stream per stage, in the same redis as the coordinator.
    '''

    client: redis.asyncio.Redis = dataclasses.field(init=False)
    ack_script: typing.Any = dataclasses.field(init=False)
    groups: set[Stage] = dataclasses.field(init=False, default_factory=set)

    def __post_init__(self) -> None:
        client = redis.asyncio.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
        object.__setattr__(self, 'client', client)
        object.__setattr__(self, 'ack_script', client.register_script(ACK_SCRIPT))

    async def ensure_group(self, stage: Stage) -> None:
        if stage in self.groups:
            return
        try:
            # id 0 : items put before the group existed are handed out too
            await self.client.xgroup_create(stream(stage), GROUP, id='0', mkstream=True)
        except redis.exceptions.ResponseError as e:
            if 'BUSYGROUP' not in str(e):
                raise
        self.groups.add(stage)

    @typing.override
    async def put(self, stage: Stage, job_id: str, items: list[dict[str, str]]) -> None:
        await self.ensure_group(stage)
        # the counter first : the first items may be acked before the last ones are put
        await self.client.set(remaining(stage, job_id), len(items))
        for start in range(0, len(items), PUT_BATCH_SIZE):
            pipe = self.client.pipeline(transaction=False)
            for fields in items[start:start + PUT_BATCH_SIZE]:
                entry: dict[typing.Any, typing.Any] = {'job_id': job_id, **fields}
                pipe.xadd(stream(stage), entry)
            await pipe.execute()

    @typing.override
    async def take(self, stage: Stage, consumer: str) -> typing.Optional[Item]:
        try:
            await self.ensure_group(stage)
            claimed = typing.cast(list[typing.Any], await self.client.xautoclaim(
                stream(stage), GROUP, consumer, RECLAIM_IDLE_MS, '0-0', count=1
            ))
            if item := RedisStreamsQueue.first(stage, claimed[1]):
                return item
            response = typing.cast(list[Entries], await self.client.xreadgroup(
                GROUP, consumer, {stream(stage): '>'}, count=1, block=BLOCK_MS
            ))
            for _, entries in response or []:
                if item := RedisStreamsQueue.first(stage, entries):
                    return item
        except redis.exceptions.RedisError:
            await self.not_responding('*')
            await asyncio.sleep(1)
        return None

    @typing.override
    async def ack(self, item: Item) -> typing.Optional[int]:
        try:
            left = await self.ack_script(
                keys=[stream(item.stage), remaining(item.stage, item.job_id)],
                args=[GROUP, item.item_id]
            )
            return None if left < 0 else int(left)
        except redis.exceptions.RedisError:
            await self.not_responding(item.job_id)
            return None

    # The redis-py stubs type every reply as one wide union ; with
    # decode_responses=True a stream entry is ( id, fields ), and fields is
    # None for an entry deleted while in flight.
    @staticmethod
    def first(stage: Stage, entries: list[tuple[str, typing.Optional[dict[str, str]]]]) -> typing.Optional[Item]:
        for item_id, fields in entries:
            if fields is not None:
                job_id = fields.pop('job_id')
                return Item(stage=stage, item_id=item_id, job_id=job_id, fields=fields)
        return None

    async def not_responding(self, job_id: str) -> None:
        await self.logger.warning(
            LogMessage(
                file_unique_id='*',
                job_id=job_id,
                context=Context.COORDINATOR_NOT_RESPONDING,
                original_filename='*',
                language=Language.UNKNOWN,
                duration=timedelta(0)
            )
        )
