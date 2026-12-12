import os
import sys
import typing
import aiohttp
import contextlib
import fastapi
import slowapi
import logging
import secrets

from logger.client import Logger, Relay
from storage.postgres import PostgresStorage

from app import upload
from app import status
from app import analyze
from app import results
from app import authentication

from storage.interface import Storage
from coordinator.interface import Coordinator
from coordinator.current import get_coordinator_between_workers

API_UPLOAD_JOB_ID_DESCRIPTION: typing.Final[str] = """
every uploaded file belongs to a job(id)
"""

API_UPLOAD_FILENAME_DESCRIPTION: typing.Final[str] = """
relative filename with respect to the source directory root
"""

API_ANALYZE_JOB_ID_DESCRIPTION: typing.Final[str] = """
launch multi-step static code analysis
"""

API_STATUS_JOB_ID_DESCRIPTION: typing.Final[str] = """
launch multi-step static code analysis
"""

API_RESULTS_JOB_ID_DESCRIPTION: typing.Final[str] = """
launch multi-step static code analysis
"""

# pylint: disable=unused-argument,cell-var-from-loop,redefined-outer-name,function-redefined
def create_handlers(
    approved_url: str,
    coordinator: Coordinator,
    storage: Storage,
    logger: Logger
):

    limiter = slowapi.Limiter(key_func=lambda request: request.client.host)

    # argument request IS used ( for authentication check )
    @app.get(f'/api/{approved_url}/getjobid')
    @limiter.limit('100/minute')
    async def _(
        request: fastapi.Request,
        _=fastapi.Depends(authentication.check)
    ):
        return {'job_id': secrets.token_hex(16)}

    # Operator helper: list every job id Redis still knows about, so the
    # caller can cross-reference by prefix/suffix for cleanup, log queries,
    # etc. Cheap (single KEYS *) and rate-limited the same as getjobid.
    # argument request IS used ( for authentication check )
    @app.get(f'/api/{approved_url}/jobids')
    @limiter.limit('100/minute')
    async def _(
        request: fastapi.Request,
        _=fastapi.Depends(authentication.check)
    ):
        return {'job_ids': await coordinator.list_all_job_ids()}

    # Operator helper: wipe one job from every store it touches --
    # Redis status + sidecars, storage metadata rows, the shared-volume
    # directory, AND the postgres logger `logs` rows. The wipe is
    # complete by design so the operator's mental model ("the job is
    # gone") matches every backing store.
    # argument request IS used ( for authentication check )
    @app.delete(f'/api/{approved_url}/jobs/{{job_id}}')
    @limiter.limit('100/minute')
    async def _(
        request: fastapi.Request,
        job_id: str,
        _=fastapi.Depends(authentication.check)
    ):
        await coordinator.clear_job(job_id)
        await storage.clear_job_state(job_id)
        await logger.delete_for_job(job_id)
        return {'cleared': job_id}

    # Operator helper: nuke ALL jobs in one call, logs included. Caller
    # is responsible for confirming intent client-side (CLI flag itself).
    # argument request IS used ( for authentication check )
    @app.delete(f'/api/{approved_url}/jobs')
    @limiter.limit('10/minute')
    async def _(
        request: fastapi.Request,
        _=fastapi.Depends(authentication.check)
    ):
        cleared = await coordinator.clear_all_jobs()
        await storage.clear_all_job_state()
        await logger.delete_all()
        return {'cleared': cleared}

    @app.post(f'/api/{approved_url}/upload')
    async def _(
        request: fastapi.Request,
        job_id: str = fastapi.Query(..., description=API_UPLOAD_JOB_ID_DESCRIPTION),
        filename: str = fastapi.Header(..., alias='X-Path', description=API_UPLOAD_FILENAME_DESCRIPTION),
        _1=fastapi.Depends(authentication.check),
        _2=fastapi.Depends(content_type_check),
    ):
        return await upload.run(request, storage, job_id, filename, logger)

    # argument request IS used ( for authentication check )
    @app.post(f'/api/{approved_url}/analyze')
    @limiter.limit('100/minute')
    async def _(
        request: fastapi.Request,
        job_id: str = fastapi.Query(..., description=API_ANALYZE_JOB_ID_DESCRIPTION),
        _=fastapi.Depends(authentication.check)
    ):
        return await analyze.run(coordinator, job_id)

    # argument request IS used ( for authentication check )
    @app.post(f'/api/{approved_url}/status')
    @limiter.limit('100/minute')
    async def _(
        request: fastapi.Request,
        job_id: str = fastapi.Query(..., description=API_STATUS_JOB_ID_DESCRIPTION),
        _=fastapi.Depends(authentication.check)
    ):
        return await status.run(coordinator, job_id)

    # argument request IS used ( for authentication check )
    @app.post(f'/api/{approved_url}/results')
    @limiter.limit('100/minute')
    async def _(
        request: fastapi.Request,
        job_id: str = fastapi.Query(..., description=API_RESULTS_JOB_ID_DESCRIPTION),
        _=fastapi.Depends(authentication.check)
    ):
        return await results.run(coordinator, job_id)


# every client must have an approved url to access
# (one url per client, which is also rate limited)
def define_endpoints(storage: Storage, coordinator: Coordinator, logger: Logger) -> None:
    num_approved_urls = os.getenv('NUM_APPROVED_URLS', '1')
    approved_urls = [os.getenv(f'APPROVED_URL_{i}', 'scan') for i in range(int(num_approved_urls))]
    for approved_url in approved_urls:
        create_handlers(approved_url, coordinator, storage, logger)

def configure_logger() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s]: %(message)s",
        datefmt="%d/%m/%Y ( %H:%M:%S )",
        stream=sys.stdout
    )

def content_type_check(content_type: str = fastapi.Header(..., alias='Content-Type')) -> bool:

    if content_type != "application/octet-stream":
        raise fastapi.HTTPException(
            status_code=400,
            detail="Invalid content type"
        )

    return True

#: runs in each uvicorn worker process, inside its event loop :
#: startup before the first request ( endpoints included ), shutdown
#: after the last one ( the relay drains, the session closes )
@contextlib.asynccontextmanager
async def lifespan(_: fastapi.FastAPI) -> typing.AsyncGenerator[None, None]:
    async with aiohttp.ClientSession() as session:
        async with Logger(Relay(session)).start() as logger:
            storage = PostgresStorage(logger)
            if coordinator := get_coordinator_between_workers(logger):
                define_endpoints(storage, coordinator, logger)
            yield

app = fastapi.FastAPI(
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
