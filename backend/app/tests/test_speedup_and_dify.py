"""Regressions for high-speed extraction, deterministic readers, Dify transport, and auto-apply."""
import asyncio
import json
import httpx

from ddservice.clients import Clients
from ddservice.config import Settings
from ddservice.contracts import Block, ParsedDocument
from ddservice.extraction import extract_material, source_chunks
from ddservice.structured_readers import bank_pdf, payroll_table, vat_invoice_reader


def test_source_chunks_merge_pages_preserves_block_ids():
    blocks = [
        Block("page-1", "甲方：测试公司A\n" * 10, "native_pdf", page=1),
        Block("page-2", "乙方：测试公司B\n" * 10, "native_pdf", page=2),
        Block("page-3", "合同金额：100万元\n" * 10, "native_pdf", page=3),
    ]
    doc = ParsedDocument("d1", "h1", "contract.pdf", "local", blocks=blocks)
    assert len(source_chunks(doc, limit=8000, merge_pages=False)) == 3
    merged = source_chunks(doc, limit=8000, merge_pages=True)
    assert len(merged) == 1
    assert [p["block"].block_id for p in merged[0]] == ["page-1", "page-2", "page-3"]


def test_ccb_glued_bank_pdf_zero_llm_and_balance_check():
    text = (
        "1\n中国建设银行账户明细信息\n"
        "本方户名：示例测试有限公司      查询时间段：20241209 - 20251209 打印日期：2025年12月9日\n"
        "36050181\n01570000\n1370\n"
        "20241212\n15:04:00100.000.00900.00人民币\n"
        "20241213\n10:00:000.00200.001100.00人民币\n"
    )
    doc = ParsedDocument("d2", "h2", "ccb.pdf", "local", blocks=[Block("p1", text, "native_pdf", 1)])
    res = bank_pdf(doc)
    assert res is not None and res["reader"] == "native-bank-ccb-v1"
    assert res["meta"]["account_name"]["value"] == "示例测试有限公司"
    assert res["meta"]["bank_name"]["value"] == "中国建设银行"
    assert res["meta"]["account_number"]["value"] == "36050181015700001370"
    assert len(res["records"]) == 2
    assert res["records"][0]["fields"]["out_amount"]["value"] == "100.00"
    assert res["records"][1]["fields"]["in_amount"]["value"] == "200.00"


def test_payroll_pipe_pdf_zero_llm():
    text = (
        "2025年9月工资表\n"
        "序 | 姓名 | 基本工资 | 岗位工资 | 应发工资 | 实发工资\n"
        "1 | 张三 | 5000.00 | 1000.00 | 6000.00 | 5500.00\n"
        "2 | 李四 | 4000.00 | 500.00 | 4500.00 | 4200.00\n"
    )
    doc = ParsedDocument("d3", "h3", "payroll.pdf", "local", blocks=[Block("p1", text, "ocr", 1)])
    res = payroll_table(doc)
    assert res is not None and res["reader"] == "native-payroll-pdf-v1"
    names = [r["fields"]["员工姓名"]["value"] for r in res["records"]]
    assert names == ["张三", "李四"]


def test_vat_invoice_reader_zero_llm():
    text = (
        "电子发票（增值税专用发票）江西省税务局\n"
        "购买方信息 | 名称：买方示例有限公司统一社会信用代码/纳税人识别号：91360000MA00000001 | "
        "销售方信息 | 名称：卖方示例有限公司统一社会信用代码/纳税人识别号：91360000MA00000002\n"
        "项目名称 *鉴证咨询服务*造价咨询 项 1 10000.00 1% 100.00\n"
        "合 计 ￥10000.00 ￥100.00\n"
        "价税合计（大写） | 壹万零壹佰圆整 （小写）￥10100.00\n"
    )
    doc = ParsedDocument("d4", "h4", "inv.pdf", "local", blocks=[Block("p1", text, "native_pdf", 1)])
    res = vat_invoice_reader(doc)
    assert res is not None and res["reader"] == "native-vat-invoice-v1"
    assert res["meta"]["购买方名称"]["value"] == "买方示例有限公司"
    assert res["meta"]["销售方名称"]["value"] == "卖方示例有限公司"
    assert res["meta"]["价税合计"]["value"] == "10100.00"
    assert any("造价咨询" in r["fields"]["货物或服务名称"]["value"] for r in res["records"])


