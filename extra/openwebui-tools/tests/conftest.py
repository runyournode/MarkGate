"""A fake open_webui for the tests, over a real database.

The tools query open-webui's tables with SQLAlchemy (models.files.File, models.knowledge.
KnowledgeFile, models.chats.ChatFile, through internal.db.get_async_db_context): these tables are
recreated here with the columns open-webui 0.14.3 declares, in SQLite by default, in PostgreSQL
(open-webui's production database) when OWUI_TEST_PG_URL is set, e.g.
    OWUI_TEST_PG_URL=postgresql+psycopg://test:test@127.0.0.1:15432/owui
The few open-webui functions the tools call are reproduced with the behaviour they rely on.
"""

import contextlib
import importlib.util
import os
import sys
import time
import types
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    String,
    Text,
    create_engine,
    delete,
    event,
    select,
)
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import declarative_base
from sqlalchemy.pool import NullPool

HERE = Path(__file__).resolve().parent.parent
PG_URL = os.environ.get("OWUI_TEST_PG_URL")

Base = declarative_base()


class File(Base):  # open-webui models/files.py
    __tablename__ = "file"
    id = Column(String, primary_key=True)
    user_id = Column(String, index=True)
    hash = Column(Text, nullable=True)
    filename = Column(Text)
    path = Column(Text, nullable=True)
    data = Column(JSON, nullable=True)
    meta = Column(JSON, nullable=True)
    created_at = Column(BigInteger, index=True)
    updated_at = Column(BigInteger)


class KnowledgeFile(Base):  # open-webui models/knowledge.py (foreign keys left out)
    __tablename__ = "knowledge_file"
    id = Column(Text, primary_key=True)
    knowledge_id = Column(Text, nullable=False)
    file_id = Column(Text, nullable=False)
    user_id = Column(Text, nullable=False)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)


class ChatFile(Base):  # open-webui models/chats.py (foreign keys left out)
    __tablename__ = "chat_file"
    id = Column(Text, primary_key=True)
    user_id = Column(Text, nullable=False)
    chat_id = Column(Text, nullable=False)
    message_id = Column(Text, nullable=True)
    file_id = Column(Text, nullable=False)
    created_at = Column(BigInteger, nullable=False)
    updated_at = Column(BigInteger, nullable=False)


# What the fakes need, reset by the `owui` fixture.
STATE = SimpleNamespace(
    sessionmaker=None,
    statements=[],  # SQL sent through the async engine
    readable=set(),  # (user id, file id) granted by has_access_to_file (shares, models...)
    knowledge_owners={},  # knowledge base id -> owner id
    knowledge_grants=set(),  # (user id, knowledge base id) read grants
    delete_errors={},  # file id -> exception raised by delete_file_by_id
)


class HTTPException(Exception):  # fastapi's, for routers.files.delete_file_by_id
    def __init__(self, status_code: int, detail: str = ""):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


@contextlib.asynccontextmanager
async def get_async_db_context(db=None):
    async with STATE.sessionmaker() as session:
        yield session


class Files:
    @staticmethod
    async def update_file_name_by_id(id: str, name: str, db=None):
        async with get_async_db_context() as session:
            file = (
                (await session.execute(select(File).filter_by(id=id))).scalars().first()
            )
            file.filename = name
            file.meta = {**(file.meta or {}), "name": name}
            file.updated_at = int(time.time())
            await session.commit()


class Knowledges:
    @staticmethod
    async def has_file(knowledge_id: str, file_id: str, db=None) -> bool:
        async with get_async_db_context() as session:
            stmt = select(KnowledgeFile.id).filter_by(
                knowledge_id=knowledge_id, file_id=file_id
            )
            return (await session.execute(stmt)).first() is not None

    @staticmethod
    async def check_access_by_user_id(id, user_id, permission="write", db=None) -> bool:
        """models/knowledge.py: the owner, or a grant (here: read grants only)."""
        if id not in STATE.knowledge_owners:
            return False
        if STATE.knowledge_owners[id] == user_id:
            return True
        return permission == "read" and (user_id, id) in STATE.knowledge_grants


