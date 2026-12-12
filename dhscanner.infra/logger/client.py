from __future__ import annotations

import sys
import http
import typing
import aiohttp
import asyncio
import contextlib
import collections
import dataclasses

from logger.models import LogMessage

MAX_RETRIES: typing.Final[int] = 3
RETRY_DELAY: typing.Final[float] = 0.5
LOGGER_BATCH_URL: typing.Final[str] = 'http://logger_server:8000/logs'
LOGGER_BASE_URL: typing.Final[str] = 'http://logger_server:8000'
MAX_NUM_MESSAGES: typing.Final[int] = 10_000
MAX_BATCH_SIZE: typing.Final[int] = 1_000
LINGER_SECONDS: typing.Final[float] = 0.5
CLOSE_TIMEOUT_SECONDS: typing.Final[float] = 10.0

@dataclasses.dataclass(frozen=True)
class Logger:

    #: * buffered messages ( sent in batches )
    #: * provides access to the actual logger db
    #: * injected
    relay: Relay

    @contextlib.asynccontextmanager
    async def start(self) -> typing.AsyncGenerator[Logger, None]:
        async with self.relay:
            yield self

    def enqueue(self, message: LogMessage) -> None:
        self.relay.submit(message)

    async def error(self, message: LogMessage) -> None:
        self.enqueue(message)

    async def info(self, message: LogMessage) -> None:
        self.enqueue(message)

    async def warning(self, message: LogMessage) -> None:
        self.enqueue(message)

    async def debug(self, message: LogMessage) -> None:
        self.enqueue(message)

    async def delete_for_job(self, job_id: str) -> bool:
        return await self.relay.delete_for_job(job_id)

    async def delete_all(self) -> bool:
        return await self.relay.delete_all()

@dataclasses.dataclass(frozen=True)
class Relay:
    '''
    Carries log messages from the process to the logger server, off the
    hot path : `submit` only enqueues, a background task sends batches.
    A batch leaves when it is full, or `LINGER_SECONDS` after its first
    message, whichever comes first.

    Built once per process and injected into the `Logger` :

        session = aiohttp.ClientSession()
        async with Logger(Relay(session)).start() as logger:
            ...
    '''

    #: shared (injected) session
    session: aiohttp.ClientSession

    #: buffer layer on top of the logger db
    log_message_queue: asyncio.Queue[LogMessage] = dataclasses.field(
        init=False, default_factory=lambda: asyncio.Queue(maxsize=MAX_NUM_MESSAGES)
    )

    #: messages lost on the way : `dropped` ( queue full, logger down ), `rejected` ( 422 )
    lost: collections.Counter[str] = dataclasses.field(init=False, default_factory=collections.Counter)

    #: the background task that drains the queue into the logger db
    #: ( asyncio keeps only weak references to tasks : this set holds the strong one )
    tasks: set[asyncio.Task[None]] = dataclasses.field(init=False, default_factory=set)

    async def __aenter__(self) -> Relay:
        self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    def start(self) -> None:
        self.tasks.add(asyncio.get_running_loop().create_task(self.run_forever()))

    async def close(self) -> None:
        # wait until every queued message has been sent ( or given up on ),
        # then stop : a bounded wait, a dead logger server can't hang shutdown
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_TIMEOUT_SECONDS):
                await self.log_message_queue.join()
        for task in self.tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.tasks.clear()

    def submit(self, message: LogMessage) -> None:
        try:
            self.log_message_queue.put_nowait(message)
        except asyncio.QueueFull:
            self.report_lost('dropped', 1)

    def report_lost(self, why: str, n: int) -> None:
        before = self.lost[why]
        self.lost[why] += n
        # once, then every ~1000 : loud enough, without flooding stderr
        if before == 0 or before // 1000 != self.lost[why] // 1000:
            print(f'[logger] {self.lost[why]} log message(s) {why} so far', file=sys.stderr, flush=True)

    async def run_forever(self) -> None:
        while True:
            batch = await self.next_batch()
            try:
                await self.send_batch(batch)
            # pylint: disable=broad-exception-caught
            # ( asyncio.CancelledError is a BaseException : shutdown still stops the relay )
            except Exception as e:
                # the relay must outlive any single bad batch
                print(f'[logger] relay error: {e!r}', file=sys.stderr, flush=True)
                self.report_lost('dropped', len(batch))
            finally:
                for _ in batch:
                    self.log_message_queue.task_done()

    async def next_batch(self) -> list[LogMessage]:
        # size or time, whichever comes first : a full batch leaves at once
        # ( bursts ), a partial one waits at most LINGER_SECONDS ( quiet times )
        batch = [await self.log_message_queue.get()]
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LINGER_SECONDS
        while len(batch) < MAX_BATCH_SIZE:
            if not self.log_message_queue.empty():
                batch.append(self.log_message_queue.get_nowait())
                continue
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(remaining):
                    batch.append(await self.log_message_queue.get())
            except TimeoutError:
                break
        return batch

    async def send_batch(self, batch: list[LogMessage]) -> None:
        payload = [message.tojson() for message in batch]
        reactive_delay = RETRY_DELAY
        for _ in range(MAX_RETRIES):
            try:
                async with self.session.post(LOGGER_BATCH_URL, json=payload) as response:
                    if response.status == http.HTTPStatus.OK:
                        return
                    if response.status == http.HTTPStatus.UNPROCESSABLE_ENTITY:
                        # the valid ones were stored : resending can't fix the rest
                        details = await response.json()
                        self.report_lost('rejected', len(details.get('rejected', [])))
                        return
            except aiohttp.ClientError:
                pass
            await asyncio.sleep(reactive_delay)
            reactive_delay *= 2
        self.report_lost('dropped', len(batch))

    async def delete_for_job(self, job_id: str) -> bool:
        # Operator-only: wipe every PG `logs` row that references this
        # job. Surfaces errors as a boolean so the caller can decide
        # whether to flag a partial wipe to the human without raising
        # across the FastAPI handler boundary.
        url = f'{LOGGER_BASE_URL}/log/{job_id}'
        try:
            async with self.session.delete(url) as response:
                return response.status == http.HTTPStatus.OK
        except aiohttp.ClientError:
            return False

    async def delete_all(self) -> bool:
        # Bulk wipe, paired with `--clear-all` on the CLI side.
        url = f'{LOGGER_BASE_URL}/log'
        try:
            async with self.session.delete(url) as response:
                return response.status == http.HTTPStatus.OK
        except aiohttp.ClientError:
            return False
