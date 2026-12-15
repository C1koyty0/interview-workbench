"""管理 SQLite 连接和表结构。启动时调用 init_db，业务事务使用 session_scope。"""

from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from backend.config import settings


class Base(DeclarativeBase):
    pass


engine = create_engine(settings.db_url, connect_args={"check_same_thread": False})


def sqlite_pragmas(connection, _record):
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.close()


event.listen(engine, "connect", sqlite_pragmas)


SessionLocal = sessionmaker(engine, expire_on_commit=False)


# 用 with session_scope() as db 包裹一次事务，正常退出提交，异常时回滚并继续抛出。
@contextmanager
def session_scope():
    with SessionLocal() as db:
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise


def init_db():
    """创建缺失的表并升级旧库，遇到比当前程序更新的库版本时停止。"""
    from backend import models  # noqa: F401

    with engine.begin() as connection:
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        version = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
        if version > 12:
            raise RuntimeError(f"Unsupported database schema version: {version}")
        # Removed collection/question tables remain untouched in existing databases.
        # Fresh databases create only the interview application's tables.
        Base.metadata.create_all(connection)
        if version < 8:
            for table in ('resume_versions', 'interview_sessions'):
                columns = {column[1] for column in connection.exec_driver_sql(f'PRAGMA table_info({table})')}
                if 'prompt_snapshots' not in columns:
                    connection.exec_driver_sql(f'ALTER TABLE {table} ADD COLUMN prompt_snapshots JSON')
        if version < 10:
            columns = {column[1] for column in connection.exec_driver_sql('PRAGMA table_info(interview_plans)')}
            if 'steps' not in columns:
                connection.exec_driver_sql('ALTER TABLE interview_plans ADD COLUMN steps JSON')
        if version < 11:
            columns = {column[1] for column in connection.exec_driver_sql('PRAGMA table_info(interview_sessions)')}
            for name in ('examination', 'model_protocol'):
                if name not in columns:
                    connection.exec_driver_sql(f'ALTER TABLE interview_sessions ADD COLUMN {name} JSON')
        if version < 12:
            from backend.interview.profile import backfill

            with Session(bind=connection) as db:
                backfill(db)
                db.flush()
        connection.exec_driver_sql("PRAGMA user_version=12")
