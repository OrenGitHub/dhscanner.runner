import http
import json
import time
import typing
import aiohttp
import dataclasses

from datetime import timedelta

from workqueue.interface import Item
from logger.models import Context, LogMessage
from storage.models import DhscannerAstMetadata
from workers.interface import AbstractItemWorker
from workers.handover import codegen_item, to_kbgen

TO_CODEGEN_URL = 'http://codegen:3000/codegen'

# each in flight file holds its whole dhscanner ast as a python dict ;
# an unbounded gather loads every file of the job at once ( a full
# Weblate scan pushed this worker past 4.9 GB and the docker vm to its cap ).
# Per worker process : the stage runs several of them.
MAX_NUM_CONCURRENT_FILES = 8

@dataclasses.dataclass(frozen=True)
class Codegen(AbstractItemWorker):

    session: aiohttp.ClientSession

    @typing.override
    async def run(self, item: Item) -> None:
        a = codegen_item(item)
        if dhscanner_ast := await self.read_dhscanner_ast_file(a):
            if content := await self.codegen(self.session, dhscanner_ast, a):
                await self.the_storage_guy.save_callables(content, a)
        await self.the_storage_guy.delete_dhscanner_ast(a)

    @typing.override
    async def stage_finished(self, job_id: str) -> None:
        await to_kbgen(job_id, self.the_storage_guy, self.the_coordinator, self.the_work_queue)

    async def codegen(
        self,
        session: aiohttp.ClientSession,
        dhscanner_ast: dict,
        a: DhscannerAstMetadata
    ) -> list[dict]:
        start = time.monotonic()
        try:
            async with session.post(TO_CODEGEN_URL, json=dhscanner_ast) as response:
                if response.status == http.HTTPStatus.OK:
                    callables = await response.json()
                    end = time.monotonic()
                    delta = end - start
                    if 'actualCallables' in callables:
                        actualCallables = callables['actualCallables']
                        if isinstance(actualCallables, list):
                            n = len(actualCallables)
                            await self.the_logger_dude.info(
                                LogMessage(
                                    file_unique_id=a.dhscanner_ast_unique_id,
                                    job_id=a.job_id,
                                    context=Context.CODEGEN_SUCCEEDED,
                                    original_filename=a.original_filename,
                                    language=a.language,
                                    duration=timedelta(seconds=delta),
                                    more_details=f'callables({n})'
                                )
                            )
                            return actualCallables

        except aiohttp.ClientError:
            pass

        except json.JSONDecodeError:
            pass

        end = time.monotonic()
        delta = end - start
        await self.the_logger_dude.info(
            LogMessage(
                file_unique_id=a.dhscanner_ast_unique_id,
                job_id=a.job_id,
                context=Context.CODEGEN_FAILED,
                original_filename=a.original_filename,
                language=a.language,
                duration=timedelta(seconds=delta)
            )
        )
        return []

    async def read_dhscanner_ast_file(self, a: DhscannerAstMetadata) -> typing.Optional[dict]:
        if content := await self.the_storage_guy.load_dhscanner_ast(a):
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                pass

        return None
