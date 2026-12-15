import copy
from datetime import timedelta

from backend.interview import reviews
from backend.interview.profile import history, snapshot, sync_session
from backend.models import InterviewSession, ProfileVersion
from tests.interview.test_interview_reviews import ended, grouped_model, review_db
from tests.interview.test_interviews import interview_db


def test_partial_review_and_retry_are_projected_once(review_db, monkeypatch):
    sid = ended(grouped=True)
    with review_db() as db:
        review = db.get(InterviewSession, sid).review
        first = review['input']['main_question_groups'][0]['main_question_id']
        assert snapshot(db) == []
    grouped_model(monkeypatch, failure=first)
    reviews.process_review(sid)
    with review_db() as db:
        item, = snapshot(db)
        assert item['main_question_id'] != first
        assert item['resolved_points'] and item['evidence']
        assert item['strengths'] == item['weaknesses'] == []
    grouped_model(monkeypatch)
    reviews.retry_review(sid)
    reviews.process_review(sid)
    with review_db() as db:
        items = snapshot(db)
        assert len(items) == 2  # Identical objectives without stable references stay separate.
        assert all(len(item['history']) == 1 for item in items)
        assert snapshot(db) == items


def test_cross_session_observations_follow_frozen_ids_and_answer_sources(review_db, monkeypatch):
    sid = ended(grouped=True)
    grouped_model(monkeypatch)
    reviews.process_review(sid)
    with review_db.begin() as db:
        session = db.get(InterviewSession, sid)
        original = copy.deepcopy(session.review)
        data = original['input']
        question = data['context']['examination']['questions'][0]
        gid = question['id']
        data['plan']['questions'] = [{'content': question['question'], 'dimension': question['dimension_id'],
                                     'knowledge_ids': ['cache', 'ttl']}]
        original['main_questions'] = {gid: original['main_questions'][gid]}
        session.review = original
        recent = copy.deepcopy(original)
        recent['input']['context']['examination']['questions'][0].update(
            objective='新目标', dimension_id='不同维度', knowledge_ids=['ttl', 'cache'])
        result = recent['main_questions'][gid]['result']
        result.update(review='已说明过期策略', strengths=result['evidence'],
                      weaknesses=[{'summary': '无依据', 'source_message_ids': ['unknown']}],
                      pending_points=result['evidence'])
        later = session.ended_at + timedelta(days=1)
        recent['input']['context']['ended_at'] = later.isoformat()
        new = InterviewSession(id='later', request_id='new', resume_id=1, status='ended',
                                ended_at=later, review_status='complete', review=recent)
        db.add(new)
        sync_session(db, new)
        sync_session(db, session)  # Late older interview cannot displace the recent one.
    with review_db.begin() as db:
        item, = snapshot(db)
        assert item['knowledge_ids'] == ['cache', 'ttl']
        assert item['summary'] == '已说明过期策略' and item['name'] == '新目标'
        assert [row['session_id'] for row in item['history']] == ['later', sid]
        assert item['strengths'] and item['pending_points'] and not item['weaknesses']
        assert [row['status'] for row in item['history']] == ['active', 'superseded']
        new = db.get(InterviewSession, 'later')
        new.review = {**recent, 'eligibility_recheck': True}
        sync_session(db, new)
    with review_db() as db:
        previous, = snapshot(db)
        assert previous['id'] == item['id'] and previous['session_id'] == sid
        assert [row['status'] for row in history(db, item['id'])] == ['invalid', 'active']


