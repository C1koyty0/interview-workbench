"""验证提示词版本选择、契约校验和本地回退。"""

import pytest
from pydantic import ValidationError

from backend.config import Settings
from backend.prompts.contracts import PromptError, PromptSnapshot


def snapshot(**changes):
    return PromptSnapshot.model_validate({
        'name': 'example', 'supplier': 'phoenix', 'prompt_id': 'example', 'version': 'v1',
        'messages': [{'role': 'system', 'content': '中文 JSON {"ok":true} {{body}}'}],
        'variables': ['body'], **changes,
    })


def test_render_is_single_pass_and_does_not_interpret_user_braces():
    value = '{{body}} {"x": "中文"} $HOME'
    prompt = snapshot()
    assert prompt.render({'body': value})[0]['content'].endswith(value)
    assert PromptSnapshot.model_validate_json(prompt.model_dump_json()) == prompt
    assert prompt.content_hash == snapshot(version='v2').content_hash


@pytest.mark.parametrize('values', [{}, {'body': 1}, {'body': 'ok', 'extra': 'x'}])
def test_render_rejects_wrong_variables(values):
    with pytest.raises(PromptError):
        snapshot().render(values)


@pytest.mark.parametrize('changes', [
    {'variables': []}, {'content_hash': 'wrong'},
    {'messages': [{'role': 'tool', 'content': 'x'}]},
    {'messages': [{'role': 'system', 'content': '{{#if body}}x{{/if}}'}]},
])
def test_invalid_templates_are_rejected(changes):
    with pytest.raises(ValidationError):
        snapshot(**changes)


def test_supplier_defaults_and_unknown_configuration():
    assert Settings(_env_file=None).prompt_supplier == 'phoenix'
    with pytest.raises(ValidationError):
        Settings(_env_file=None, prompt_supplier='unknown')

from backend.prompts.loader import PromptLoader, published
from backend.prompts.contracts import PromptUnavailable
from backend.prompts.phoenix import PhoenixPromptSupplier
from backend.prompts.registry import initialize, registry_model, sync_model

REGISTRY_MODEL = {"model_name": "deepseek-flash", "model_provider": "DEEPSEEK"}
import httpx


class Supplier:
    def __init__(self):
        self.error = None
        self.prompt = published('resume-deep-dive').model_copy(update={'version': 'remote-v1', 'source': 'remote'})

    def fetch(self, name, *, tag, version=None):
        if self.error:
            raise self.error
        return self.prompt.model_copy(update={'selector': 'version:' + version if version else tag})


def test_frozen_snapshot_cache_exact_version_and_namespace_isolation(tmp_path):
    supplier = Supplier()
    loader = PromptLoader(supplier, 'phoenix:instance-a', tmp_path)
    first = loader.load('resume-deep-dive')
    supplier.prompt = supplier.prompt.model_copy(update={'version': 'remote-v2'})
    assert loader.load('resume-deep-dive').version == 'remote-v2'
    assert first.version == 'remote-v1'
    supplier.error = PromptUnavailable('offline')
    assert loader.load('resume-deep-dive', version='remote-v1').version == 'remote-v1'
    assert loader.load('resume-deep-dive').source == 'cache'
    assert PromptLoader(supplier, 'phoenix:instance-b', tmp_path).load('resume-deep-dive').source == 'builtin'
    with pytest.raises(PromptUnavailable):
        loader.load('resume-deep-dive', version='absent')
    for path in tmp_path.glob('*.json'):
        path.write_text('broken')
    assert loader.load('resume-deep-dive').source == 'builtin'

@pytest.mark.parametrize('category', ['not_found', 'authentication', 'invalid_template'])
def test_publication_errors_never_use_fallback(tmp_path, category):
    supplier = Supplier()
    loader = PromptLoader(supplier, 'a', tmp_path)
    loader.load('resume-deep-dive')
    supplier.error = PromptError(category)
    with pytest.raises(PromptError, match=category):
        loader.load('resume-deep-dive')


