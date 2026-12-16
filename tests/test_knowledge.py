import sqlite3
from io import BytesIO

import pytest

from backend.config import settings
from backend import knowledge
from backend.knowledge import pdf as knowledge_pdf, store as knowledge_store


def test_opt_in_and_configuration_error(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "knowledge_db", None)
    assert knowledge.catalog() == knowledge.read(["x"]) == []
    path = tmp_path / "missing.db"
    monkeypatch.setattr(settings, "knowledge_db", path)
    with pytest.raises(sqlite3.OperationalError):
        knowledge.catalog()
    assert not path.exists()


def test_import_read_and_rebuild(monkeypatch, tmp_path):
    path = tmp_path / "知识.db"
    monkeypatch.setattr(settings, "knowledge_db", path)
    (tmp_path / "面渣逆袭 测试篇.pdf").touch()
    pages = ["前言\n基础\n1.接又？\n第⼀段", "续段\n2. 测 试？\n答案"]
    outline = [(0, "基础", 0), (1, "1.接口？", 0), (1, "2.测试?", 1)]
    monkeypatch.setattr(knowledge_pdf, "parse_pdf",
                        lambda name, stream: list(knowledge_pdf._points(name, pages, outline)))
    def import_sources():
        sources = [(p.name, BytesIO(p.read_bytes())) for p in tmp_path.glob("*.pdf")]
        return knowledge_pdf.import_pdfs(sources, lambda rows: knowledge_store.replace_all(path, rows))

    assert import_sources() == 2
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
    import_sources()
    assert knowledge.catalog() == [dict(first, name="接口概念")]
    assert knowledge.read([b]) == []
    monkeypatch.setattr(knowledge_pdf, "parse_pdf", lambda name, stream: [])
    with pytest.raises(ValueError, match="没有可识别"):
        import_sources()
    assert knowledge.catalog() == [dict(first, name="接口概念")]


def test_unbookmarked_headings_and_nfc():
    rows = list(knowledge_pdf._points("Cafe\u0301.pdf", ["「主题一」\n内容\n「主题二」\n补充"], []))
    assert [row["name"] for row in rows] == ["主题一", "主题二"]
    assert (rows[0]["content"], rows[0]["source"], rows[0]["page_start"], rows[0]["page_end"]) == (
        "内容", "Café.pdf", 1, 1)


def test_curated_topics_keep_sources_and_reject_stale_bindings(monkeypatch, tmp_path):
    import json

    monkeypatch.setattr(settings, 'knowledge_db', tmp_path / 'library.db')
    rows = [{'id': str(i), 'source': '示例', 'page_start': i, 'page_end': i, 'content': str(i)}
            for i in (1, 2, 3)]
    rows = [dict(row, name='示例', domain='数据库', summary='内容') for row in rows]
    knowledge_store.replace_all(settings.knowledge_db, rows)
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


def _pdf_stream() -> BytesIO:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                             NameObject('/Subtype'): NameObject('/Type1'),
                             NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    content = DecodedStreamObject()
    content.set_data(b'BT /F1 12 Tf 20 240 Td (Topic) Tj 0 -20 Td (Example) Tj ET')
    page[NameObject('/Contents')] = content
    writer.add_outline_item('Topic', 0)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    return stream


def test_stream_parser_and_batch_import_without_database():
    stream = _pdf_stream()
    point, = knowledge_pdf.parse_pdf('demo.pdf', stream)
    assert point['name'] == 'Topic' and point['content'] == 'Example'
    assert not stream.closed
    batches = []
    sources = [('demo.pdf', _pdf_stream()), ('second.pdf', _pdf_stream())]
    assert knowledge_pdf.import_pdfs(sources, batches.append) == 2
    batch, = batches
    assert batch[0] == point and batch[1]['source'] == 'second.pdf'


def test_bad_second_document_never_publishes_partial_batch(monkeypatch):
    batches = []
    original = knowledge_pdf.parse_pdf

    def parse(name, stream):
        return [] if name == 'empty.pdf' else original(name, stream)

    monkeypatch.setattr(knowledge_pdf, 'parse_pdf', parse)
    with pytest.raises(ValueError, match='empty.pdf'):
        knowledge_pdf.import_pdfs([('demo.pdf', _pdf_stream()), ('empty.pdf', BytesIO())], batches.append)
    assert not batches


def test_storage_rolls_back_failed_replacement(tmp_path):
    db = tmp_path / 'materials.db'
    original, = knowledge_pdf.parse_pdf('old.pdf', _pdf_stream())
    knowledge_store.replace_all(db, [original])
    new = dict(original, id='new')
    with pytest.raises(sqlite3.IntegrityError):
        knowledge_store.replace_all(db, [new, new])
    assert knowledge_store.read(db) == [original]
