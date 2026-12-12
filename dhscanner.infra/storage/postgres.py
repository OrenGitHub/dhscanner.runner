import os
import time
import typing
import dataclasses
import sqlalchemy

from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from storage import models
from storage.local import LocalStorage

DB_USER: typing.Final[str] = os.getenv('POSTGRES_USER', 'user')
DB_PASSWORD: typing.Final[str] = os.getenv('POSTGRES_PASSWORD', 'password')
DB_HOST: typing.Final[str] = os.getenv('STORAGE_DB_HOST', 'storage_db')
DB_NAME: typing.Final[str] = 'storage'

# psycopg ( v3 ) is both a sync and an async driver : the sync engine
# creates the tables and waits for them, the async one serves the rows.
DATABASE_URL: typing.Final[str] = f'postgresql+psycopg://{DB_USER}:{DB_PASSWORD}@{DB_HOST}/{DB_NAME}'

# Per process ( 8 uvicorn workers + 5 pipeline workers ) : 20 at most
# each, below the `max_connections` the storage_db service sets.
POOL_SIZE: typing.Final[int] = 10
POOL_MAX_OVERFLOW: typing.Final[int] = 10

# A fresh postgres volume takes a few seconds to initialize, then the app
# creates the tables : workers starting alongside wait for both.
MAX_NUM_ATTEMPTS_WAITING_FOR_TABLES: typing.Final[int] = 60

sync_engine = sqlalchemy.create_engine(DATABASE_URL, poolclass=NullPool)

engine = create_async_engine(DATABASE_URL, pool_size=POOL_SIZE, max_overflow=POOL_MAX_OVERFLOW)

# rows stay readable after commit, without a lazy ( sync ) reload
SessionLocal = async_sessionmaker(bind=engine, expire_on_commit=False)

@dataclasses.dataclass(frozen=True)
class PostgresStorage(LocalStorage):
    '''
    Metadata rows in postgres ( the `storage_db` compose service ) :
    concurrent writers from every process, and an async driver, so
    reading and writing rows never blocks the event loop.
    '''

    def __post_init__(self) -> None:
        for _ in range(MAX_NUM_ATTEMPTS_WAITING_FOR_TABLES):
            try:
                if sqlalchemy.inspect(sync_engine).has_table(models.FileMetadata.__tablename__):
                    return
            except sqlalchemy.exc.OperationalError:
                pass
            time.sleep(1)
        raise RuntimeError('postgres storage: metadata tables not found')

    @staticmethod
    def create_tables() -> None:
        for _ in range(MAX_NUM_ATTEMPTS_WAITING_FOR_TABLES):
            try:
                models.Base.metadata.create_all(bind=sync_engine)
                return
            except sqlalchemy.exc.OperationalError:
                time.sleep(1)
        raise RuntimeError('postgres storage: database unreachable')

    @typing.override
    async def add_rows(self, rows: typing.Sequence[models.Base]) -> None:
        async with SessionLocal() as session:
            session.add_all(rows)
            await session.commit()

    @typing.override
    async def load_rows(self, table: type[models.JobScopedRow], job_id: str) -> list[models.JobScopedRow]:
        async with SessionLocal() as session:
            stmt = sqlalchemy.select(table).where(table.job_id == job_id)
            return list((await session.execute(stmt)).scalars().all())

    @typing.override
    async def delete_rows(self, job_id: typing.Optional[str]) -> None:
        async with SessionLocal() as session:
            for table in models.JOB_SCOPED_TABLES:
                stmt = sqlalchemy.delete(table)
                if job_id is not None:
                    stmt = stmt.where(table.job_id == job_id)
                await session.execute(stmt)
            await session.commit()