class UserModel(SimpleNamespace):  # models/users.py (a pydantic model there)
    def __init__(self, **fields):
        super().__init__(**{"role": "user", **fields})


class Users:
    @staticmethod
    async def get_user_by_id(id: str, db=None):
        return UserModel(id=id, role="admin" if id == "admin" else "user")


async def has_access_to_file(file_id, access_type, user, db=None) -> bool:
    """utils/access_control/files.py: open-webui's sharing rules. Here: STATE.readable (shared
    models, chats, channels...) and the knowledge bases the user may read (like open-webui)."""
    if (user.id, file_id) in STATE.readable:
        return True
    async with get_async_db_context() as session:
        stmt = select(KnowledgeFile.knowledge_id).filter_by(file_id=file_id)
        knowledge_ids = [r[0] for r in (await session.execute(stmt)).all()]
    for knowledge_id in knowledge_ids:
        if await Knowledges.check_access_by_user_id(
            knowledge_id, user.id, permission="read"
        ):
            return True
    return False


async def _has_read_access_to_file(file, user: dict, model_knowledge=None) -> bool:
    """tools/builtin.py, verbatim logic of open-webui 0.14.0-0.14.3."""
    if file.user_id == user.get("id") or user.get("role", "user") == "admin":
        return True
    if model_knowledge and any(
        item.get("type") == "file" and item.get("id") == file.id
        for item in model_knowledge
    ):
        return True
    return await has_access_to_file(
        file_id=file.id, access_type="read", user=UserModel(**user)
    )


async def get_attached_knowledge(model: dict, metadata: dict, user) -> list[dict]:
    """utils/tools.py, the logic of open-webui 0.14.0-0.14.3 (file context mode off)."""
    model_meta = model.get("info", {}).get("meta", {})
    knowledge, seen = [], set()
    for source, items in (
        ("model", model_meta.get("knowledge") or []),
        ("folder", metadata.get("folder_knowledge") or []),
    ):
        for item in items:
            key = (item.get("type"), item.get("id"))
            if isinstance(item, dict) and all(key) and key not in seen:
                knowledge.append({**item, "source": source})
                seen.add(key)
    for item in metadata.get("files") or []:
        if not isinstance(item, dict) or item.get("type") not in ("collection", "note"):
            continue
        key = (item.get("type"), item.get("id"))
        if all(key) and key not in seen:
            knowledge.append({"type": item["type"], "id": item["id"], "source": "chat"})
            seen.add(key)
    if (
        user.role != "admin"
    ):  # a model's file counts if the model's owner owns it, or readable
        owner = model.get("info", {}).get("user_id")
        kept = []
        for item in knowledge:
            if item["type"] == "file" and item["source"] == "model":
                async with get_async_db_context() as session:
                    stmt = select(File.user_id).filter_by(id=item["id"])
                    file_owner = (await session.execute(stmt)).scalar()
                if file_owner != owner and not await has_access_to_file(
                    item["id"], "read", user
                ):
                    continue
            kept.append(item)
        knowledge = kept
    return knowledge


def is_saved_chat_id(chat_id: str | None) -> bool:  # open-webui utils/chat_id.py
    prefixes = ("temporary:", "local:", "channel:", "folder:")
    return bool(chat_id) and not chat_id.startswith(prefixes)


async def delete_file_by_id(request, id: str, user, db=None):
    """routers/files.py: 404 for a file already gone; deletes the row and its links."""
    if id in STATE.delete_errors:
        raise STATE.delete_errors[id]
    async with get_async_db_context() as session:
        if (await session.execute(select(File.id).filter_by(id=id))).first() is None:
            raise HTTPException(404, "Not found")
        await session.execute(delete(ChatFile).filter_by(file_id=id))
        await session.execute(delete(KnowledgeFile).filter_by(file_id=id))
        await session.execute(delete(File).filter_by(id=id))
        await session.commit()
    return {"message": "File deleted successfully"}


