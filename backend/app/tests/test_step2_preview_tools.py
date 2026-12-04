from io import BytesIO
from docx import Document
from openpyxl import Workbook
from fastapi.testclient import TestClient
from ddservice.api import create_app
from ddservice.config import Settings, resolve_tool
from test_workflow import await_task


def test_tool_fallback_under_restricted_path(monkeypatch):
    monkeypatch.setenv('PATH', '/usr/bin:/bin:/usr/sbin:/sbin')
    from pathlib import Path
    path = Path('/Applications/LibreOffice.app/Contents/MacOS/soffice')
    if path.exists():
        assert Path(resolve_tool('soffice')).exists()
    assert resolve_tool('/nonexistent/explicit-soffice') == '/nonexistent/explicit-soffice'


def test_step2_office_original_preview(tmp_path):
    book = Workbook(); book.active.title = '第一页'; book.active['A1'] = '原始表格'; book.create_sheet('第二页')['A1'] = '另一页'
    sheet = BytesIO(); book.save(sheet)
    document = Document(); document.add_paragraph('真实原文'); document.add_table(rows=1, cols=1).cell(0,0).text = '真实表格'
    doc = BytesIO(); document.save(doc)
    with TestClient(create_app(Settings(data_dir=tmp_path))) as client:
        client.get('/local')
        result = client.post('/api/v2/tasks', data={'company':'测试公司','amount_wan':'100'}, files=[('files',('原文.docx', doc.getvalue())), ('files',('数据.xlsx',sheet.getvalue())), ('files',('损坏.docx', b'broken'))])
        assert result.status_code == 202
        tid = result.json()['id']; task = await_task(client, tid)
        files = {f['name']: f['id'] for f in task['files']}
        def preview(name): return client.get(f'/api/v2/tasks/{tid}/files/{files[name]}/preview').json()
        content = preview('原文.docx')
        assert content['kind'] == 'document' and '真实原文' in str(content['blocks']) and '真实表格' in str(content['blocks'])
        content = preview('数据.xlsx')
        assert content['kind'] == 'sheet' and [s['sheet'] for s in content['sheets']] == ['第一页', '第二页']
        assert content['sheets'][1]['rows'][0][0] == '另一页'
        assert preview('损坏.docx')['kind'] == 'unavailable'
        assert client.get(f'/api/v2/tasks/{tid}/files/{files["损坏.docx"]}/original').content == b'broken'