def test_contract_rejected_before_cache_and_no_candidate_builtin(tmp_path):
    supplier = Supplier()
    supplier.prompt = supplier.prompt.model_copy(update={'variables': ('wrong',)})
    with pytest.raises(PromptError, match='template_contract'):
        PromptLoader(supplier, 'a', tmp_path).load('resume-deep-dive')
    assert not list(tmp_path.glob('*.json'))
    supplier.error = PromptUnavailable('offline')
    with pytest.raises(PromptUnavailable):
        PromptLoader(supplier, 'a', tmp_path, 'candidate').load('resume-deep-dive')


def test_phoenix_adapter_and_initialization_are_idempotent(monkeypatch):
    supplier = PhoenixPromptSupplier('http://localhost:6006')
    stored = {}
    calls = []
    def request(method, path, **kwargs):
        calls.append((method, path))
        if method == 'GET':
            if not stored:
                raise PromptError('not_found')
            if path.endswith('/versions'):
                return {'data': [stored]}
            return {'data': stored}
        if path == '/prompts':
            stored.update(kwargs['json']['version'], id='version-1')
            return {'data': stored}
    monkeypatch.setattr(supplier, 'request', request)
    assert initialize(supplier, ['resume-deep-dive'], True, model=REGISTRY_MODEL)[0]['published']
    assert initialize(supplier, ['resume-deep-dive'], True, model=REGISTRY_MODEL)[0]['action'] == 'unchanged'
    assert len([c for c in calls if c[0] == 'POST']) == 2
    prompt = supplier.fetch('resume-deep-dive', tag='production')
    assert prompt.render({'body': '{{literal}}'})[1]['content'].endswith('{{literal}}')
    with pytest.raises(PromptError):
        supplier.fetch('resume-deep-dive', tag='production', version='different')


def test_registry_http_errors_are_safe_and_localhost_bypasses_proxy(monkeypatch):
    seen = []
    original = httpx.Client
    def client(**kwargs):
        seen.append(kwargs['trust_env'])
        return original(**kwargs, transport=httpx.MockTransport(lambda request: httpx.Response(403, text='secret')))
    monkeypatch.setattr(httpx, 'Client', client)
    with pytest.raises(PromptError, match='authentication') as error:
        PhoenixPromptSupplier('http://localhost:6006', 'secret').fetch('x', tag='production')
    assert 'secret' not in str(error.value) and seen == [False]


def test_nested_json_literals_and_hash_survive_render():
    prompt = snapshot(messages=[{'role': 'system', 'content': '{"a":{"b":1}} {{body}}'}])
    assert prompt.render({'body': '{{untrusted}}'})[0]['content'] == '{"a":{"b":1}} {{untrusted}}'


def test_all_published_templates_have_valid_contracts():
    from backend.prompts.loader import CATALOG, validate_contract
    import json
    supplier = PhoenixPromptSupplier('http://localhost:6006')
    for name in json.loads(CATALOG.read_text()):
        prompt = published(name)
        validate_contract(prompt, prompt)
        rendered = prompt.render({var: '{"synthetic":{"value":"中文"}}' for var in prompt.variables})
        assert rendered
        payload = supplier.version_payload(prompt, **REGISTRY_MODEL)
        assert payload['invocation_parameters'] == {'type': 'deepseek', 'deepseek': {}}


def test_initialize_handles_phoenix_empty_list_for_missing_prompt(monkeypatch):
    supplier = PhoenixPromptSupplier('http://localhost:6006')
    calls = []
    def request(method, path, **kwargs):
        calls.append((method, path))
        if method == 'GET':
            return {'data': [], 'next_cursor': None}
        if path == '/prompts':
            return {'data': {'id': 'new-version'}}
    monkeypatch.setattr(supplier, 'request', request)
    result = initialize(supplier, ['model-connection-check'], True, model=REGISTRY_MODEL)
    assert result[0]['version'] == 'new-version'
    assert calls[-1] == ('POST', '/prompt_versions/new-version/tags')


