from __future__ import annotations

import http
import typing
import aiohttp
import asyncio
import dataclasses

from logger.models import Level, LogMessage

MAX_RETRIES: typing.Final[int] = 3
RETRY_DELAY: typing.Final[float] = 0.5
LOGGER_URL:typing.Final[str] = 'http://logger_server:8000/log'
LOGGER_BASE_URL: typing.Final[str] = 'http://logger_server:8000'

@dataclasses.dataclass(frozen=True)
class Logger:
    '''
    One `aiohttp.ClientSession` per process, injected by the caller : a
    session is a connection pool, so every log message reuses its warm
    keep-alive connections to the logger server. A session per message
    meant a new pool, a DNS lookup and a TCP connect for every log line
    ( ~158k of them in one Discourse kbgen stage ).

    The session belongs to the event loop it is created in : build it
    inside a running loop ( an `async def`, or the app's startup ).
    '''

    session: aiohttp.ClientSession

    async def send_attempt(self, message: LogMessage, _level: Level) -> bool:
        try:
            async with self.session.post(LOGGER_URL, json=message.tojson()) as response:
                return response.status == http.HTTPStatus.OK
        except aiohttp.ClientError:
            return False

    async def send(self, message: LogMessage, level: Level) -> None:
        reactive_delay = RETRY_DELAY
        for _ in range(MAX_RETRIES):
            if await self.send_attempt(message, level):
                break
            await asyncio.sleep(reactive_delay)
            reactive_delay *= 2

    async def error(self, message: LogMessage) -> None:
        await self.send(message, Level.ERROR)

    async def info(self, message: LogMessage) -> None:
        await self.send(message, Level.INFO)

    async def warning(self, message: LogMessage) -> None:
        await self.send(message, Level.WARNING)

    async def debug(self, message: LogMessage) -> None:
        await self.send(message, Level.DEBUG)

    async def delete_for_job(self, job_id: str) -> bool:
        # Operator-only: wipe every PG `logs` row that references this
        # job. Surfaces errors as a boolean (mirrors `send_attempt`) so
        # the caller can decide whether to flag a partial wipe to the
        # human without raising across the FastAPI handler boundary.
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
