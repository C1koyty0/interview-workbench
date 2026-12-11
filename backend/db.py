from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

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
    from backend import models  # noqa: F401

    with engine.begin() as connection:
        version = connection.exec_driver_sql("PRAGMA user_version").scalar_one()
        if version > 11:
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
        connection.exec_driver_sql("PRAGMA user_version=11")
