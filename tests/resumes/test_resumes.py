"""验证简历上传、版本复用和分析任务。"""

import hashlib
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend import api, db as database, resumes
from backend.db import Base
from backend.document_parser import DocumentParseError
from backend.models import ResumeVersion


CONTENT = '# 技术简历\n负责订单服务架构设计，使用 Redis 缓存与 Kafka 消息队列，将接口延迟降低 30%。'
ANALYSIS = {
    'summary': '有订单服务与性能优化经验，需要核实个人贡献和指标。',
    'points': [{
        'title': '性能优化与个人贡献', 'evidence': '将接口延迟降低 30%',
        'reason': '需要核实测量方法、优化措施及个人职责。', 'priority': 'high',
        'directions': ['说明优化前后的测试负载与延迟分位数', '解释缓存一致性方案和权衡'],
    }],
}


OPTIMIZATION = {'summary': '建议明确个人贡献和测试口径。', 'improvements': [{
    'title': '补充指标验证方式', 'issue': '延迟下降缺少测量口径。',
    'suggestion': '补充相同负载下的延迟分位数。',
    'example': '将接口延迟降低 30%，测试条件为【待补充：负载和分位数】。',
}]}


def model_result(system, *_args, **_kwargs):
    return OPTIMIZATION if system == resumes.OPTIMIZATION_SYSTEM else ANALYSIS


@pytest.fixture
def resume_sessions(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'resumes.db'}", connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(resumes, 'SessionLocal', sessions)
    monkeypatch.setattr(api, 'SessionLocal', sessions)
    monkeypatch.setattr(resumes.settings, 'openai_api_key', 'test-only')
    monkeypatch.setattr(resumes, 'chat_json', model_result)
    yield sessions
    engine.dispose()


def upload(client, content=CONTENT, filename='resume.md'):
    return client.post('/api/resumes/upload', files={'file': (filename, content.encode('utf-8'))})


def test_upload_analyzes_persists_and_reuses_processed_content(resume_sessions, monkeypatch):
    calls = []
    monkeypatch.setattr(resumes, 'chat_json', lambda *args, **kwargs: calls.append((args, kwargs)) or model_result(*args, **kwargs))
    client = TestClient(api.app)
    response = upload(client)
    assert response.status_code == 202
    item = response.json()['resume']
    assert item['status'] == 'queued'
    assert item['content_hash'] == hashlib.sha256(CONTENT.encode()).hexdigest()
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'complete'
    assert result['analysis'] == {**ANALYSIS, 'optimization': OPTIMIZATION}
    assert result['completed_at']
    assert result['model']
    assert result['analysis_schema_version'] == 2
    assert CONTENT in calls[0][0][1]
    again = upload(client, CONTENT.replace('\n', '\r\n') + '\n\n', 'renamed.md').json()
    assert again['reused'] is True
    assert again['resume']['id'] == item['id']
    assert len(calls) == 2
    assert len(client.get('/api/resumes').json()) == 1
    assert 'content' not in client.get('/api/resumes').json()[0]
    assert client.post(f"/api/resumes/{item['id']}/retry").status_code == 409


def test_changed_content_retains_previous_analysis(resume_sessions):
    client = TestClient(api.app)
    first = upload(client).json()['resume']
    second = upload(client, CONTENT + '\n新增：负责告警系统建设。').json()['resume']
    assert first['id'] != second['id']
    assert first['content_hash'] != second['content_hash']
    assert len(client.get('/api/resumes').json()) == 2
    assert client.get(f"/api/resumes/{first['id']}").json()['analysis'] == {**ANALYSIS, 'optimization': OPTIMIZATION}


def test_html_is_text_only_and_never_executes_or_fetches_resources(resume_sessions):
    client = TestClient(api.app)
    html = '<html><head><title>private title</title><style>secret style</style></head><body><h1>技术简历</h1><p>负责订单服务架构设计，将接口延迟降低 30%。</p><script>fetch("https://example.com")</script><template>secret template</template></body></html>'
    item = upload(client, html, 'resume.html').json()['resume']
    assert '技术简历' in item['content']
    assert 'private title' not in item['content']
    assert 'secret' not in item['content']
    assert 'fetch' not in item['content']
    assert '<' not in item['content']
    assert client.get(f"/api/resumes/{item['id']}").json()['status'] == 'complete'


