from types import SimpleNamespace
import pytest
from backend.knowledge import publication


def setup(monkeypatch):
    candidate = {'source': {'id': 's', 'name': 'name', 'domain': 'db', 'content': 'source secret'}, 'claims': [{'id': 'a', 'conclusion': 'safe conclusion', 'quote': 'source'}, {'id': 'b', 'conclusion': 'rejected', 'quote': 'secret'}]}
    monkeypatch.setattr(publication.analysis, 'current', lambda *args: [candidate])
    monkeypatch.setattr(publication.review, 'work_key', lambda c, cfg: (c['source']['id'], 'h', 'review', cfg.model))
    monkeypatch.setattr(publication.TaskHistory, 'history', lambda *args: {'origin': 'model', 'decisions': [{'id': 'a', 'decision': 'accept', 'reason': 'verified', 'issues': []}, {'id': 'b', 'decision': 'reject', 'reason': 'incorrect', 'issues': []}]})
    return candidate


def test_projection_and_human_override(tmp_path, monkeypatch):
    candidate = setup(monkeypatch)
    path = tmp_path / 'audit.db'
    path.touch()
    cfg = SimpleNamespace(model='one')
    assert publication.published(path, cfg, cfg, [])[0]['content'] == 'safe conclusion'
    publication.decide(path, cfg, cfg, [], 'a', 'reject', 'wrong', actor='reviewer')
    assert publication.published(path, cfg, SimpleNamespace(model='two'), []) == []
    publication.decide(path, cfg, cfg, [], 'b', 'accept', 'verified', actor='reviewer')
    assert publication.published(path, cfg, cfg, [])[0]['content'] == 'rejected'
    candidate['claims'][1]['quote'] = 'missing'
    assert publication.published(path, cfg, cfg, []) == [{'id': 's', 'name': 'name', 'domain': 'db', 'summary': 'safe conclusion', 'content': 'safe conclusion'}]


def test_manual_validation(tmp_path, monkeypatch):
    setup(monkeypatch)
    cfg = SimpleNamespace(model='one')
    for claim, decision, reason, actor in [('gone', 'accept', 'why', 'me'), ('a', 'bad', 'why', 'me'), ('a', 'accept', '', 'me'), ('a', 'accept', 'why', '')]:
        with pytest.raises(ValueError):
            publication.decide(tmp_path / 'audit.db', cfg, cfg, [], claim, decision, reason, actor=actor)


@pytest.mark.parametrize('record', [None, {}, {'origin': 'model', 'decisions': []}, {'origin': 'model', 'decisions': [{'id': 'a', 'decision': 'accept', 'reason': 'ok', 'issues': []}]}])
def test_incomplete_review_blocks_manual_and_projection(tmp_path, monkeypatch, record):
    setup(monkeypatch)
    monkeypatch.setattr(publication.TaskHistory, 'history', lambda *args: record)
    cfg = SimpleNamespace(model='one')
    path = tmp_path / 'audit.db'
    path.touch()
    assert publication.published(path, cfg, cfg, []) == []
    with pytest.raises(ValueError, match='complete review'):
        publication.decide(path, cfg, cfg, [], 'a', 'accept', 'why', actor='me')


def test_issues_block_manual_accept_and_history(tmp_path, monkeypatch):
    setup(monkeypatch)
    record = {'origin': 'model', 'decisions': [{'id': 'a', 'decision': 'accept', 'reason': 'ok', 'issues': ['scope']}, {'id': 'b', 'decision': 'uncertain', 'reason': 'check', 'issues': []}]}
    monkeypatch.setattr(publication.TaskHistory, 'history', lambda *args: record)
    cfg = SimpleNamespace(model='one')
    path = tmp_path / 'audit.db'
    path.touch()
    with pytest.raises(ValueError, match='unresolved'):
        publication.decide(path, cfg, cfg, [], 'a', 'accept', 'why', actor='me')
    publication.decide(path, cfg, cfg, [], 'b', 'accept', 'checked', actor='me')
    assert publication.published(path, cfg, cfg, [])[0]['content'] == 'rejected'
    audit = publication.history(path, 'b')
    assert audit[0]['actor'] == 'me' and audit[0]['review_context'] and audit[0]['created']
    monkeypatch.setattr(publication.TaskHistory, 'history', lambda *args: None)
    assert publication.published(path, cfg, cfg, []) == []


def test_planner_list_and_read_receive_only_published_fields(tmp_path, monkeypatch):
    from backend.interview.planner_tools import Materials, Search, Read, list_materials, _read
    setup(monkeypatch)
    cfg = SimpleNamespace(model='one')
    (tmp_path / 'audit.db').touch()
    rows = publication.published(tmp_path / 'audit.db', cfg, cfg, [])
    # Feed the projection into a synthetic Planner snapshot without production wiring.
    materials = Materials(catalog={'knowledge': [{k: row[k] for k in ('id', 'name', 'domain', 'summary')} for row in rows], 'profile': []}, records={'k1': rows[0]})
    listed = list_materials(Search(kind='knowledge'), materials)
    detail = _read(Read(refs=['k1']), materials)
    assert listed['items'] == [{'id': 's', 'name': 'name', 'domain': 'db', 'summary': 'safe conclusion'}]
    assert detail == {'k1': {'name': 'name', 'domain': 'db', 'summary': 'safe conclusion', 'content': 'safe conclusion'}}
    assert 'secret' not in str(listed) + str(detail)
    assert 'rejected' not in str(listed) + str(detail)


def test_history_survives_contract_change_and_missing_current(tmp_path, monkeypatch):
    setup(monkeypatch)
    cfg = SimpleNamespace(model='one')
    path = tmp_path / 'audit.db'
    path.touch()
    publication.decide(path, cfg, cfg, [], 'a', 'reject', 'checked', actor='human')
    audit = publication.history(path)
    assert publication.published(path, cfg, SimpleNamespace(model='two'), []) == []
    monkeypatch.setattr(publication.analysis, 'current', lambda *args: [])
    assert publication.published(path, cfg, cfg, []) == []
    assert publication.history(path) == audit


def test_corrupt_review_does_not_hide_other_materials(tmp_path, monkeypatch):
    import copy
    import json
    first = setup(monkeypatch)
    second = copy.deepcopy(first)
    second['source']['id'] = 'other'
    monkeypatch.setattr(publication.analysis, 'current', lambda *args: [first, second])
    record = {'origin': 'model', 'decisions': [{'id': 'a', 'decision': 'accept', 'reason': 'ok', 'issues': []}, {'id': 'b', 'decision': 'reject', 'reason': 'wrong', 'issues': []}]}
    def history(self, key):
        if key[0] == 's':
            raise json.JSONDecodeError('bad', '{', 0)
        return record
    monkeypatch.setattr(publication.TaskHistory, 'history', history)
    cfg = SimpleNamespace(model='one')
    (tmp_path / 'audit.db').touch()
    assert [row['id'] for row in publication.published(tmp_path / 'audit.db', cfg, cfg, [])] == ['other']