def test_schema_v7_upgrade_preserves_existing_content_and_is_repeatable(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from backend import db as database
    from backend.models import ResumeVersion
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    database.Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(ResumeVersion(filename='old.md', content='existing resume', content_hash='old-resume'))
        db.commit()
    tables = ('resume_versions', 'interview_sessions')
    with engine.begin() as connection:
        connection.exec_driver_sql('CREATE TABLE questions (id INTEGER PRIMARY KEY, text TEXT)')
        connection.exec_driver_sql("INSERT INTO questions VALUES (1, 'existing question')")
        for table in tables:
            connection.exec_driver_sql(f'ALTER TABLE {table} DROP COLUMN prompt_snapshots')
        connection.exec_driver_sql('PRAGMA user_version=7')
    monkeypatch.setattr(database, 'engine', engine)
    database.init_db()
    database.init_db()
    with Session(engine) as db:
        assert db.get(ResumeVersion, 1).content == 'existing resume'
    with engine.connect() as connection:
        assert connection.exec_driver_sql('PRAGMA user_version').scalar_one() == 12
        assert connection.exec_driver_sql('SELECT text FROM questions').scalar_one() == 'existing question'
        for table in tables:
            assert 'prompt_snapshots' in {c[1] for c in connection.exec_driver_sql(f'PRAGMA table_info({table})')}
    engine.dispose()


def test_loader_can_accept_another_supplier_without_phoenix_coupling(tmp_path):
    supplier = Supplier()
    supplier.prompt = supplier.prompt.model_copy(update={'supplier': 'other'})
    prompt = PromptLoader(supplier, 'other:instance', tmp_path, supplier_name='other').load('resume-deep-dive')
    assert prompt.supplier == 'other' and prompt.source == 'remote'


def test_registry_model_uses_persisted_settings_and_rejects_missing_model(monkeypatch):
    from backend import db as database
    from backend.config import settings
    from backend.models import AppSetting

    monkeypatch.setattr('backend.prompts.registry.settings', Settings(_env_file=None))
    with pytest.raises(ValueError, match='未明确配置模型'):
        registry_model()
    with database.SessionLocal() as db:
        db.add(AppSetting(key='openai_model', value={'value': 'deepseek-flash'}))
        db.add(AppSetting(key='openai_base_url', value={'value': 'https://api.deepseek.com'}))
        db.commit()
    assert registry_model() == REGISTRY_MODEL
    with database.SessionLocal() as db:
        db.get(AppSetting, 'openai_base_url').value = {'value': 'https://custom.example/v1'}
        db.commit()
    with pytest.raises(ValueError, match='无法确定'):
        registry_model()


def test_model_sync_preserves_production_content_and_history(monkeypatch):
    import copy
    supplier = PhoenixPromptSupplier('http://localhost:6006')
    prompt = published('resume-deep-dive')
    old = supplier.version_payload(prompt, model_name='gpt-4.1-mini', model_provider='OPENAI')
    old.update(id='old-version', created_at='2026-11-26T00:00:00Z', description='keep description')
    old['invocation_parameters']['openai'] = {'temperature': 0.3}
    old['metadata']['custom'] = {'keep': True}
    stored = {'old-version': copy.deepcopy(old)}
    production = ['old-version']
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path))
        if method == 'GET':
            version = production[0] if '/tags/' in path else path.rsplit('/', 1)[-1]
            return {'data': copy.deepcopy(stored[version])}
        if path.endswith('/versions'):
            stored['new-version'] = dict(kwargs['json']['version'], id='new-version')
            return {'data': stored['new-version']}
        production[0] = path.split('/')[-2]

    monkeypatch.setattr(supplier, 'request', request)
    assert sync_model(supplier, [prompt.name], REGISTRY_MODEL)[0]['action'] == 'published'
    new = stored['new-version']
    assert new['model_name'] == 'deepseek-flash'
    assert new['model_provider'] == 'DEEPSEEK'
    for field in ('template', 'metadata', 'description', 'template_format', 'template_type'):
        assert new[field] == old[field]
    assert new['invocation_parameters'] == {'type': 'deepseek', 'deepseek': {'temperature': 0.3}}
    assert stored['old-version'] == old
    assert production == ['new-version']
    assert sync_model(supplier, [prompt.name], REGISTRY_MODEL)[0]['action'] == 'unchanged'
    assert len([call for call in calls if call[0] == 'POST']) == 2


