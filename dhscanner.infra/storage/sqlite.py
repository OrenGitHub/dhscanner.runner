import time
import typing
import dataclasses
import sqlalchemy

from sqlalchemy.orm import sessionmaker

from storage import models
from storage.local import LocalStorage

# How long a write waits for the sqlite lock before `database is locked`.
# The app runs several uvicorn processes and the cli uploads a batch of
# files at once : every upload commits a row, one writer at a time. The
# default 5 sec ran out under such a batch and the upload answered 500.
SQLITE_BUSY_TIMEOUT_SECONDS: typing.Final[int] = 20

MAX_NUM_ATTEMPTS_WAITING_FOR_TABLES: typing.Final[int] = 10

engine = sqlalchemy.create_engine(
    'sqlite:///transient_storage/dhscanner.db',
    connect_args={'check_same_thread': False, 'timeout': SQLITE_BUSY_TIMEOUT_SECONDS}
)

SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)

@dataclasses.dataclass(frozen=True)
class SQLiteStorage(LocalStorage):
    '''
    Metadata rows in one sqlite file on the shared volume. One writer at a
    time for the whole database, and the driver is synchronous : every
    call below blocks the event loop. Fine for a single process, not for
    the app + workers stack ( see `PostgresStorage` ).
    '''

    def __post_init__(self) -> None:
        for _ in range(MAX_NUM_ATTEMPTS_WAITING_FOR_TABLES):
            if sqlalchemy.inspect(engine).has_table(models.FileMetadata.__tablename__):
                return
            time.sleep(1)
        raise RuntimeError('sqlite storage: metadata tables not found')

    @staticmethod
    def create_tables() -> None:
        models.Base.metadata.create_all(bind=engine)

    @typing.override
    async def add_rows(self, rows: typing.Sequence[models.Base]) -> None:
        with SessionLocal() as session:
            session.add_all(rows)
            session.commit()

    @typing.override
    async def load_rows(self, table: type[models.JobScopedRow], job_id: str) -> list[models.JobScopedRow]:
        with SessionLocal() as session:
            stmt = sqlalchemy.select(table).where(table.job_id == job_id)
            return list(session.execute(stmt).scalars().all())

    @typing.override
    async def delete_rows(self, job_id: typing.Optional[str]) -> None:
        with SessionLocal() as session:
            for table in models.JOB_SCOPED_TABLES:
                stmt = sqlalchemy.delete(table)
                if job_id is not None:
                    stmt = stmt.where(table.job_id == job_id)
                session.execute(stmt)
            session.commit()
