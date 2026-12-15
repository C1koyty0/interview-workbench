"""Derive a single local user's profile from frozen, reviewed main questions."""

from datetime import datetime, timezone
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.interview.review_groups import WORKFLOW
from backend.models import InterviewSession, ProfileVersion


def _knowledge_ids(question: dict, plan: dict) -> list[str]:
    ids = question.get('knowledge_ids')
    if ids is None:
        # Runtime questions can be reordered, paraphrased or introduced mid-session.
        matches = [row for row in plan.get('questions', [])
                   if row.get('content') == question['question']
                   and row.get('dimension') == question['dimension_id']]
        ids = matches[0].get('knowledge_ids') if len(matches) == 1 else None
    return sorted(set(ids or []))


def _points(rows: list[dict], sources: set[str]) -> list[dict]:
    points = []
    for row in rows:
        refs = row.get('source_message_ids')
        if refs and set(refs) <= sources and row.get('summary', '').strip():
            points.append({'summary': row['summary'], 'source_message_ids': list(refs)})
    return points


def _observations(item: InterviewSession) -> dict[str, ProfileVersion]:
    sid, ended_at, review = item.id, item.ended_at, item.review
    if (item.status != 'ended' or item.review_status == 'skipped'
            or not review or review.get('workflow') != WORKFLOW
            or review.get('eligibility_conflict') or review.get('eligibility_recheck')):
        return {}
    rows = {}
    data = review['input']
    sources = {message['id'] for message in data['messages'] if message['role'] == 'user'}
    for index, question in enumerate(data['context']['examination']['questions']):
        gid = question['id']
        child = review['main_questions'].get(gid, {})
        if child.get('status') != 'complete':
            continue
        result = child['result']
        points = {key: _points(result.get(key, []), sources)
                  for key in ('evidence', 'resolved_points', 'pending_points', 'strengths', 'weaknesses')}
        if not points['evidence'] or result['main_question_id'] != gid:
            continue
        ids = _knowledge_ids(question, data['plan'])
        # A joint assessment cannot establish the same judgement for each component.
        key = ('knowledge:' + ','.join(quote(i, safe='') for i in ids)
               if ids else f'question:{sid}:{gid}')
        observation = {
            'session_id': sid, 'main_question_id': gid,
            'ended_at': data['context'].get('ended_at') or (ended_at.isoformat() if ended_at else None),
            'name': question['objective'], 'summary': result['review'], **points,
        }
        rows[gid] = ProfileVersion(
            profile_id=key, session_id=sid, main_question_id=gid, question_index=index,
            ended_at=ended_at, observation={**observation, 'knowledge_ids': ids}, status='superseded',
        )
    return rows


_RECENT = (ProfileVersion.ended_at.desc(), ProfileVersion.session_id.desc(),
           ProfileVersion.question_index.desc(), ProfileVersion.id.desc())


def sync_session(db: Session, item: InterviewSession) -> None:
    """Reconcile one frozen review inside the caller's SQLite write transaction."""
    desired = _observations(item)
    affected = set()
    existing = db.scalars(select(ProfileVersion).where(
        ProfileVersion.session_id == item.id, ProfileVersion.status != 'invalid',
    ).order_by(ProfileVersion.id.desc())).all()
    latest = {}
    for row in existing:
        gid = row.main_question_id
        new = desired.get(gid)
        if not new or new.profile_id != row.profile_id:
            # Withdraw every revision of this source so an older correction cannot resurface.
            row.status = 'invalid'
            affected.add(row.profile_id)
        else:
            latest.setdefault(gid, row)
    for gid, new in desired.items():
        previous = latest.get(gid)
        if previous and previous.observation == new.observation and previous.question_index == new.question_index:
            continue
        db.add(new)
        affected.add(new.profile_id)
    if not affected:
        return
    db.flush()
    for key in affected:
        # An older interview may finish grading last. Only event order determines precedence.
        winner = db.scalar(select(ProfileVersion).where(
            ProfileVersion.profile_id == key, ProfileVersion.status != 'invalid',
        ).order_by(*_RECENT).limit(1))
        if winner is None or winner.status == 'active':
            continue
        active = db.scalar(select(ProfileVersion).where(
            ProfileVersion.profile_id == key, ProfileVersion.status == 'active'))
        if active:
            active.status = 'superseded'
            db.flush()  # Release the partial unique index before promoting a replacement.
        winner.status = 'active'
        db.flush()


def backfill(db: Session) -> None:
    statement = select(InterviewSession).where(InterviewSession.status == 'ended').order_by(
        InterviewSession.ended_at, InterviewSession.id)
    for item in db.scalars(statement.execution_options(yield_per=20)):
        sync_session(db, item)


def _utc(value: datetime) -> str:
    # SQLite returns naive datetimes even for timezone-aware UTC columns.
    return value.replace(tzinfo=timezone.utc).isoformat()


def history(db: Session, profile_id: str | None = None) -> list[dict]:
    """Include withdrawn versions even when no current observation remains."""
    statement = select(ProfileVersion).order_by(*_RECENT)
    if profile_id is not None:
        statement = statement.where(ProfileVersion.profile_id == profile_id)
    return [{**row.observation, 'id': row.profile_id, 'version_id': row.id, 'status': row.status,
             'createTime': _utc(row.create_time), 'updateTime': _utc(row.update_time)}
            for row in db.scalars(statement)]


def snapshot(db: Session) -> list[dict]:
    rows = history(db)
    grouped = {}
    for row in rows:
        grouped.setdefault(row['id'], []).append(row)
    return [{**row, 'history': grouped[row['id']]} for row in rows if row['status'] == 'active']
