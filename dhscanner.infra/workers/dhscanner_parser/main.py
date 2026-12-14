from __future__ import annotations

import http
import json
import time
import typing
import pathlib
import aiohttp
import asyncio
import dataclasses

from datetime import timedelta

from logger.models import (
    Context,
    LogMessage
)

from common.language import Language
from workers.interface import AbstractWorker
from workers.handover import to_codegen
from workqueue.interface import WorkQueue
from storage.models import FileMetadata, NativeAstMetadata

# an unbounded gather reads every native ast of the job at once : a full
# Discourse scan ( 19k files, runner #138 ) got the worker killed ( 137 ) ;
# the same bound as codegen. With it, no request waits long for a pooled
# connection, and a timeout ( one slow file ) is logged, not fatal.
MAX_NUM_CONCURRENT_FILES = 8

DHSCANNER_AST_BUILDER_URL = {
    Language.JS: 'http://parsers:3000/from/js/to/dhscanner/ast',
    Language.TS: 'http://parsers:3000/from/ts/to/dhscanner/ast',
    Language.TSX: 'http://parsers:3000/from/ts/to/dhscanner/ast',
    Language.PHP: 'http://parsers:3000/from/php/to/dhscanner/ast',
    Language.PY: 'http://parsers:3000/from/py/to/dhscanner/ast',
    Language.RB: 'http://parsers:3000/from/rb/to/dhscanner/ast',
    Language.CS: 'http://parsers:3000/from/cs/to/dhscanner/ast',
    Language.GO: 'http://parsers:3000/from/go/to/dhscanner/ast',
    # The parsers service hosts `/from/java/to/dhscanner/ast` as of
    # dhscanner-parsers 1.1.25-x64, but the JavaParser.y Happy grammar
    # is currently a minimal skeleton (program rule copied verbatim from
    # JsParser.y, expects an esprima-shaped envelope). Until that grammar
    # is rewritten against frontjava's `{kind, loc, text, children}` tree,
    # every real .java file will log DHSCANNER_PARSING_FAILED at col 2-8
    # of line 1 (the first JSON string literal). The native-parsing stage
    # still succeeds and persists a Java AST, so once the real grammar
    # lands every previously-failed Java file reprocesses cleanly.
    Language.JAVA: 'http://parsers:3000/from/java/to/dhscanner/ast',
    Language.YAML: 'http://parsers:3000/from/yaml/to/dhscanner/ast',
    Language.YML: 'http://parsers:3000/from/yaml/to/dhscanner/ast',
}

@dataclasses.dataclass(kw_only=True, frozen=True)
class Location:

    filename: str
    lineStart: int
    lineEnd: int
    colStart: int
    colEnd: int

    def __str__(self) -> str:
        return f'[{self.lineStart}:{self.colStart}-{self.lineEnd}:{self.colEnd}]'

    @staticmethod
    def from_dict(candidate: dict) -> typing.Optional[Location]:

        if 'filename' not in candidate:
            return None
        if 'lineStart' not in candidate:
            return None
        if 'lineEnd' not in candidate:
            return None
        if 'colStart' not in candidate:
            return None
        if 'colEnd' not in candidate:
            return None

        return Location(
            filename=candidate['filename'],
            lineStart=candidate['lineStart'],
            lineEnd=candidate['lineEnd'],
            colStart=candidate['colStart'],
            colEnd=candidate['colEnd']
        )

