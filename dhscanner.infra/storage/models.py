import typing
import sqlalchemy

from sqlalchemy.orm import DeclarativeBase # type: ignore[attr-defined]
from sqlalchemy.orm import Mapped # type: ignore[attr-defined]
from sqlalchemy.orm import mapped_column # type: ignore[attr-defined]

from common.language import Language

# pylint: disable=too-few-public-methods
class Base(DeclarativeBase):
    pass

# Stored as its name in a plain string column, not as a native postgres
# enum type: a new `Language` member then needs no `ALTER TYPE`.
LANGUAGE: typing.Final = sqlalchemy.Enum(Language, native_enum=False, length=32)

# pylint: disable=too-few-public-methods
class FileMetadata(Base):

    __tablename__ = 'files'

    file_unique_id: Mapped[str] = mapped_column(sqlalchemy.String, primary_key=True)
    job_id: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False)
    language: Mapped[Language] = mapped_column(LANGUAGE, nullable=False)
    module_name_resolver: Mapped[str] = mapped_column(sqlalchemy.String, nullable=True)
    github_url: Mapped[str] = mapped_column(sqlalchemy.String, nullable=True)
    path_mappings: Mapped[typing.Optional[list[dict[str, str]]]] = mapped_column(sqlalchemy.JSON, nullable=True)

# pylint: disable=too-few-public-methods
class NativeAstMetadata(Base):
    '''
    Initialize with keywords

    ---

    - `native_ast_unique_id`: `str`
    - `job_id`: `str`
    - `original_filename`: `str`
    - `language`: `Language`
    - `module_name_resolver`: `typing.Optional[str]` ( like the module in `go.mod` )
    - `github_url`: `typing.Optional[str]`
    - `path_mappings`: `typing.Optional[list[dict[str, str]]]` ( JSON: [{"from": ..., "to": ...}] )
    '''

    __tablename__ = 'native_asts'

    native_ast_unique_id: Mapped[str] = mapped_column(sqlalchemy.String, primary_key=True)
    job_id: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False)
    language: Mapped[Language] = mapped_column(LANGUAGE, nullable=False)
    module_name_resolver: Mapped[str] = mapped_column(sqlalchemy.String, nullable=True)
    github_url: Mapped[str] = mapped_column(sqlalchemy.String, nullable=True)
    path_mappings: Mapped[typing.Optional[list[dict[str, str]]]] = mapped_column(sqlalchemy.JSON, nullable=True)

# pylint: disable=too-few-public-methods
class DhscannerAstMetadata(Base):
    '''
    Initialize with keywords

    ---

    - `dhscanner_ast_unique_id`: `str`
    - `job_id`: `str`
    - `original_filename`: `str`
    - `language`: `Language`
    '''

    __tablename__ = 'dhscanner_asts'

    dhscanner_ast_unique_id: Mapped[str] = mapped_column(sqlalchemy.String, primary_key=True)
    job_id: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False)
    language: Mapped[Language] = mapped_column(LANGUAGE, nullable=False)

# pylint: disable=too-few-public-methods
class CallablesMetadata(Base):
    '''
    Initialize with keywords

    ---

    - `callable_unique_id`: `str`
    - `num_callables`: `int`
    - `job_id`: `str`
    - `original_filename`: `str`
    - `language`: `Language`
    '''

    __tablename__ = 'callables'

    callable_unique_id: Mapped[str] = mapped_column(sqlalchemy.String, primary_key=True)
    num_callables: Mapped[int] = mapped_column(sqlalchemy.Integer, nullable=False)
    job_id: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False)
    language: Mapped[Language] = mapped_column(LANGUAGE, nullable=False)

# pylint: disable=too-few-public-methods
class FactsMetadata(Base):
    '''
    Initialize with keywords

    ---

    - `facts_unique_id`: `str`
    - `job_id`: `str`
    - `original_filename`: `str`
    - `language`: `Language`
    '''

    __tablename__ = 'knowledge_base_facts'

    facts_unique_id: Mapped[str] = mapped_column(sqlalchemy.String, primary_key=True)
    job_id: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False, index=True)
    original_filename: Mapped[str] = mapped_column(sqlalchemy.String, nullable=False)
    language: Mapped[Language] = mapped_column(LANGUAGE, nullable=False)

# Every per-job row lives in one of these tables; clearing a job means
# DELETE-ing from each by job_id. Adding a new table only requires
# touching this one constant -- the clear paths pick it up.
JOB_SCOPED_TABLES: typing.Final = (
    FileMetadata,
    NativeAstMetadata,
    DhscannerAstMetadata,
    CallablesMetadata,
    FactsMetadata,
)

JobScopedRow = typing.TypeVar(
    'JobScopedRow',
    FileMetadata,
    NativeAstMetadata,
    DhscannerAstMetadata,
    CallablesMetadata,
    FactsMetadata,
)