def test_dify_transport_tier_routing_and_retry():
    async def run():
        seen_auth = []
        attempts = {"n": 0}
        def handler(request):
            seen_auth.append(request.headers["Authorization"])
            body = json.loads(request.content)
            trace = body["inputs"]["trace_id"]
            attempts["n"] += 1
            if attempts["n"] == 1:
                return httpx.Response(200, json={"workflow_run_id": "run-1", "data": {"status": "failed"}})
            return httpx.Response(200, json={
                "workflow_run_id": "run-2",
                "data": {
                    "status": "succeeded",
                    "outputs": {
                        "trace_id": trace,
                        "parse_status": "ok",
                        "result_json": "<think>internal</think>{\"type_id\":\"M03\"}",
                    },
                },
            })
        s = Settings(
            profile="intranet",
            model_transport="dify",
            dify_workflow_url="http://10.20.183.8/v1/workflows/run",
            dify_api_key="key-main",
            dify_fast_api_key="key-fast-08b",
            attempts=2,
        )
        c = Clients(s, httpx.MockTransport(handler))
        try:
            ans_fast = await c.model("sys", "usr", max_tokens=128)
            assert ans_fast == {"type_id": "M03"}
            assert seen_auth == ["Bearer key-fast-08b", "Bearer key-fast-08b"]
            ans_main = await c.model("sys", "usr", max_tokens=2048)
            assert ans_main == {"type_id": "M03"}
            assert seen_auth[-1] == "Bearer key-main"
        finally:
            await c.close()
    asyncio.run(run())


def test_auto_apply_model_candidates_fills_fields_directly():
    text = "营业执照\n统一社会信用代码：91360100MA0000000X\n名称：赣州示例测试有限公司\n地址：赣州市章贡区示例路1号\n"
    doc = ParsedDocument("d5", "h5", "lic.txt", "intranet", blocks=[Block("p1", text, "ocr", 1)], status="parsed")

    class Client:
        settings = Settings(profile="intranet", auto_apply_model_candidates=True)
        async def model(self, system, user, **kwargs):
            return {"fields": [{"field": "经营地址", "value": "赣州市章贡区示例路1号",
                                "evidence": "地址：赣州市章贡区示例路1号", "block_id": "p1"}]}

    res = asyncio.run(extract_material(doc, "M03", Client(), strategy="selective"))
    field_map = {f["field"]: f["value"] for f in res["fields"]}
    assert field_map.get("经营地址") == "赣州市章贡区示例路1号"


def test_borderless_bank_pdf_ganzhou_and_abc_zero_llm():
    gzb_text = (
        "赣州银行历史交易流水\n"
        "户名： 江西示例科技有限公司   账号： 2886000103080006294\n"
        "开户行： 赣州银行股份有限公司营业部   币种： 人民币\n"
        "交易日期   收支   交易金额   账户余额   对手信息   附言/摘要\n"
        "2025-05-30   支   5,300.00   43,586.87   张三/622588797025   工资\n"
        "2025-05-31   收   10,000.00   53,586.87   客户甲公司   货款\n"
    )
    doc = ParsedDocument("d6", "h6", "gzb.pdf", "local", blocks=[Block("p1", gzb_text, "native_pdf", 1)])
    res = bank_pdf(doc)
    assert res is not None and res["reader"] == "native-bank-layout-v1"
    assert res["meta"]["account_name"]["value"] == "江西示例科技有限公司"
    assert res["meta"]["account_number"]["value"] == "2886000103080006294"
    assert len(res["records"]) == 2
    assert res["records"][0]["fields"]["out_amount"]["value"] == "5,300.00"
    assert res["records"][0]["fields"]["counterparty_name"]["value"] == "张三"
    assert res["records"][1]["fields"]["in_amount"]["value"] == "10,000.00"

    abc_text = (
        "中国农业银行账户活期交易明细清单\n"
        "户名：李示例   账户：6228453478063959879   币种：人民币\n"
        "交易日期   交易时间   交易摘要   交易金额   本次余额   对手信息\n"
        "20241019   233255   转存   +5000.00   5000.00   李示例   W146131828\n"
        "20241020   162718   转支   -2000.00   3000.00   王示例   Z097058412\n"
    )
    doc2 = ParsedDocument("d7", "h7", "abc.pdf", "local", blocks=[Block("p1", abc_text, "native_pdf", 1)])
    res2 = bank_pdf(doc2)
    assert res2 is not None and res2["reader"] == "native-bank-layout-v1"
    assert len(res2["records"]) == 2
    assert res2["records"][0]["fields"]["in_amount"]["value"] == "5000.00"
    assert res2["records"][1]["fields"]["out_amount"]["value"] == "2000.00"


