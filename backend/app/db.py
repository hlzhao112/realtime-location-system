from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import NullPool

from .config import get_settings


class Base(DeclarativeBase):
    pass


_url = get_settings().database_url
_kwargs = {"pool_pre_ping": True}
if _url.startswith("sqlite"):
    # SQLite 默认 QueuePool(5+10) 在 MQTT/看板轮询/导出并发时容易耗尽；
    # NullPool 每次用完即关连接，避免 QueuePool timeout。
    _kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    _kwargs["poolclass"] = NullPool
else:
    _kwargs.update(pool_size=20, max_overflow=40, pool_recycle=1800, pool_timeout=60)
engine = create_engine(_url, **_kwargs)

if _url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _connection_record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
        # 个别长请求（如导出）会提前 close，避免生成文件时仍占连接
        if db.is_active:
            db.commit()
    except Exception:
        if db.is_active:
            db.rollback()
        raise
    finally:
        db.close()
