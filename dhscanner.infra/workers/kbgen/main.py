import http
import json
import time
import typing
import aiohttp
import dataclasses

from datetime import timedelta

from workqueue.interface import Item
from logger.models import Context, LogMessage
from storage.models import CallablesMetadata
from workers.interface import AbstractItemWorker
from workers.handover import kbgen_item, to_queryengine

TO_KBGEN_URL = 'http://kbgen:3000/kbgen'

# callables in flight per worker process : the stage runs several of them
MAX_NUM_CONCURRENT_CALLABLES = 16

@dataclasses.dataclass(frozen=True)
class Kbgen(AbstractItemWorker):

    session: aiohttp.ClientSession

    @typing.override
    async def run(self, item: Item) -> None:
        c, i = kbgen_item(item)
        await self.kbgen_ith_callable(self.session, c, i)

    @typing.override
    async def stage_finished(self, job_id: str) -> None:
        to_queryengine(job_id, self.the_coordinator)

    async def kbgen_ith_callable(
        self,
        session: aiohttp.ClientSession,
        c: CallablesMetadata,
        i: int
    ) -> None:

        if _callable := await self.read_ith_callablle_file(c, i):
            if content := await self.kbgen(session, _callable, c, i):
                await self.the_storage_guy.save_knowledge_base_facts(content, c, i)
        await self.the_storage_guy.delete_ith_callable(c, i)

    async def kbgen(
        self,
        session: aiohttp.ClientSession,
        _callable: dict[str, typing.Tuple[str, bytes]],
        c: CallablesMetadata,
        i: int
    ) -> typing.Optional[list[dict]]:
        emessage = 'no exceptions'
        start = time.monotonic()
        try:
            async with session.post(TO_KBGEN_URL, json=_callable) as response:
                if response.status == http.HTTPStatus.OK:
                    facts = await response.json()
                    end = time.monotonic()
                    delta = end - start
                    await self.the_logger_dude.info(
                        LogMessage(
                            file_unique_id=c.callable_unique_id,
                            job_id=c.job_id,
                            context=Context.KBGEN_SUCCEEDED,
                            original_filename=c.original_filename,
                            language=c.language,
                            duration=timedelta(seconds=delta),
                            more_details=f'callable({i+1})[#facts={len(facts)}]'
                        )
                    )
                    return facts
                emessage = f'http status {response.status}'

        except aiohttp.ClientError as e:
            emessage = str(e)

        except json.JSONDecodeError as e:
            emessage = str(e)

        end = time.monotonic()
        delta = end - start
        part_1 = f'callable({i+1})'
        part_2 = f'exception(s): {emessage}'
        await self.the_logger_dude.info(
            LogMessage(
                file_unique_id=c.callable_unique_id,
                job_id=c.job_id,
                context=Context.KBGEN_FAILED,
                original_filename=c.original_filename,
                language=c.language,
                duration=timedelta(seconds=delta),
                more_details=f'{part_1}, {part_2}'
            )
        )
        return None

    async def read_ith_callablle_file(self, c: CallablesMetadata, i: int) -> typing.Optional[dict]:
        return await self.the_storage_guy.load_ith_callable(c, i)