def test_yinzuo_bank_piped_pdf_with_blank_opposite_amount():
    text = (
        "银座银行交易明细\n"
        "账号：6213470030365968-101 |  | 币种：人民币 |  | 户名：凌示例\n"
        "交易时间 | 收入 | 支出 | 余额 | 对方账号 | 对方名称 | 摘要 | 附言\n"
        "2024-11-29 16:55:26 |  | 4500.00 | 5267.57 | 62290850325 | 谢示例 | 转账 | 往来款\n"
        "2024-11-30 09:00:00 | 8000.00 |  | 13267.57 | 62290850326 | 陈示例 | 转账 | 货款\n"
    )
    doc = ParsedDocument("d8", "h8", "yz.pdf", "local", blocks=[Block("p1", text, "native_pdf", 1)])
    res = bank_pdf(doc)
    assert res is not None and res["reader"] == "native-bank-cells-v1"
    assert len(res["records"]) == 2
    assert res["records"][0]["fields"]["out_amount"]["value"] == "4500.00"
    assert res["records"][1]["fields"]["in_amount"]["value"] == "8000.00"


def test_financial_tables_handles_spaced_chinese_headers_and_year_end():
    from ddservice.structured_readers import financial_tables
    text = (
        "资 产 负 债 表\n"
        "编制单位 ：江西示例餐饮管理有限公司   2024年12月31日   单位：元\n"
        "资产 | 行次 | 年 末 余 额 | 年 初 余 额 | 负债和所有者权益 | 行次 | 年 末 余 额 | 年 初 余 额\n"
        "货币资金 | 1 | 123456.78 | 100000.00 | 短期借款 | 31 | 50000.00 | 0.00\n"
        "资产总计 | 30 | 999999.00 | 888888.00 | 负债合计 | 46 | 200000.00 | 150000.00\n"
    )
    doc = ParsedDocument("d9", "h9", "fin.pdf", "local", blocks=[Block("p1", text, "native_pdf", 1)])
    res = financial_tables(doc)
    assert res is not None and len(res["records"]) == 8
    current = [r for r in res["records"] if r["column_basis"] == "期末余额"]
    previous = [r for r in res["records"] if r["column_basis"] == "上年末"]
    assert len(current) == len(previous) == 4
    assert all(r["fields"]["报表期间"]["value"] == "2023年12月31日" for r in previous)
    assert {r["fields"]["报表项目"]["value"]: r["fields"]["期末数或本期数"]["value"] for r in previous}["资产总计"] == "888888.00"
    items = {r["fields"]["报表项目"]["value"]: r["fields"]["期末数或本期数"]["value"] for r in current}
    assert items["货币资金"] == "123456.78"
    assert items["资产总计"] == "999999.00"
    assert items["短期借款"] == "50000.00"


def test_dedupe_repeated_text_collapses_boilerplate_and_keeps_tables():
    from ddservice.extraction import dedupe_repeated_text
    clause = "第十八条 双方应严格遵守本协议约定的保密义务及违约责任条款，不得向任何第三方披露商业秘密。"
    text = "\n".join(["合同开头：甲方测试公司"] + [clause] * 12 + ["表格行 | 100 | 200"] * 4)
    cleaned = dedupe_repeated_text(text)
    assert cleaned.count(clause) == 2
    assert "已折叠 10 段完全重复条款" in cleaned
    assert cleaned.count("表格行 | 100 | 200") == 4


