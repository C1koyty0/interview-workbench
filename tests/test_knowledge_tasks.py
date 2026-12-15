import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

from backend.knowledge.tasks import Tasks
from backend.knowledge.analysis import analyze, current
from backend.llm.transport import LLMConfig, ChatResponse

CONFIG = LLMConfig('https://example.test', 'secret', 'fake', timeout=1)
ROW = dict(id='m1', name='test', domain='test', content='Evidence supports this claim.')


def output(*_):
    return ChatResponse({'content': json.dumps({'claims': [{'conclusion': 'claim', 'quote': 'Evidence'}]})}, 'stop', {}, 'actual', None)


def test_legacy_check_request_write_race(tmp_path):
    path = tmp_path/'old.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE cache(k TEXT PRIMARY KEY)')
    barrier = Barrier(2)
    calls = []
    def old(_):
        with sqlite3.connect(path) as db:
            if db.execute("SELECT 1 FROM cache WHERE k='same'").fetchone():
                return
            barrier.wait()
            calls.append('paid')
            with db:
                db.execute("INSERT OR IGNORE INTO cache VALUES('same')")
            return 'success'
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(old, range(2))) == ['success', 'success']
    assert len(calls) == 2
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM cache').fetchone()[0] == 1


def test_lease_recovery_and_late_outcomes(tmp_path):
    tasks = Tasks(tmp_path/'k.db')
    key = ('m', 'i', 'extract', 'v')
    _, first = tasks.claim(key, 10, now=0)
    assert tasks.claim(key, 10, now=9)[0] == 'skipped'
    _, second = tasks.claim(key, 10, now=11)
    assert not tasks.finish(key, first, result={'old': 1}, now=12)
    assert not tasks.finish(key, first, error='late', now=12)
    assert tasks.finish(key, second, result={'new': 1}, now=12)
    assert tasks.claim(key, 10, now=13) == ('cached', {'new': 1})


def test_request_releases_lock_and_cached_zero_calls(tmp_path):
    path = tmp_path/'k.db'
    entered, release = Event(), Event()
    def blocked(*args):
        entered.set()
        assert release.wait(10)
        return output()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(analyze, path, CONFIG, [ROW], complete=blocked)
        assert entered.wait(10)
        other = Tasks(path)
        assert other.claim(('other','i','extract','v'), 10)[0] == 'claimed'
        assert analyze(path, CONFIG, [ROW], complete=output)['skipped'] == 1
        release.set()
        assert future.result()['committed'] == 1
    assert analyze(path, CONFIG, [ROW], complete=lambda *_: 1/0)['cached'] == 1
    assert current(path, CONFIG, [ROW])[0]['claims'][0]['id']
    assert current(path, CONFIG, [{**ROW, 'content': 'changed'}]) == []
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT usage FROM knowledge_attempts WHERE material='m1'").fetchone()[0] is None


def test_failed_retry_and_atomic_result(tmp_path):
    path = tmp_path/'k.db'
    def invalid(*_):
        raise ValueError('bad')
    assert analyze(path, CONFIG, [ROW], complete=invalid)['failed'] == 1
    assert analyze(path, CONFIG, [ROW], complete=output)['committed'] == 1
    tasks = Tasks(path)
    key = ('x','i','extract','v')
    _, token = tasks.claim(key, 100)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER reject_attempt BEFORE UPDATE ON knowledge_attempts BEGIN SELECT RAISE(ABORT,'rollback'); END")
    try:
        tasks.finish(key, token, result={})
    except sqlite3.IntegrityError:
        pass
    else:
        assert False
    assert tasks.history(key) is None


def _process_claim(path, barrier, queue):
    tasks = Tasks(path)
    barrier.wait()
    queue.put(tasks.claim(('m','i','extract','v'), 30)[0])


def test_process_competition(tmp_path):
    import multiprocessing
    ctx = multiprocessing.get_context('spawn')
    path = str(tmp_path/'k.db')
    Tasks(path)
    barrier, queue = ctx.Barrier(2), ctx.Queue()
    workers = [ctx.Process(target=_process_claim, args=(path, barrier, queue)) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(20)
        assert worker.exitcode == 0
    assert sorted([queue.get(timeout=2), queue.get(timeout=2)]) == ['claimed', 'skipped']


def test_invalid_outputs_and_contract_invalidation(tmp_path):
    from dataclasses import replace
    path = tmp_path/'k.db'
    payloads = [None, '', '{', json.dumps({'claims': []}),
                json.dumps({'claims': [{'conclusion':'x','quote':'missing'}]}),
                json.dumps({'claims': [{'conclusion':'x','quote':'Evidence'}, {'conclusion':' x ','quote':'Evidence'}]})]
    for content in payloads:
        response = ChatResponse({'content': content}, 'stop', {}, 'actual', None)
        assert analyze(path, CONFIG, [ROW], complete=lambda *_: response)['failed'] == 1
    for reason, message in [('length', {'content': output().content}), ('stop', {'content': output().content, 'refusal': 'refused'})]:
        response = ChatResponse(message, reason, {}, 'actual', None)
        assert analyze(path, CONFIG, [ROW], complete=lambda *_: response)['failed'] == 1
    assert analyze(path, CONFIG, [ROW], complete=output)['committed'] == 1
    assert current(path, replace(CONFIG, model='different'), [ROW]) == []
    assert current(path, CONFIG, [{**ROW, 'page_start': 2}]) == []
    tasks = Tasks(path)
    key = ('audit','i','extract','v')
    _, token = tasks.claim(key, 100)
    assert tasks.finish(key, token, result={'ok': 1})
    assert not tasks.finish(key, token, error='late')
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT state FROM knowledge_attempts WHERE token=?',(token,)).fetchone()[0] == 'succeeded'


def test_renewal_cannot_revive_expired_owner(tmp_path, monkeypatch):
    from backend.knowledge import tasks as module
    tasks = Tasks(tmp_path/'k.db')
    key = ('m','i','extract','v')
    _, token = tasks.claim(key, 10, now=100)
    monkeypatch.setattr(module.time, 'time', lambda: 105)
    assert tasks.renew(key, token, 10)
    assert tasks.claim(key, 10, now=111)[0] == 'skipped'
    monkeypatch.setattr(module.time, 'time', lambda: 116)
    assert not tasks.renew(key, token, 10)
    _, new = tasks.claim(key, 10)
    assert not tasks.renew(key, token, 10)
    assert tasks.finish(key, new, result={'new': True})