@pytest.fixture
def deployment_registry(monkeypatch, tmp_path):
    import copy
    import json
    from backend.prompts import registry as registry

    catalog = tmp_path / 'catalog.json'
    catalog.write_text(json.dumps({'resume-deep-dive': {}, 'model-connection-check': {}}))
    monkeypatch.setattr(registry, 'CATALOG', catalog)
    monkeypatch.setattr(registry, 'settings', Settings(_env_file=None, openai_model='bootstrap-model'))
    monkeypatch.setattr(registry, 'registry_model', lambda: pytest.fail('bootstrap must not read application model settings'))
    records, tags, writes = {}, {}, []
    supplier = PhoenixPromptSupplier('http://registry.example')

    def request(method, path, **kwargs):
        if method == 'GET':
            if path.endswith('/versions'):
                name = path.split('/')[2]
                if name not in records:
                    raise PromptError('not_found')
                return {'data': [records[name]]}
            name = path.split('/')[2]
            if name not in tags:
                raise PromptError('not_found')
            return {'data': copy.deepcopy(tags[name])}
        writes.append((path, copy.deepcopy(kwargs)))
        if path == '/prompts':
            name = kwargs['json']['prompt']['name']
            value = copy.deepcopy(kwargs['json']['version'])
            value['id'] = 'version-' + name
            records[name] = value
            return {'data': value}
        name = next(name for name, row in records.items() if row['id'] == path.split('/')[2])
        tags[name] = records[name]
        return {}

    monkeypatch.setattr(supplier, 'request', request)
    return registry, supplier, records, tags, writes


def test_bootstrap_seeds_empty_registry_and_preserves_existing_releases(deployment_registry):
    import copy
    registry, supplier, records, tags, writes = deployment_registry
    result = registry.bootstrap(supplier)
    assert len(result) == 2 and all(row['published'] for row in result)
    assert len(writes) == 4
    original = copy.deepcopy(records)
    writes.clear()
    registry.settings.openai_model = 'changed-model'
    assert all(row['action'] == 'unchanged' for row in registry.bootstrap(supplier))
    assert not writes and records == original


def test_bootstrap_does_not_publish_existing_untagged_versions(deployment_registry):
    registry, supplier, records, tags, writes = deployment_registry
    registry.bootstrap(supplier)
    tags.clear()
    writes.clear()
    with pytest.raises(PromptError, match='not_found'):
        registry.bootstrap(supplier)
    assert not writes


def test_bootstrap_rejects_invalid_production_contract(deployment_registry):
    registry, supplier, records, tags, writes = deployment_registry
    registry.bootstrap(supplier)
    tags['resume-deep-dive']['metadata']['interview_workbench']['variables'] = ['unexpected']
    writes.clear()
    with pytest.raises((PromptError, ValidationError)):
        registry.bootstrap(supplier)
    assert not writes


def test_bootstrap_without_model_configuration_uses_deepseek_defaults(deployment_registry, monkeypatch):
    registry, supplier, records, tags, writes = deployment_registry
    monkeypatch.setattr(registry, 'settings', Settings(_env_file=None))
    result = registry.bootstrap(supplier)
    assert all(row['published'] for row in result)
    assert all(row['model_name'] == 'deepseek-flash' for row in records.values())
    assert all(row['model_provider'] == 'DEEPSEEK' for row in records.values())


def test_bootstrap_custom_endpoint_requires_provider(deployment_registry):
    registry, supplier, records, tags, writes = deployment_registry
    registry.settings.openai_base_url = 'https://custom.example/v1'
    with pytest.raises(ValueError, match='无法确定'):
        registry.bootstrap(supplier)
    assert not writes
    assert all(row['published'] for row in registry.bootstrap(supplier, provider='OPENAI'))


def test_check_cli_only_requests_bootstrap_for_missing_releases(deployment_registry, monkeypatch):
    registry, supplier, records, tags, writes = deployment_registry
    monkeypatch.setattr(registry, 'PhoenixPromptSupplier', lambda *args: supplier)
    monkeypatch.setattr('sys.argv', ['registry', 'check'])
    with pytest.raises(SystemExit) as missing:
        registry.main()
    assert missing.value.code == 3 and not writes

    registry.bootstrap(supplier)
    writes.clear()
    registry.main()
    assert not writes

    def unavailable(*args, **kwargs):
        raise PromptError('registry_unavailable')

    monkeypatch.setattr(supplier, 'fetch', unavailable)
    with pytest.raises(SystemExit) as failed:
        registry.main()
    assert failed.value.code == 2 and not writes