@dataclasses.dataclass(frozen=True)
class DhscannerParser(AbstractWorker):

    # the job's dhscanner asts become the codegen stage items
    the_work_queue: WorkQueue

    @typing.override
    async def run(self, job_id: str) -> None:
        asts = await self.the_storage_guy.load_native_asts_metadata_from_db(job_id)
        all_files = await self.the_storage_guy.load_files_metadata_from_db(job_id)
        directories, filenames = self._collect_directories_and_filenames(all_files)
        limit = asyncio.Semaphore(MAX_NUM_CONCURRENT_FILES)
        async with aiohttp.ClientSession() as session:
            tasks = [
                self.run_single_ast_bounded(session, f, directories, filenames, limit)
                for f in asts
            ]
            await asyncio.gather(*tasks)

    # pylint: disable=too-many-arguments, too-many-positional-arguments
    async def run_single_ast_bounded(
        self,
        session: aiohttp.ClientSession,
        a: NativeAstMetadata,
        directories: list[str],
        filenames: list[str],
        limit: asyncio.Semaphore
    ) -> None:
        async with limit:
            # go : imports of the module named in go.mod are 1st party , and the
            # module path is often not the github url ( module example.dev )
            repo_prefix = a.module_name_resolver or a.github_url
            await self.run_single_ast(session, a, directories, filenames, repo_prefix)

    @typing.override
    async def mark_jobs_finished(self, job_ids: list[str]) -> None:
        for job_id in job_ids:
            await to_codegen(job_id, self.the_storage_guy, self.the_coordinator, self.the_work_queue)

    # pylint: disable=too-many-arguments, too-many-positional-arguments
    async def run_single_ast(
        self,
        session: aiohttp.ClientSession,
        a: NativeAstMetadata,
        directories: list[str],
        filenames: list[str],
        github_url: typing.Optional[str]
    ) -> None:

        if native_ast := await self.read_native_ast_file(a):
            if content := await self.parse(session, native_ast, a, directories, filenames, github_url):
                await self.the_storage_guy.save_dhscanner_ast(content, a)
        await self.the_storage_guy.delete_native_ast(a)

    # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
    async def parse(
        self,
        session: aiohttp.ClientSession,
        code: dict[str, typing.Tuple[str, bytes]],
        a: NativeAstMetadata,
        directories: list[str],
        filenames: list[str],
        github_url: typing.Optional[str]
    ) -> typing.Optional[dict]:
        start = time.monotonic()
        url = DHSCANNER_AST_BUILDER_URL[a.language]
        # Diagnostic accumulator for the SYSTEM_FAILURE fall-through. Without
        # this the log row for every non-200 / decode-error just said
        # 'nothing else to add', which cost us 97 silently-lost YAML files
        # before we noticed the parsers image was serving a 404 for
        # /from/yaml/to/dhscanner/ast. Every non-success branch below sets
        # `emessage` before falling through.
        emessage = 'no exception'
        try:
            payload = {
                'filename': code['source'][0],
                # `errors='replace'` so a non-utf-8 byte in the stored
                # native AST can't crash the whole worker via an unhandled
                # UnicodeDecodeError. See the matching note in
                # workers/native_parser/main.py.
                'content': code['source'][1].decode('utf-8', errors='replace'),
                'optional_github_url': github_url,
                'source_containing_dirs': directories,
                'all_filenames': filenames,
                'path_mappings': a.path_mappings
            }
            async with session.post(url, json=payload) as response:
                if response.status == http.HTTPStatus.OK:
                    dhscanner_ast: dict = await response.json()
                    end = time.monotonic()
                    delta = end - start
                    context = Context.DHSCANNER_PARSING_SUCCEEDED
                    more_details = 'nothing else to add'
                    dhscanner_ast_as_string = json.dumps(dhscanner_ast)
                    corresponding_byte_size = len(dhscanner_ast_as_string)

                    if 'status' in dhscanner_ast and dhscanner_ast['status'] == 'FAILED':
                        context = Context.DHSCANNER_PARSING_FAILED
                        more_details = 'could not extract parse error location'
                        if 'location' in dhscanner_ast:
                            if location := Location.from_dict(dhscanner_ast['location']):
                                more_details = str(location)

                    await self.the_logger_dude.info(
                        LogMessage(
                            file_unique_id=a.native_ast_unique_id,
                            job_id=a.job_id,
                            context=context,
                            original_filename=a.original_filename,
                            language=a.language,
                            duration=timedelta(seconds=delta),
                            more_details=more_details,
                            corresponding_byte_size=corresponding_byte_size
                        )
                    )

                    return dhscanner_ast

                # Non-200 from the parsers service. This is the branch that
                # bit us when the prebuilt parsers image lacked the
                # /from/yaml/to/dhscanner/ast route and returned an HTML
                # 404 page. Capture status + a small body slice so the log
                # row explains WHICH endpoint is broken and how.
                try:
                    body = await response.text()
                except (aiohttp.ClientError, UnicodeDecodeError) as _read_err:
                    body = f'<body unreadable: {type(_read_err).__name__}: {_read_err}>'
                emessage = f'HTTP {response.status} from {url}: {body[:500]}'

        except aiohttp.ClientError as e:
            emessage = f'aiohttp.ClientError: {e}'

        except TimeoutError as e:
            emessage = f'TimeoutError: {e}'

        except json.JSONDecodeError as e:
            emessage = f'json.JSONDecodeError: {e}'

        # Defensive: `response.json()` ultimately decodes utf-8 internally;
        # any non-utf-8 byte in the parsers-service response would otherwise
        # surface as an unhandled UnicodeDecodeError and topple the worker.
        # Logging a single file as DHSCANNER_PARSING_SYSTEM_FAILURE is the
        # right outcome instead.
        except UnicodeDecodeError as e:
            emessage = f'UnicodeDecodeError: {e}'

        end = time.monotonic()
        delta = end - start
        await self.the_logger_dude.info(
            LogMessage(
                file_unique_id=a.native_ast_unique_id,
                job_id=a.job_id,
                context=Context.DHSCANNER_PARSING_SYSTEM_FAILURE,
                original_filename=a.original_filename,
                language=a.language,
                duration=timedelta(seconds=delta),
                more_details=f'exception(s): {emessage}'
            )
        )
        return None

    async def read_native_ast_file(
        self, a: NativeAstMetadata
    ) -> typing.Optional[dict[str, typing.Tuple[str, bytes]]]:
        if code := await self.the_storage_guy.load_native_ast(a):
            return { 'source': (a.original_filename, code) }

        return None

    @staticmethod
    def _collect_directories_and_filenames(
        files: list[FileMetadata]
    ) -> tuple[list[str], list[str]]:

        directories_set: set[str] = set()
        filenames_list: list[str] = []

        for f in files:
            file_path = pathlib.Path(f.original_filename)
            filenames_list.append(f.original_filename)

            file_dir = file_path.parent
            if file_dir != pathlib.Path('.'):
                dir_str = file_dir.as_posix()
                directories_set.add(dir_str)

        directories_list = sorted(list(directories_set))

        return directories_list, filenames_list