@pytest.mark.parametrize('name, content', [
    ('resume.exe', b'unsupported'), ('resume.md', b''), ('resume.md', b'short'),
    ('resume.md', b'\xff' * 50), ('resume.pdf', b'invalid PDF'),
])
def test_invalid_files_never_create_records(resume_sessions, name, content):
    response = TestClient(api.app).post('/api/resumes/upload', files={'file': (name, content)})
    assert response.status_code == 422
    with resume_sessions() as db:
        assert list(db.scalars(select(ResumeVersion))) == []


def test_size_and_text_limits(resume_sessions, monkeypatch):
    client = TestClient(api.app)
    monkeypatch.setattr(resumes, 'MAX_RESUME_BYTES', 10)
    assert upload(client).status_code == 413
    monkeypatch.setattr(resumes, 'MAX_RESUME_BYTES', 1000000)
    assert upload(client, 'a' * 60001).status_code == 422


def test_pdf_extraction_and_scanned_pdf_rejection():
    from io import BytesIO
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(b'BT /F1 12 Tf 50 700 Td (Backend engineer with Redis and Kafka experience.) Tj ET')
    page[NameObject('/Contents')] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    assert 'Redis and Kafka' in resumes.parse_resume('resume.pdf', output.getvalue())
    blank = PdfWriter()
    blank.add_blank_page(width=600, height=800)
    output = BytesIO()
    blank.write(output)
    with pytest.raises(DocumentParseError, match='OCR'):
        resumes.parse_resume('scanned.pdf', output.getvalue())


@pytest.mark.parametrize('outcome, reason', [
    ({'summary': 'missing points'}, '校验失败'),
    ({**ANALYSIS, 'points': [{**ANALYSIS['points'][0], 'evidence': '不存在的项目与经历'}]}, '校验失败'),
    ({**ANALYSIS, 'points': [{**ANALYSIS['points'][0], 'priority': 'urgent'}]}, '校验失败'),
    ({**ANALYSIS, 'points': [{**ANALYSIS['points'][0], 'directions': [' ']}]}, '校验失败'),
    (RuntimeError('secret resume content or credential'), '分析失败'),
    (httpx.ReadTimeout('secret'), '请求超时'),
    (httpx.ConnectError('secret'), '无法连接'),
    (httpx.HTTPStatusError('secret', request=httpx.Request('POST', 'https://example.com'), response=httpx.Response(429)), '请求受限'),
])
def test_failure_is_safe_and_retry_reuses_saved_text(resume_sessions, monkeypatch, outcome, reason):
    def fail(*_args, **_kwargs):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(resumes, 'chat_json', fail)
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'failed'
    assert reason in result['error']
    assert 'secret' not in result['error']
    assert not result['analysis'].get('points')
    assert result['content'] == CONTENT
    monkeypatch.setattr(resumes, 'chat_json', model_result)
    assert upload(client).json()['reused'] is True
    response = client.post(f"/api/resumes/{item['id']}/retry")
    assert response.status_code == 202
    assert client.get(f"/api/resumes/{item['id']}").json()['status'] == 'complete'
    assert len(client.get('/api/resumes').json()) == 1


def test_unconfigured_model_preserves_resume(resume_sessions, monkeypatch):
    monkeypatch.setattr(resumes.settings, 'openai_api_key', '')
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'failed'
    assert '设置页' in result['error']
    assert result['content'] == CONTENT


def test_concurrent_uploads_and_duplicate_worker_do_not_repeat_model_call(resume_sessions, monkeypatch):
    pending = []
    worker = resumes.process_resume
    monkeypatch.setattr(resumes, 'process_resume', lambda resume_id: pending.append(resume_id))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda n: upload(TestClient(api.app), filename=f'{n}.md').json(), range(2)))
    assert sorted(item['reused'] for item in results) == [False, True]
    assert results[0]['resume']['id'] == results[1]['resume']['id']
    assert len(pending) == 1
    calls = []
    monkeypatch.setattr(resumes, 'chat_json', lambda *args, **kwargs: calls.append(1) or model_result(*args, **kwargs))
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(worker, [pending[0], pending[0]]))
    assert calls == [1, 1]