def test_new_reviews_collect_only_grounded_strengths(review_db, monkeypatch):
    import json

    from backend.llm.transport import ChatResponse

    sid = ended(grouped=True)
    grouped_model(monkeypatch)
    model = reviews.complete

    def with_points(config, request):
        response = model(config, request)
        value = json.loads(response.content)
        if 'main_question_id' not in value:
            assert 'strengths' not in request.messages[0]['content']
            return response
        assert 'strengths' in request.messages[0]['content']
        value['strengths'] = value['evidence']
        if len(request.messages) == 2:
            value['weaknesses'] = [{'summary': '虚构来源', 'source_message_ids': ['invalid']}]
        else:
            assert 'weaknesses' in request.messages[-1]['content']
            value['weaknesses'] = []
        return ChatResponse({'content': json.dumps(value)}, 'stop', {}, 'model', None)

    monkeypatch.setattr(reviews, 'complete', with_points)
    reviews.process_review(sid)
    with review_db() as db:
        items = snapshot(db)
        assert len(items) == 2
        assert all(item['strengths'] == item['evidence'] and not item['weaknesses'] for item in items)
        assert 'strengths' not in json.dumps(reviews.public_review(db.get(InterviewSession, sid).review))


def test_existing_grouped_review_keeps_original_request(review_db, monkeypatch):
    sid = ended(grouped=True)
    with review_db.begin() as db:
        session = db.get(InterviewSession, sid)
        session.review = {k: v for k, v in session.review.items() if k != 'profile_instruction'}
    grouped_model(monkeypatch)
    original = reviews.complete

    def old_request(config, request):
        assert 'strengths' not in request.messages[0]['content']
        return original(config, request)

    monkeypatch.setattr(reviews, 'complete', old_request)
    reviews.process_review(sid)
    with review_db() as db:
        assert db.get(InterviewSession, sid).review_status == 'complete'
        assert len(snapshot(db)) == 2


def test_v11_profile_backfill_is_idempotent(review_db, monkeypatch):
    from backend import db as database

    sid = ended(grouped=True)
    grouped_model(monkeypatch)
    reviews.process_review(sid)
    engine = review_db.kw['bind']
    ProfileVersion.__table__.drop(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql('PRAGMA user_version=11')
    monkeypatch.setattr(database, 'engine', engine)
    database.init_db()
    with review_db() as db:
        before = history(db)
        assert len(before) == 2
        assert all(row['session_id'] == sid and row['status'] == 'active' for row in before)
    database.init_db()
    with review_db() as db:
        assert history(db) == before


def test_correction_recheck_and_rollback_keep_audit_trail(review_db, monkeypatch):
    import pytest

    sid = ended(grouped=True)
    grouped_model(monkeypatch)
    reviews.process_review(sid)
    with review_db() as db:
        first = snapshot(db)[0]
    key, gid = first['id'], first['main_question_id']

    def correct(review):
        review['main_questions'][gid]['result']['review'] = '修正后的点评'

    reviews.update_grouped_review(sid, correct)
    reviews.update_grouped_review(sid, correct)
    with review_db() as db:
        current, old = history(db, key)
        assert (current['status'], old['status']) == ('active', 'superseded')
        assert current['version_id'] != first['version_id'] == old['version_id']
        assert old['summary'] == first['summary']
        assert old['updateTime'] >= old['createTime'] == first['createTime']

    def fail_sync(db, item):
        sync_session(db, item)
        raise RuntimeError('rollback')

    with monkeypatch.context() as patch:
        patch.setattr(reviews, 'sync_session', fail_sync)
        with pytest.raises(RuntimeError, match='rollback'):
            reviews.update_grouped_review(sid, lambda review: review.update(eligibility_conflict=True))
    with review_db() as db:
        assert not db.get(InterviewSession, sid).review.get('eligibility_conflict')
        assert history(db, key) == [current, old]

    def conflict(review):
        review['eligibility_conflict'] = True
        review['tasks']['assessment']['status'] = 'failed'

    reviews.update_grouped_review(sid, conflict)
    reviews.retry_review(sid)
    with review_db() as db:
        assert snapshot(db) == []
        assert all(row['status'] == 'invalid' for row in history(db, key))
    reviews.process_review(sid)
    with review_db() as db:
        assert [row['status'] for row in history(db, key)] == ['active', 'invalid', 'invalid']
