"""定义 SQLAlchemy 数据表。通过数据库会话读写，接口返回字段由各业务模块筛选。"""

from datetime import datetime, timezone

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from backend.db import Base


def utcnow():
    return datetime.now(timezone.utc)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)


class ResumeVersion(Base):
    __tablename__ = "resume_versions"

    prompt_snapshots: Mapped[dict | None] = mapped_column(JSON)
    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    analysis: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(120))
    analysis_schema_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InterviewPlan(Base):
    __tablename__ = "interview_plans"
    __table_args__ = (
        UniqueConstraint("resume_id", "request_id"),
        Index("uq_interview_plan_inflight", "resume_id", "source_hash", unique=True,
              sqlite_where=text("status IN ('queued', 'running')")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    resume_id: Mapped[int] = mapped_column(ForeignKey("resume_versions.id"), index=True)
    request_id: Mapped[str] = mapped_column(String(80))
    source_hash: Mapped[str] = mapped_column(String(64))
    source_snapshot: Mapped[dict] = mapped_column(JSON)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    plan: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(120))
    generation_config: Mapped[dict] = mapped_column(JSON)
    prompt_id: Mapped[str] = mapped_column(String(80))
    prompt_version: Mapped[str] = mapped_column(String(40))
    prompt_snapshot: Mapped[dict] = mapped_column(JSON)
    prompt_hash: Mapped[str] = mapped_column(String(64))
    response_metadata: Mapped[dict | None] = mapped_column(JSON)
    steps: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InterviewPlanRequest(Base):
    __tablename__ = "interview_plan_requests"

    resume_id: Mapped[int] = mapped_column(ForeignKey("resume_versions.id"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("interview_plans.id"))


class InterviewSession(Base):
    __tablename__ = "interview_sessions"

    prompt_snapshots: Mapped[dict | None] = mapped_column(JSON)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(80), unique=True)
    resume_id: Mapped[int] = mapped_column(ForeignKey("resume_versions.id"))
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("interview_plans.id"))
    status: Mapped[str] = mapped_column(String(20), default="preparing")
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_reason: Mapped[str | None] = mapped_column(String(40))
    transcript: Mapped[list | None] = mapped_column(JSON)
    examination: Mapped[dict | None] = mapped_column(JSON)
    model_protocol: Mapped[list | None] = mapped_column(JSON)
    rounds: Mapped[int] = mapped_column(Integer, default=0)
    review_status: Mapped[str] = mapped_column(String(20), default="pending")
    review_reason: Mapped[str | None] = mapped_column(String(40))
    review: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProfileVersion(Base):
    __tablename__ = 'profile_versions'
    __table_args__ = (
        CheckConstraint("status IN ('active', 'superseded', 'invalid')", name='ck_profile_status'),
        Index('uq_active_profile', 'profile_id', unique=True, sqlite_where=text("status = 'active'")),
        Index('ix_profile_history', 'profile_id', 'ended_at'),
        Index('ix_profile_session', 'session_id'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    profile_id: Mapped[str] = mapped_column(Text)
    session_id: Mapped[str] = mapped_column(ForeignKey('interview_sessions.id'))
    main_question_id: Mapped[str] = mapped_column(String(36))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    question_index: Mapped[int] = mapped_column(Integer)
    observation: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20))
    create_time: Mapped[datetime] = mapped_column('createTime', DateTime(timezone=True), default=utcnow)
    update_time: Mapped[datetime] = mapped_column('updateTime', DateTime(timezone=True), default=utcnow, onupdate=utcnow)