def test_restart_recovers_interrupted_resume_analysis(resume_sessions, monkeypatch):
    with resume_sessions.begin() as db:
        db.add_all([ResumeVersion(filename='resume.md', content=CONTENT, content_hash=status, status=status) for status in ['queued', 'running']])
    monkeypatch.setattr(api, 'init_db', lambda: None)
    monkeypatch.setattr(api, 'load_credential', lambda: None)
    with TestClient(api.app) as client:
        rows = client.get('/api/resumes').json()
        assert all(item['status'] == 'failed' and '服务中断' in item['error'] for item in rows)
        assert all(item['completed_at'] for item in rows)


def test_schema_v4_adds_resume_table_and_preserves_existing_records(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'migration.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE old_data (id INTEGER PRIMARY KEY, value TEXT)')
        connection.exec_driver_sql("INSERT INTO old_data (value) VALUES ('keep me')")
        connection.exec_driver_sql('PRAGMA user_version=4')
    monkeypatch.setattr(database, 'engine', engine)
    database.init_db()
    database.init_db()
    with engine.connect() as connection:
        assert connection.exec_driver_sql('PRAGMA user_version').scalar_one() == 12
        assert connection.exec_driver_sql('SELECT value FROM old_data').scalar_one() == 'keep me'
        assert connection.exec_driver_sql('SELECT count(*) FROM resume_versions').scalar_one() == 0
    engine.dispose()


def test_missing_resume_returns_404(resume_sessions):
    client = TestClient(api.app)
    assert client.get('/api/resumes/999').status_code == 404
    assert client.post('/api/resumes/999/retry').status_code == 404


def test_deep_dive_and_optimization_requests_run_concurrently(resume_sessions, monkeypatch):
    from threading import Barrier

    barrier = Barrier(2)
    calls = []

    def generate(system, *args, **kwargs):
        calls.append(system)
        barrier.wait(timeout=5)
        return model_result(system, *args, **kwargs)

    monkeypatch.setattr(resumes, 'chat_json', generate)
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'complete'
    assert set(calls) == {resumes.RESUME_SYSTEM, resumes.OPTIMIZATION_SYSTEM}
    assert result['analysis']['optimization'] == OPTIMIZATION


@pytest.mark.parametrize('failed_system', ['deep_dive', 'optimization'])
def test_retry_only_requests_failed_branch(resume_sessions, monkeypatch, failed_system):
    calls = []
    failing_prompt = resumes.RESUME_SYSTEM if failed_system == 'deep_dive' else resumes.OPTIMIZATION_SYSTEM

    def generate(system, *args, **kwargs):
        calls.append(system)
        if system == failing_prompt:
            raise httpx.ReadTimeout('timeout')
        return model_result(system, *args, **kwargs)

    monkeypatch.setattr(resumes, 'chat_json', generate)
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'failed'
    assert result['analysis'].get('optimization' if failed_system == 'deep_dive' else 'points')
    assert result['analysis'][failed_system + '_error']
    calls.clear()
    monkeypatch.setattr(resumes, 'chat_json', lambda system, *args, **kwargs: calls.append(system) or model_result(system, *args, **kwargs))
    assert client.post(f"/api/resumes/{item['id']}/retry").status_code == 202
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'complete'
    assert result['analysis'] == {**ANALYSIS, 'optimization': OPTIMIZATION}
    assert calls == [failing_prompt]


def test_existing_successful_analysis_can_add_optimization_without_repeating_deep_dive(resume_sessions, monkeypatch):
    with resume_sessions.begin() as db:
        item = ResumeVersion(filename='old.md', content=CONTENT, content_hash='old', status='complete', analysis=ANALYSIS)
        db.add(item)
        db.flush()
        resume_id = item.id
    calls = []
    monkeypatch.setattr(resumes, 'chat_json', lambda system, *args, **kwargs: calls.append(system) or model_result(system, *args, **kwargs))
    client = TestClient(api.app)
    assert client.post(f'/api/resumes/{resume_id}/retry').status_code == 202
    result = client.get(f'/api/resumes/{resume_id}').json()
    assert result['analysis'] == {**ANALYSIS, 'optimization': OPTIMIZATION}
    assert calls == [resumes.OPTIMIZATION_SYSTEM]


