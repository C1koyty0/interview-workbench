"""Exercise upload validation and replacement confirmation through HTTP."""

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.config import settings
from backend.knowledge import imports, pdf, store
from backend.knowledge.router import router


def test_upload_confirmation_and_mapping_guard(monkeypatch, tmp_path):
    path = tmp_path / 'knowledge.db'
    monkeypatch.setattr(settings, 'knowledge_db', path)
    monkeypatch.setattr(pdf, 'parse_pdf', lambda name, stream: [dict(
        id='one', name='Topic', domain='Test', summary='Summary', content='Content',
        source=name, page_start=1, page_end=1)])
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    def upload(**data):
        return client.post('/api/knowledge/imports', files={'files': ('sample.pdf', b'%PDF-test')}, data=data)
    assert upload().json() == {'imported': 1}
    assert upload().status_code == 409
    assert upload(replace='true').status_code == 200
    path.with_suffix('.topics.json').write_text('[{"id":"merged","name":"M","summary":"S","domain":"D","sources":["missing"]}]')
    assert upload(replace='true').status_code == 409
    assert len(store.read(path)) == 1
    path.with_suffix('.topics.json').write_text('[{"id":"merged","name":"M","summary":"S","domain":"D","sources":["one"]}]')
    assert upload(replace='true').status_code == 200
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE knowledge_jobs(state TEXT)")
        db.execute("INSERT INTO knowledge_jobs VALUES('running')")
    assert upload(replace='true').status_code == 409
    assert client.post('/api/knowledge/imports', files={'files': ('../bad.pdf', b'%PDF-test')}).status_code == 422
    assert client.post('/api/knowledge/imports', files={'files': ('bad.pdf', b'bad')}).status_code == 422


def test_multipart_limits_close_spooled_files(monkeypatch):
    import starlette.formparsers as parsers
    created = []
    original = parsers.SpooledTemporaryFile
    def tracked(*args, **kwargs):
        file = original(*args, **kwargs)
        created.append(file)
        return file
    monkeypatch.setattr(parsers, 'SpooledTemporaryFile', tracked)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    response = client.post('/api/knowledge/imports', files=[
        ('files', (f'{i}.pdf', b'%PDF-test')) for i in range(imports.MAX_FILES + 1)])
    assert response.status_code == 413
    assert created and all(file.closed for file in created)
    created.clear()
    monkeypatch.setattr(imports, 'MAX_REQUEST_BYTES', 256)
    consumed = []
    def chunks():
        for chunk in [b'--boundary\r\nContent-Disposition: form-data; name="files"; filename="a.pdf"\r\n\r\n',
                      b'%PDF-' + b'a' * 512, b'\r\n--boundary--\r\n']:
            consumed.append(chunk)
            yield chunk
    response = client.post('/api/knowledge/imports', content=chunks(),
                           headers={'content-type': 'multipart/form-data; boundary=boundary'})
    assert response.status_code == 413
    assert all(file.closed for file in created)
    schema = client.get('/openapi.json').json()
    assert 'multipart/form-data' in schema['paths']['/api/knowledge/imports']['post']['requestBody']['content']


def test_reject_extra_and_mistyped_multipart_fields():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    cases = [
        [('files', ('a.pdf', b'%PDF-test')), ('extra', ('b.pdf', b'%PDF-test'))],
        [('replace', ('a.pdf', b'%PDF-test'))],
        [('files', (None, 'server/path.pdf'))],
        [('extra', (None, 'value'))],
    ]
    for fields in cases:
        assert client.post('/api/knowledge/imports', files=fields).status_code == 422


def test_reject_non_multipart_and_malformed_body():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    response = client.post('/api/knowledge/imports', content='files=abc',
                           headers={'content-type': 'application/x-www-form-urlencoded'})
    assert response.status_code == 415
    assert response.json()['detail'] == '请使用 multipart/form-data 上传 PDF'
    response = client.post('/api/knowledge/imports', content='invalid',
                           headers={'content-type': 'multipart/form-data'})
    assert response.status_code == 400
    assert response.json()['detail'] == '上传表单格式无效'


def test_truncated_replacement_preserves_library(monkeypatch, tmp_path):
    from backend import api
    path = tmp_path / 'knowledge.db'
    monkeypatch.setattr(settings, 'knowledge_db', path)
    row = dict(id='original', name='Original', domain='D', summary='S', content='C',
               source='old.pdf', page_start=1, page_end=1)
    store.replace_all(path, [row])
    monkeypatch.setattr(pdf, 'parse_pdf', lambda name, stream: [{**row, 'id': name}])
    body = (b'--quoted-boundary\r\nContent-Disposition: form-data; name="replace"\r\n\r\ntrue\r\n'
            b'--quoted-boundary\r\nContent-Disposition: form-data; name="files"; filename="first.pdf"\r\n'
            b'Content-Type: application/pdf\r\n\r\n%PDF-test\r\n'
            b'--quoted-boundary\r\nContent-Disposition: form-data; name="files"; filename="second.pdf"\r\n'
            b'Content-Type: application/pdf\r\n\r\n%PDF-truncated')
    client = TestClient(api.app)
    response = client.post('/api/knowledge/imports', content=body,
                           headers={'content-type': 'multipart/form-data; boundary="quoted-boundary"'})
    assert response.status_code == 400
    assert store.read(path) == [row]
    response = client.post('/api/knowledge/imports', content=body + b'\r\n--quoted-boundary--\r\n',
                           headers={'content-type': 'multipart/form-data; boundary="quoted-boundary"'})
    assert response.status_code == 200
    assert {item['id'] for item in store.read(path)} == {'first.pdf', 'second.pdf'}


def test_unified_routes_and_upload_schema():
    from fastapi.routing import APIRoute
    app = FastAPI()
    app.include_router(router)
    schema = TestClient(app).get('/openapi.json').json()
    expected = {
        ('post', '/api/knowledge/imports'),
        ('get', '/api/knowledge/materials'),
        ('get', '/api/knowledge/materials/{material_id}'),
        ('get', '/api/knowledge/published'),
        ('post', '/api/knowledge/decisions'),
        ('get', '/api/knowledge/decisions'),
        ('post', '/api/knowledge/jobs'),
        ('get', '/api/knowledge/jobs'),
        ('get', '/api/knowledge/jobs/{job_id}'),
    }
    operations = [(method, path) for path, item in schema['paths'].items()
                  for method in item if method in {'get', 'post', 'put', 'patch', 'delete'}]
    assert set(operations) == expected
    assert len(operations) == len(expected)
    registered = [(method.lower(), route.path) for route in router.routes
                  if isinstance(route, APIRoute) for method in route.methods]
    assert set(registered) == expected
    assert len(registered) == len(expected)
    customized = [route.path for route in router.routes if isinstance(route, imports.UploadRoute)]
    assert customized == ['/api/knowledge/imports']
    assert 'multipart/form-data' in schema['paths']['/api/knowledge/imports']['post']['requestBody']['content']
