import asyncio
from dataclasses import replace
from pathlib import Path
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from ddservice.config import Settings, read_env
from ddservice.clients import Clients, strict_json
from ddservice.contracts import CapabilityError, Block, ParsedDocument
from ddservice.business import REGISTRY, check_sum, classify_hint, template_for, extract
from ddservice.parsers import Parser
from ddservice.api import create_app
from ddservice.reports import generate_legacy_report, normalize_legacy_payload


def test_profiles_do_not_cross_networks():
    with pytest.raises(ValueError):
        Settings(mineru_url="http://10.20.183.10:8000/file_parse")
    with pytest.raises(ValueError):
        Settings(model_base_url="http://127.0.0.1/app/id/workflow")
    assert len(REGISTRY) == 67 and len({r['type_id'] for r in REGISTRY}) == 67
    assert classify_hint("财务报表附注.pdf")["name"] == "财务报表附注"
    assert classify_hint("评级表.jpg")["name"] == "授信申请与审批材料"


def test_financial_zeros_equal_values_missing_and_boundaries():
    assert check_sum("200", ["100", "100", "0"]) == "pass"
    assert check_sum("200", ["100", None]) == "unknown"
    assert check_sum("0", ["0", "0"]) == "pass"
    assert [template_for(v) for v in ["50", "50.01", "200", "200.01", "1000"]] == ["template2", "puhui", "puhui", "template3", "template3"]
    with pytest.raises(ValueError): template_for("1000.01")


@pytest.mark.parametrize("text", ['{"a":1,"a":2}', '<think>unfinished{"a":1}', '{"a":NaN}', '[1,2]', '{"a":'])
def test_model_rejects_bad_output(text):
    with pytest.raises(CapabilityError): strict_json(text)


def test_model_cleans_thinking():
    assert strict_json('<THINK>x</THINK>```json\n{"a":1}\n```') == {"a": 1}


def test_env_never_executes(tmp_path):
    f = tmp_path / "service.env"
    f.write_text('DD_PROFILE=local\nDD_MODEL_API_KEY=$(whoami)\n')
    with pytest.raises(ValueError): read_env(f)
    assert "super-secret" not in repr(Settings(model_key="super-secret"))


def test_mineru_protocol_and_response():
    def handler(request):
        assert b'name="files"' in request.content
        assert b'name="file";' not in request.content
        return httpx.Response(200, json={"results": {"sample": {"md_content": "# parsed", "content_list": "[]"}}})
    async def run():
        c = Clients(Settings(attempts=1), httpx.MockTransport(handler))
        try: assert await c.mineru(b"pdf", "sample.pdf") == ("# parsed", [])
        finally: await c.close()
    asyncio.run(run())


def test_ocr_business_failure_not_success():
    async def run():
        c = Clients(Settings(profile="intranet", ocr_url="http://test/ocr", attempts=1),
                    httpx.MockTransport(lambda _: httpx.Response(200, json={"code": 500, "data": {}})))
        try:
            with pytest.raises(CapabilityError): await c.ocr(b"\x89PNG\r\n\x1a\nfixture")
        finally: await c.close()
    asyncio.run(run())


def test_retry_budget_and_auth_no_retry():
    async def run(status, expected):
        seen = []
        def handler(req):
            seen.append(req)
            return httpx.Response(status, json={})
        c = Clients(Settings(attempts=3), httpx.MockTransport(handler))
        try:
            with pytest.raises(CapabilityError): await c.post("http://test")
            assert len(seen) == expected
        finally: await c.close()
    asyncio.run(run(503, 3)); asyncio.run(run(401, 1))


def test_document_table_not_lost(tmp_path):
    from docx import Document
    f = tmp_path / "sample.docx"
    d = Document(); d.add_paragraph("企业资料"); t = d.add_table(rows=1, cols=2)
    t.cell(0,0).text = "资产"; t.cell(0,1).text = "100"; d.save(f)
    async def run():
        c = Clients(Settings(data_dir=tmp_path / "data"))
        try:
            r = await Parser(c.settings, c).parse(f)
            assert any("100" in b.text and b.locator.startswith("table") for b in r.blocks)
            assert all(b.page is None for b in r.blocks)
        finally: await c.close()
    asyncio.run(run())


def test_extractor_rejects_hallucinated_evidence(tmp_path):
    row = next(r for r in REGISTRY if r['canonical_name'] == '公司章程')
    async def run():
        c = Clients(Settings(model_base_url="http://test/v1", model_key="secret"),
            httpx.MockTransport(lambda _: httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"fields": [{"field": "公司名称", "value": "不存在企业", "evidence": "不存在企业"}]})}}]})))
        try:
            result = await extract(ParsedDocument("id", "hash", "file", "local", blocks=[Block("p1", "公司名称甲公司", "native")]), row['type_id'], c)
            assert result['fields'] == [] and result['warnings']
        finally: await c.close()
    asyncio.run(run())


def test_api_auth_and_real_text_parse(tmp_path):
    import time
    app = create_app(Settings(service_key="test-key", data_dir=tmp_path))
    with TestClient(app) as client:
        assert client.get('/api/v2/capabilities').status_code == 401
        headers = {"Authorization": "Bearer test-key"}
        r = client.post('/api/v2/parse-jobs', headers=headers, files={'file': ('sample.txt', '真实解析内容'.encode(), 'text/plain')})
        assert r.status_code == 202
        for _ in range(30):
            result = client.get(r.json()['status_url'], headers=headers).json()
            if result['status'] not in {'queued', 'running'}: break
            time.sleep(.01)
        assert result['status'] == 'parsed'
        assert result['result']['blocks'][0]['text'] == '真实解析内容'


def test_legacy_report_accepts_flat_and_wrapped_payloads():
    flat = {
        "mode": "tool",
        "output_filename": "甲公司/尽调报告",
        "structured_dict": {
            "总览": {"申请人名称": "甲公司", "统一社会信用代码": "91360000TEST"},
            "授信综述": {"授信额度": "100.00"},
            "all_high_keys": ["统一社会信用代码"],
        },
    }
    wrapped = {"model_json": json.dumps(flat, ensure_ascii=False), "mode": "tool"}
    assert normalize_legacy_payload(flat)[0] is flat
    assert normalize_legacy_payload(wrapped)[0]["structured_dict"]["总览"]["申请人名称"] == "甲公司"

    content, filename, mode = generate_legacy_report("puhui", flat)
    assert content.startswith(b"PK")
    assert filename == "尽调报告.docx"
    assert mode == "tool"

    from io import BytesIO
    from docx import Document
    doc = Document(BytesIO(content))
    all_text = "\n".join(p.text for p in doc.paragraphs)
    all_text += "\n" + "\n".join(cell.text for table in doc.tables for row in table.rows for cell in row.cells)
    assert "甲公司" in all_text
    assert "100.00" in all_text


def test_legacy_report_http_contract():
    app = create_app(Settings(service_key="test-key"))
    with TestClient(app) as client:
        body = {"mode": "tool", "structured_dict": {"总览": {"申请人名称": "乙公司"}}}
        response = client.post("/api/v1/generate-word-template2", json=body)
        assert response.status_code == 200
        assert response.content.startswith(b"PK")
        assert response.headers["content-type"].startswith(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        )
        assert "filename*=UTF-8''" in response.headers["content-disposition"]

        embedded = client.post("/api/v1/generate-word-template3", json={**body, "mode": "embedded"})
        assert embedded.status_code == 501