def test_invalid_optimization_preserves_deep_dive(resume_sessions, monkeypatch):
    monkeypatch.setattr(resumes, 'chat_json', lambda system, *_args, **_kwargs: {'summary': '缺少优化项'} if system == resumes.OPTIMIZATION_SYSTEM else ANALYSIS)
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'failed'
    assert result['analysis']['points'] == ANALYSIS['points']
    assert '优化建议' in result['error']
    assert '校验失败' in result['analysis']['optimization_error']


def test_failed_resume_branch_retries_frozen_template_after_release_changes(resume_sessions, monkeypatch):
    from backend.prompts.loader import freeze_bundle
    original = freeze_bundle
    calls = []
    def fail_optimization(system, *args, **kwargs):
        calls.append(kwargs['prompt_bundle'])
        if system == resumes.OPTIMIZATION_SYSTEM:
            raise RuntimeError('model failure')
        return ANALYSIS
    monkeypatch.setattr(resumes, 'chat_json', fail_optimization)
    item, _ = resumes.reserve_resume('test.md', CONTENT)
    resumes.process_resume(item['id'])
    with resume_sessions.begin() as db:
        row = db.get(ResumeVersion, item['id'])
        frozen = row.prompt_snapshots['optimization']
        assert row.status == 'failed' and row.analysis['points']
        row.status = 'queued'
    monkeypatch.setattr(resumes, 'freeze_bundle', lambda *_: (_ for _ in ()).throw(AssertionError('must not reload')))
    def success(system, *args, **kwargs):
        assert kwargs['prompt_bundle'] == frozen
        return OPTIMIZATION
    monkeypatch.setattr(resumes, 'chat_json', success)
    resumes.process_resume(item['id'])
    with resume_sessions() as db:
        row = db.get(ResumeVersion, item['id'])
        assert row.status == 'complete'
        assert row.prompt_snapshots['optimization'] == frozen
        assert row.analysis['points'] == ANALYSIS['points']


def test_no_content_issues_is_valid_and_detail_api_exposes_empty_evaluation(resume_sessions, monkeypatch):
    optimization = {'summary': '文本清晰，暂无有依据且值得修改的内容问题。', 'improvements': []}
    calls = []
    def analyze(system, *_args, **_kwargs):
        calls.append(system)
        return optimization if system == resumes.OPTIMIZATION_SYSTEM else ANALYSIS
    monkeypatch.setattr(resumes, 'chat_json', analyze)
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    detail = client.get(f"/api/resumes/{item['id']}").json()
    assert detail['status'] == 'complete'
    assert detail['analysis']['optimization'] == optimization
    assert detail['analysis']['points'] == ANALYSIS['points']
    assert 'analysis' not in client.get('/api/resumes').json()[0]
    assert client.post(f"/api/resumes/{item['id']}/retry").status_code == 409
    assert len(calls) == 2


def test_successful_empty_optimization_is_kept_when_deep_dive_retries(resume_sessions, monkeypatch):
    optimization = {'summary': '暂无明确内容问题。', 'improvements': []}
    def first(system, *_args, **_kwargs):
        if system == resumes.RESUME_SYSTEM:
            raise ValueError('invalid evidence')
        return optimization
    monkeypatch.setattr(resumes, 'chat_json', first)
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    calls = []
    monkeypatch.setattr(resumes, 'chat_json', lambda system, *args, **kwargs: calls.append(system) or ANALYSIS)
    assert client.post(f"/api/resumes/{item['id']}/retry").status_code == 202
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'complete'
    assert result['analysis']['optimization'] == optimization
    assert calls == [resumes.RESUME_SYSTEM]