def test_timeout_triggers_bisect_on_large_chunk():
    from ddservice.contracts import CapabilityError
    line_a = "甲方：测试采购有限公司，合同金额壹佰万元整。\n" * 60
    line_b = "乙方：测试供应有限公司，交货期为2025年12月。\n" * 60
    doc = ParsedDocument("d10", "h10", "big_contract.pdf", "local", blocks=[
        Block("p1", line_a, "native_pdf", 1),
        Block("p2", line_b, "native_pdf", 2),
    ])
    seen_sizes = []

    class Client:
        settings = Settings(model_timeout=60, attempts=2)
        async def model(self, system, user, **kwargs):
            blocks = json.loads(user)["blocks"]
            total_len = sum(len(b["text"]) for b in blocks)
            seen_sizes.append(total_len)
            if total_len > 2000:
                raise CapabilityError("upstream_network_or_timeout")
            return {"meta": {}, "records": [], "warnings": []}

    res = asyncio.run(extract_material(doc, "M01", Client(), strategy="selective"))
    assert res["coverage"]["complete"]
    assert not res["failed_chunks"]
    assert len(seen_sizes) >= 3  # 1 failed merged + 2 bisected halves


def test_capabilities_report_new_offline_stack():
    from ddservice.parsers import capabilities
    caps = capabilities(Settings())
    assert caps["pymupdf_installed"] is True
    assert caps["pdfplumber_installed"] is True
    assert caps["rapidocr_installed"] is True
    assert caps["rapidtable_installed"] is True


def test_rapidocr_end_to_end_on_synthetic_image(tmp_path):
    from PIL import Image, ImageDraw
    from ddservice.parsers import Parser
    img_path = tmp_path / "sample.png"
    img = Image.new("RGB", (600, 180), "white")
    draw = ImageDraw.Draw(img)
    draw.text((30, 40), "CREDIT CODE: 91360702MA00000001", fill="black")
    draw.text((30, 95), "AMOUNT: 123456.78 CNY", fill="black")
    img.save(img_path)

    async def run():
        s = Settings(data_dir=tmp_path / "data", local_ocr_engine="rapidocr", rapid_table_enabled=False)
        c = Clients(s)
        try:
            doc = await Parser(s, c).parse(img_path)
            assert doc.status == "parsed"
            assert doc.blocks[0].method == "rapidocr"
            assert "91360702MA00000001" in doc.blocks[0].text
        finally:
            await c.close()

    asyncio.run(run())


def test_model_vision_openai_and_dify_protocols():
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    async def run():
        # 1) OpenAI / Alibaba Bailian multimodal format
        seen_openai = []
        def openai_handler(request):
            seen_openai.append(json.loads(request.content))
            return httpx.Response(200, json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"fields":[{"field":"申请人名称","value":"示例公司"}]}'}}]
            })
        s1 = Settings(
            model_transport="openai",
            model_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            model_id="qwen3.6-27b",
            vision_model_id="qwen3.6-27b",
            model_key="sk-test",
        )
        c1 = Clients(s1, httpx.MockTransport(openai_handler))
        try:
            out1 = await c1.model_vision("sys", "usr", png_bytes, "lic.png")
            assert out1["fields"][0]["value"] == "示例公司"
            assert seen_openai[0]["model"] == "qwen3.6-27b"
            assert seen_openai[0]["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
        finally:
            await c1.close()

        # 2) Intranet Dify vision workflow (upload + run)
        seen_urls = []
        def dify_handler(request):
            seen_urls.append(str(request.url))
            if str(request.url).endswith("/files/upload"):
                return httpx.Response(201, json={"id": "file-vision-123"})
            body = json.loads(request.content)
            assert body["inputs"]["image_file"]["upload_file_id"] == "file-vision-123"
            return httpx.Response(200, json={
                "workflow_run_id": "vrun-1",
                "data": {"status": "succeeded", "outputs": {
                    "trace_id": body["inputs"]["trace_id"],
                    "parse_status": "ok",
                    "result_json": '{"fields":[{"field":"统一社会信用代码","value":"91360702MA00000001"}]}',
                }},
            })
        s2 = Settings(
            profile="intranet",
            model_transport="dify",
            dify_workflow_url="http://10.20.183.8/v1/workflows/run",
            dify_vision_api_key="key-vision-27b",
        )
        c2 = Clients(s2, httpx.MockTransport(dify_handler))
        try:
            out2 = await c2.model_vision("sys", "usr", png_bytes, "lic.png")
            assert out2["fields"][0]["value"] == "91360702MA00000001"
            assert seen_urls == [
                "http://10.20.183.8/v1/files/upload",
                "http://10.20.183.8/v1/workflows/run",
            ]
        finally:
            await c2.close()

    asyncio.run(run())


def test_fixed_form_vision_fallback_reads_missing_fields(tmp_path):
    img = tmp_path / "license.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    doc = ParsedDocument(
        "d11", "h11", "license.png", "intranet",
        blocks=[Block("p1", "营业执照\n统一社会信用代码：91360100MA0000000X\n", "ocr", 1)],
        assets=[{"path": str(img), "locator": "image:1", "page": 1}],
        status="parsed",
    )

    class Client:
        settings = Settings(profile="intranet", vision_enabled=True, auto_apply_model_candidates=True)
        async def model(self, system, user, **kwargs):
            return {"fields": []}
        async def model_vision(self, system, user, image_bytes, filename, **kwargs):
            return {"fields": [
                {"field": "申请人名称", "value": "赣州视觉直读测试有限公司"},
                {"field": "法人代表", "value": "张示例"},
            ]}

    res = asyncio.run(extract_material(doc, "M03", Client(), strategy="selective"))
    field_map = {f["field"]: f["value"] for f in res["fields"]}
    assert field_map["申请人名称"] == "赣州视觉直读测试有限公司"
    assert field_map["法人代表"] == "张示例"


