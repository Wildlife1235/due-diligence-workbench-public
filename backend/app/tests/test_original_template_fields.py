"""Bank-supplied tokens with formerly colliding or misspelled positions."""
from io import BytesIO
import re
import pytest
from docx import Document
from docx.oxml.ns import qn
from ddservice.template_report import ASSETS, mapping_for, render_template

@pytest.mark.parametrize('code,fields', [
 ('template2', ['自有','租期','租金','实际控制人资产总额']),
 ('template3', ['股权比例3','股权比例5','股权比例6','需求合理性分析','分析主营业务收入与上年变化及原因','财务经营状况整体评价','应收票据（上两期）','主要结算情况工行公账备注1','主要结算情况农行公账备注2','主要结算情况我行公账备注','主要结算情况第三方支付备注']),
])
def test_corrected_fields_fill_their_exact_original_paragraphs(code, fields):
    values={key: f'核对值{i+1}' for i,key in enumerate(fields)}
    original=Document(ASSETS/'templates'/f'{code}.docx')
    mapping=mapping_for(code)
    content,checks=render_template(code, {'报告字段': values}, with_sources=False)
    output=Document(BytesIO(content))
    before=list(original.element.iter(qn('w:p')))
    after=list(output.element.iter(qn('w:p')))
    assert len(before)==len(after)
    for key,value in values.items():
        token=mapping[key]
        positions=[i for i,p in enumerate(before) if re.search(r'\{\{\s*'+token+r'\s*\}\}', ''.join(n.text or '' for n in p.iter(qn('w:t'))))]
        assert len(positions)==1, (key,positions)
        text=''.join(n.text or '' for n in after[positions[0]].iter(qn('w:t')))
        assert value in text
    assert not checks['unknown_tokens'] and not checks['residual_tokens']


def test_asset_detail_is_not_misrepresented_as_small_template_total():
    content,_=render_template('template2', {'报告字段': {'实际控制人主要资产明细':'房产两套，价值未核实'}}, with_sources=False)
    assert '房产两套' not in ''.join(n.text or '' for n in Document(BytesIO(content)).element.iter(qn('w:t')))