def test_manual_reanalysis_overwrites_same_hash_and_loads_latest_prompts(resume_sessions, monkeypatch):
    import copy
    from backend.prompts.loader import freeze_bundle
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    with resume_sessions() as db:
        previous = copy.deepcopy(db.get(ResumeVersion, item['id']).prompt_snapshots)
    latest_analysis = {**ANALYSIS, 'summary': '新版深挖评价'}
    latest_optimization = {'summary': '新版内容评价', 'improvements': []}
    loads, calls = [], []
    def latest(name):
        loads.append(name)
        bundle = freeze_bundle(name)
        bundle['base']['version'] = 'new-published-version'
        return bundle
    def analyze(system, *args, **kwargs):
        bundle = kwargs['prompt_bundle']
        calls.append(bundle)
        assert bundle['base']['version'] == 'new-published-version'
        return latest_optimization if bundle['base']['name'] == 'resume-optimization' else latest_analysis
    monkeypatch.setattr(resumes, 'freeze_bundle', latest)
    monkeypatch.setattr(resumes, 'chat_json', analyze)
    response = client.post(f"/api/resumes/{item['id']}/reanalyze")
    assert response.status_code == 202
    queued = response.json()
    assert queued['id'] == item['id'] and queued['content_hash'] == item['content_hash']
    assert queued['status'] == 'queued' and queued['analysis'] is None
    assert queued['error'] is None and queued['completed_at'] is None and queued['model'] is None
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'complete'
    assert result['analysis'] == {**latest_analysis, 'optimization': latest_optimization}
    assert set(loads) == {'resume-deep-dive', 'resume-optimization'} and len(calls) == 2
    reused = upload(client).json()
    assert reused['reused'] is True and reused['resume']['id'] == item['id']
    with resume_sessions() as db:
        rows = list(db.scalars(select(ResumeVersion)))
        assert len(rows) == 1
        assert rows[0].prompt_snapshots != previous
        assert all(bundle['base']['version'] == 'new-published-version' for bundle in rows[0].prompt_snapshots.values())


def test_manual_reanalysis_concurrent_requests_only_queue_once(resume_sessions):
    from fastapi import BackgroundTasks, HTTPException
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    def queue(_):
        tasks = BackgroundTasks()
        try:
            result = resumes.reanalyze_resume(item['id'], tasks)
            return result['status'], len(tasks.tasks)
        except HTTPException as exc:
            return exc.status_code, len(tasks.tasks)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(queue, range(4)))
    assert results.count(('queued', 1)) == 1
    assert results.count((409, 0)) == 3
    with resume_sessions() as db:
        row = db.get(ResumeVersion, item['id'])
        assert row.analysis is None and row.prompt_snapshots is None
        assert len(list(db.scalars(select(ResumeVersion)))) == 1
    resumes.process_resume(item['id'])
    assert client.get(f"/api/resumes/{item['id']}").json()['status'] == 'complete'


def test_manual_reanalysis_clears_old_results_and_errors_on_failed_branch(resume_sessions, monkeypatch):
    client = TestClient(api.app)
    item = upload(client).json()['resume']
    def analyze(system, *_args, **_kwargs):
        if system == resumes.OPTIMIZATION_SYSTEM:
            raise ValueError('invalid output')
        return {**ANALYSIS, 'summary': '新的深挖结果'}
    monkeypatch.setattr(resumes, 'chat_json', analyze)
    assert client.post(f"/api/resumes/{item['id']}/reanalyze").status_code == 202
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'failed'
    assert result['analysis']['summary'] == '新的深挖结果'
    assert 'optimization' not in result['analysis']
    assert result['analysis']['optimization_error']
    monkeypatch.setattr(resumes, 'chat_json', model_result)
    assert client.post(f"/api/resumes/{item['id']}/reanalyze").status_code == 202
    result = client.get(f"/api/resumes/{item['id']}").json()
    assert result['status'] == 'complete' and result['error'] is None
    assert result['analysis'] == {**ANALYSIS, 'optimization': OPTIMIZATION}


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_manual_reanalysis_rejects_active_tasks_without_changing_them(resume_sessions, status):
    from fastapi import BackgroundTasks, HTTPException
    item, _ = resumes.reserve_resume('resume.md', CONTENT)
    with resume_sessions.begin() as db:
        db.get(ResumeVersion, item['id']).status = status
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as error:
        resumes.reanalyze_resume(item['id'], tasks)
    assert error.value.status_code == 409 and not tasks.tasks
    with resume_sessions() as db:
        assert db.get(ResumeVersion, item['id']).status == status


def test_manual_reanalysis_missing_resume_and_external_origin(resume_sessions):
    client = TestClient(api.app)
    assert client.post('/api/resumes/999/reanalyze').status_code == 404
    assert client.post('/api/resumes/999/reanalyze', headers={'Origin': 'https://external.example'}).status_code == 403
