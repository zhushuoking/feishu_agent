"""Day 8：数据库连接层。

三个决定，都跟踩过的坑有关：

1. 【时区必须自己管】SQLite 的 DATETIME 不存时区。用 SQLAlchemy 的
   DateTime(timezone=True) 写进去是 2026-11-20 18:00+08:00，读出来变成
   2026-11-20 18:00（naive）。Day 12 的提醒靠时间比较，naive 混进来就是
   8 小时误差。所以这里用 TZAwareDateTime 把时间存成带偏移的 ISO 字符串。

2. 【外键默认是关的】SQLite 每条连接都要手动 PRAGMA foreign_keys=ON，
   否则 FOREIGN KEY 只是一句装饰，删了父表子表还留着。

3. 【WAL + check_same_thread=False】长连接的回调线程和主线程不是同一个，
   SQLite 默认禁止跨线程复用连接。

迁移策略：Day 8 先用 create_all，表结构稳定后再接 Alembic。
现在表还在改，上 Alembic 只会变成每天写两份 schema。
"""

import os
from contextlib import contextmanager
from datetime import datetime
from typing import Optional

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.types import String, TypeDecorator

from models import TZ_SHANGHAI

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(BASE_DIR, "task_agent.db")


def now() -> datetime:
    """系统当前时间，带时区。全项目统一从这里取 now，别到处 datetime.now()。"""
    return datetime.now(tz=TZ_SHANGHAI)


class TZAwareDateTime(TypeDecorator):
    """存成 ISO8601 字符串（含 +08:00），读回来还是 aware datetime。

    坑：TypeDecorator 默认 cache_ok=False 会让 SQLAlchemy 每次重新编译，
    显式声明 cache_ok=True。
    """

    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=TZ_SHANGHAI)
        return value.astimezone(TZ_SHANGHAI).isoformat(timespec="seconds")

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=TZ_SHANGHAI)
        return dt.astimezone(TZ_SHANGHAI)


class Base(DeclarativeBase):
    pass


_engine: Optional[Engine] = None
_session_factory: Optional[sessionmaker] = None
_current_path: str = DEFAULT_DB


def _build_engine(db_path: str) -> Engine:
    engine = create_engine(
        f"sqlite:///{db_path}",
        future=True,
        echo=False,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    return engine


def configure(db_path: Optional[str] = None) -> None:
    """切换数据库文件。测试用它指向临时库，生产不调用。"""
    global _engine, _session_factory, _current_path
    path = db_path or os.getenv("TASK_AGENT_DB") or DEFAULT_DB
    if _engine is not None:
        _engine.dispose()
    _current_path = path
    _engine = _build_engine(path)
    _session_factory = sessionmaker(bind=_engine, expire_on_commit=False, future=True)


def get_engine() -> Engine:
    if _engine is None:
        configure()
    assert _engine is not None
    return _engine


def get_session_factory() -> sessionmaker:
    if _session_factory is None:
        configure()
    assert _session_factory is not None
    return _session_factory


@contextmanager
def session_scope():
    """一个事务边界。正常结束提交，异常回滚，永远关闭。"""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _upgrade(connection) -> None:
    """给已经存在的表补新列。

    create_all 只建不改：老库里 notify_outbox 不会有后来加的 task_uid 列，
    直接查会报 "no such column: notify_outbox.task_uid"。
    新表（task_card）create_all 会自己建，不用管。

    SQLite 的 ADD COLUMN 是原地加、不重写表、不动数据，几毫秒的事，
    拿来应付首期改表足够了。真上生产还是要 Alembic —— 这里只保证
    「升级代码不会让老数据打不开」。
    """
    from sqlalchemy import inspect

    wanted = {
        "task_candidate": {"source_doc_url": "TEXT", "source_doc_key": "VARCHAR(64)"},
        "task": {
            "completion_note": "TEXT",
            "review_note": "TEXT",
            "reviewer_open_id": "VARCHAR(64)",
            "primary_owner_open_id": "VARCHAR(64)",
            "deadline_changed_at": "VARCHAR",
        },
        "task_calendar_event": {
            "synced_version": "INTEGER NOT NULL DEFAULT 0",
            "retry_at": "VARCHAR",
            "request_body": "TEXT",
            "sync_mode": "VARCHAR(16) NOT NULL DEFAULT 'application'",
        },
        "task_status_log": {"task_version": "INTEGER"},
        "notify_outbox": {
            "task_uid": "VARCHAR(32)",
            "task_version": "INTEGER DEFAULT 0",
            "first_attempt_at": "VARCHAR",
            "external_id": "VARCHAR(64)",
        },
    }
    inspector = inspect(connection)
    for table, columns in wanted.items():
        have = {column["name"] for column in inspector.get_columns(table)}
        for name, ddl in columns.items():
            if name not in have:
                connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                if table == "task_status_log" and name == "task_version":
                    # 只给流水完整的旧任务补版本。部分历史记录无法可靠映射回任务版本。
                    connection.exec_driver_sql("""
                        WITH history AS (
                            SELECT log.id, task.version AS current_version,
                                   row_number() OVER (PARTITION BY log.task_id ORDER BY log.id) AS version,
                                   count(*) OVER (PARTITION BY log.task_id) AS log_count
                            FROM task_status_log AS log JOIN task ON task.id = log.task_id
                        )
                        UPDATE task_status_log
                        SET task_version = history.version
                        FROM history
                        WHERE task_status_log.id = history.id
                          AND history.log_count = history.current_version
                    """)


def init_db(db_path: Optional[str] = None) -> None:
    """建表。幂等，重复调用没有副作用。"""
    if db_path:
        configure(db_path)
    import models_db  # noqa: F401  触发 ORM 类注册到 Base.metadata

    engine = get_engine()
    # 接入进程和 Worker 同时启动时，后一个进程应在拿到写锁后再检查列。
    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        Base.metadata.create_all(connection)
        _upgrade(connection)
    _backfill_information_status()


def _backfill_information_status() -> None:
    """历史待开始任务缺字段时隔离到待补充，版本及流水同时更新。"""
    from sqlalchemy import func, or_, select, update
    from models_db import Task, TaskAssignee, TaskStatusLog, TASK_NEEDS_INFO, TASK_TODO

    with session_scope() as session:
        rows = list(session.scalars(select(Task).where(
            Task.status == TASK_TODO,
            or_(Task.deadline_at.is_(None), func.trim(func.coalesce(Task.deliverable, "")) == "",
                ~Task.assignees.any(TaskAssignee.role == "owner")),
        )).all())
        for task in rows:
            changed = session.execute(update(Task).where(
                Task.id == task.id, Task.status == TASK_TODO, Task.version == task.version,
            ).values(status=TASK_NEEDS_INFO, version=Task.version + 1, updated_at=now())
                .execution_options(synchronize_session=False))
            if changed.rowcount:
                session.add(TaskStatusLog(task_id=task.id, from_status=TASK_TODO,
                                          to_status=TASK_NEEDS_INFO, task_version=task.version + 1,
                                          operator_open_id=None,
                                          reason="历史任务字段校验：待补充" + "、".join(task.missing_info),
                                          created_at=now()))


def current_db_path() -> str:
    return _current_path
