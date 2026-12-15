import sqlite3

import pytest

from backend import knowledge


def test_opt_in_and_configuration_error(monkeypatch, tmp_path):
    monkeypatch.setattr(knowledge.settings, "knowledge_db", None)
    assert knowledge.catalog() == knowledge.read(["x"]) == []
    path = tmp_path / "missing.db"
    monkeypatch.setattr(knowledge.settings, "knowledge_db", path)
    with pytest.raises(sqlite3.OperationalError):
        knowledge.catalog()
    assert not path.exists()


def test_import_read_and_rebuild(monkeypatch, tmp_path):
    path = tmp_path / "知识.db"
    monkeypatch.setattr(knowledge.settings, "knowledge_db", path)
    (tmp_path / "面渣逆袭 测试篇.pdf").touch()
    pages = ["前言\n基础\n1.接又？\n第⼀段", "续段\n2. 测 试？\n答案"]
    outline = [(0, "基础", 0), (1, "1.接口？", 0), (1, "2.测试?", 1)]
    monkeypatch.setattr(knowledge, "_extract", lambda _: (pages, outline))
    assert knowledge.build(tmp_path, path) == 2
    first, second = knowledge.catalog()
    assert set(first) == {"id", "domain", "summary", "name"}
    assert first["domain"] == "测试"
    a, b = first["id"], second["id"]
    details = knowledge.read([b, a, b, "missing"])
    assert [row["id"] for row in details] == [b, a]
    assert details[1] == dict(first, content="第一段\n续段", page_start=1, page_end=2,
                              source="面渣逆袭 测试篇.pdf")
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO edits(id,name) VALUES(?,?)", (a, "接口概念"))
        db.execute("INSERT INTO edits(id,hidden) VALUES(?,1)", (b,))
    knowledge.build(tmp_path, path)
    assert knowledge.catalog() == [dict(first, name="接口概念")]
    assert knowledge.read([b]) == []
    monkeypatch.setattr(knowledge, "_extract", lambda _: ([""], []))
    with pytest.raises(ValueError, match="没有可识别"):
        knowledge.build(tmp_path, path)
    assert knowledge.catalog() == [dict(first, name="接口概念")]


def test_unbookmarked_headings_and_nfc():
    rows = list(knowledge._points("Cafe\u0301.pdf", ["「主题一」\n内容\n「主题二」\n补充"], []))
    assert [row[1] for row in rows] == ["主题一", "主题二"]
    assert rows[0][4:] == ("内容", "Café.pdf", 1, 1)


def test_curated_topics_keep_sources_and_reject_stale_bindings(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(knowledge.settings, 'knowledge_db', tmp_path / 'library.db')
    rows = [{'id': str(i), 'source': '示例', 'page_start': i, 'page_end': i, 'content': str(i)}
            for i in (1, 2, 3)]
    monkeypatch.setattr(knowledge, 'catalog', lambda: rows)
    monkeypatch.setattr(knowledge, 'read', lambda ids: rows)
    topics = tmp_path / 'library.topics.json'
    topic = dict(id='db.index', domain='数据库', name='索引', summary='查询索引', sources=['1', '2'])
    topics.write_text(json.dumps([topic]))
    merged, untouched = knowledge.raw_library()
    assert merged['id'] == 'db.index' and untouched == rows[-1]
    assert [s['page_start'] for s in merged['sources']] == [1, 2]
    for refs in (['1', '1'], ['missing']):
        topics.write_text(json.dumps([{**topic, 'sources': refs}]))
        with pytest.raises(ValueError, match='invalid_topic_sources'):
            knowledge.raw_library()


def test_model_analysis_gates_publication_and_tracks_edits(monkeypatch, tmp_path):
    import json

    from backend import knowledge_analysis as analysis
    from backend.llm.transport import ChatResponse, LLMConfig

    path = tmp_path / 'test.db'
    monkeypatch.setattr(knowledge.settings, 'knowledge_db', path)
    (tmp_path / 'example.pdf').touch()
    monkeypatch.setattr(knowledge, '_extract', lambda path: (['「示例主题」\n这是第一条明确的证据。另一个示例并不完整。'], []))
    knowledge.build(tmp_path, path)
    rows = knowledge.raw_library()
    assert knowledge.planning_library() == []
    calls = []

    def generate(config, request):
        payload = json.loads(request.messages[1]['content'])
        assert set(payload) == {'domain', 'name', 'content'}
        calls.append(request)
        result = {'name': '示例主题', 'summary': '有疑问的整段摘要',
                  'claims': [{'point': '可信结论', 'quote': '这是第一条明确的证据'},
                             {'point': '不完整结论', 'quote': '另一个示例并不完整'}],
                  'concerns': ['示例缺失']}
        return ChatResponse({'content': json.dumps(result)}, 'stop', {}, 'test', None)

    monkeypatch.setattr(analysis, 'complete', generate)
    config = LLMConfig('unused', 'unused', 'test')
    assert analysis.analyze(path, config, rows)['review'] == 1
    assert analysis.analyze(path, config, rows)['cached'] == 1 and len(calls) == 1
    assert knowledge.planning_library() == []
    with pytest.raises(ValueError, match='invalid_decision'):
        analysis.accept_claims(path, rows[0], [0], '无效引用')
    analysis.accept_claims(path, rows[0], [1], '只保留完整要点')
    point, = knowledge.planning_library()
    assert point['summary'] == '可信结论'
    assert '不完整' not in point['content'] and point['id'] == rows[0]['id']
    with sqlite3.connect(path) as db:
        db.execute("UPDATE points SET content='新正文覆盖后不允许复用原结果'")
    assert knowledge.planning_library() == []


def test_analysis_rejects_fabricated_quotes_and_retries_only_failures(tmp_path, monkeypatch):
    import json

    from backend import knowledge_analysis as analysis
    from backend.llm.transport import ChatResponse, LLMConfig

    path = tmp_path / 'example.db'
    path.touch()
    config = LLMConfig('unused', 'unused')
    rows = [dict(id=i, domain='技术', name=i, content='正文提供可靠证据') for i in ['甲', '乙']]
    calls = []

    def generate(config, request):
        name = json.loads(request.messages[1]['content'])['name']
        calls.append(name)
        quote = '虚构的证据内容' if len(calls) == 1 else '正文提供可靠证据'
        result = dict(name=name, summary='知识摘要', claims=[dict(point='机制', quote=quote)], concerns=[])
        return ChatResponse({'content': json.dumps(result)}, 'stop', {}, 'test', None)

    monkeypatch.setattr(analysis, 'complete', generate)
    assert analysis.analyze(path, config, rows)['failed'] == 1
    assert [row['name'] for row in analysis.published(path, rows)] == ['乙']
    assert analysis.analyze(path, config, rows)['ready'] == 1
    assert calls == ['甲', '乙', '甲']