def _install_fake_open_webui() -> None:
    modules = {
        "open_webui": {},
        "open_webui.internal": {},
        "open_webui.internal.db": {"get_async_db_context": get_async_db_context},
        "open_webui.models": {},
        "open_webui.models.files": {"File": File, "Files": Files},
        "open_webui.models.knowledge": {
            "KnowledgeFile": KnowledgeFile,
            "Knowledges": Knowledges,
        },
        "open_webui.models.chats": {"ChatFile": ChatFile},
        "open_webui.models.users": {"Users": Users, "UserModel": UserModel},
        "open_webui.utils": {},
        "open_webui.utils.access_control": {},
        "open_webui.utils.access_control.files": {
            "has_access_to_file": has_access_to_file
        },
        "open_webui.utils.chat_id": {"is_saved_chat_id": is_saved_chat_id},
        "open_webui.utils.tools": {"get_attached_knowledge": get_attached_knowledge},
        "open_webui.tools": {},
        "open_webui.tools.builtin": {
            "_has_read_access_to_file": _has_read_access_to_file
        },
        "open_webui.routers": {},
        "open_webui.routers.files": {"delete_file_by_id": delete_file_by_id},
        "fastapi": {"HTTPException": HTTPException},
    }
    for name, attributes in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        sys.modules[name] = module


_install_fake_open_webui()


def load(filename: str):
    """One of the tool files, as open-webui loads it: a module of its own."""
    spec = importlib.util.spec_from_file_location(
        filename.removesuffix(".py"), HERE / filename
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Db:
    """Synchronous access to the test database, to set up and check what the tools see."""

    def __init__(self, engine):
        self.engine = engine
        self.postgres = engine.dialect.name == "postgresql"

    def add_file(
        self, id, filename, content="", meta=None, user_id="u1", created_at=None
    ):
        now = int(time.time())
        with self.engine.begin() as c:
            c.execute(
                File.__table__.insert().values(
                    id=id,
                    user_id=user_id,
                    filename=filename,
                    data={"content": content},
                    meta=meta or {},
                    created_at=now if created_at is None else created_at,
                    updated_at=now,
                )
            )
        return {"type": "file", "id": id}

    def link(self, table, **values):
        now = int(time.time())
        values = {"id": uuid.uuid4().hex, "user_id": "u1", **values}
        with self.engine.begin() as c:
            c.execute(
                table.__table__.insert().values(
                    created_at=now, updated_at=now, **values
                )
            )

    def add_to_knowledge(self, knowledge_id, file_id, owner="u1"):
        STATE.knowledge_owners.setdefault(knowledge_id, owner)
        self.link(KnowledgeFile, knowledge_id=knowledge_id, file_id=file_id)

    def add_to_chat(self, chat_id, file_id):
        self.link(ChatFile, chat_id=chat_id, file_id=file_id)

    def files(self) -> dict[str, str]:
        """{file id: filename}"""
        with self.engine.connect() as c:
            return dict(c.execute(select(File.id, File.filename)).all())

    def execute(self, sql: str) -> None:
        with self.engine.begin() as c:
            c.exec_driver_sql(sql)


@pytest.fixture
def owui(tmp_path):
    """A fresh database behind the fake open_webui; yields a Db to fill it."""
    if PG_URL:
        sync_url, async_url = PG_URL, PG_URL
    else:
        path = tmp_path / "owui.db"
        sync_url, async_url = f"sqlite:///{path}", f"sqlite+aiosqlite:///{path}"
    engine = create_engine(sync_url, poolclass=NullPool)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    # NullPool: each test runs its own event loop, connections are never shared between loops
    async_engine = create_async_engine(async_url, poolclass=NullPool)
    STATE.statements = []

    @event.listens_for(async_engine.sync_engine, "before_cursor_execute")
    def record(conn, cursor, statement, parameters, context, executemany):
        STATE.statements.append(statement)

    STATE.sessionmaker = async_sessionmaker(async_engine, expire_on_commit=False)
    STATE.readable = set()
    STATE.knowledge_owners = {}
    STATE.knowledge_grants = set()
    STATE.delete_errors = {}
    yield Db(engine)
    engine.dispose()