def test_vision_confidence_gate_rejects_blurry_and_headerless_financial():
    from ddservice.parsers import Parser

    clean_boxes = [{"text": "甲方：江西示例有限公司", "confidence": 0.92},
                   {"text": "乙方：赣州银行股份有限公司", "confidence": 0.88}]
    assert Parser._vision_boxes_confident(clean_boxes, "\n".join(b["text"] for b in clean_boxes)) is True

    blurry_boxes = [{"text": "名称：江西示例有限公司", "confidence": 0.35},
                    {"text": "注册资本：壹佰万元整", "confidence": 0.42},
                    {"text": "法定代表人：张三", "confidence": 0.40}]
    assert Parser._vision_boxes_confident(blurry_boxes, "\n".join(b["text"] for b in blurry_boxes)) is False

    fin_no_date = [{"text": "资产负债表", "confidence": 0.95},
                   {"text": "编制单位：江西示例有限公司", "confidence": 0.92},
                   {"text": "货币资金 100000.00 短期借款 50000.00", "confidence": 0.90}]
    assert Parser._vision_boxes_confident(fin_no_date, "\n".join(b["text"] for b in fin_no_date)) is False

    fin_complete = [{"text": "资产负债表", "confidence": 0.95},
                    {"text": "编制单位：江西示例有限公司 2025年10月 单位：元", "confidence": 0.92},
                    {"text": "货币资金 100000.00 短期借款 50000.00", "confidence": 0.90}]
    assert Parser._vision_boxes_confident(fin_complete, "\n".join(b["text"] for b in fin_complete)) is False

    payroll_boxes = [{"text": "江西示例有限公司2025年10月份工资发放明细表", "confidence": 0.95},
                     {"text": "姓名 基本工资 实发工资 张三 5000.00 4800.00", "confidence": 0.92}]
    assert Parser._vision_boxes_confident(payroll_boxes, "\n".join(b["text"] for b in payroll_boxes)) is False

    cert_boxes = [{"text": "营业执照（副本）", "confidence": 0.95},
                  {"text": "统一社会信用代码 91360702MA39TPMA9B 名称 江西示例有限公司", "confidence": 0.92}]
    assert Parser._vision_boxes_confident(cert_boxes, "\n".join(b["text"] for b in cert_boxes)) is False


def test_vision_command_caches_lookup_and_uses_existing_binary(tmp_path, monkeypatch):
    from ddservice.parsers import Parser
    tools = tmp_path / "data" / "tools"
    tools.mkdir(parents=True)
    fake_bin = tools / "vision-ocr"
    fake_bin.write_text("#!/bin/sh\necho '[]'\n")
    fake_bin.chmod(0o700)
    calls = []

    async def fake_cmd(*args, **kwargs):
        calls.append(args)
        from ddservice.contracts import CapabilityError
        raise CapabilityError("local_tool_failed")

    monkeypatch.setattr("ddservice.parsers.command", fake_cmd)
    p = Parser(Settings(data_dir=tmp_path / "data"), Clients(Settings(data_dir=tmp_path / "data")))
    first = asyncio.run(p._vision_command())
    second = asyncio.run(p._vision_command())
    assert first == fake_bin and second == fake_bin
    assert len(calls) <= 1


