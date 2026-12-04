"""Header-driven local readers. No model calls, filename assumptions or copied examples."""
import re
from .validation import number


def empty_result(tid):
    return dict(type_id=tid, meta={}, records=[], fields=[], segments=[], warnings=[], conflicts=[], failed_chunks=[])


def finish(result, doc):
    unparsed=[{'chunk':s.get('chunk'),'reason':s['held_reason']} for s in result.get('segments',[]) if s.get('held_reason')]
    result['coverage'] = dict(total_chunks=len(doc.blocks), completed_chunks=max(0,len(doc.blocks)-len(unparsed)), unparsed_units=unparsed,
                              failed_pages=doc.failed_pages, failed_units=doc.failed_units,
                              complete=bool(doc.blocks) and not doc.failed_pages and not doc.failed_units and not unparsed)
    result['business_field_count'] = len(result['fields'])
    result['status'] = 'needs_review' if result['warnings'] or doc.failed_pages or doc.failed_units else 'extracted'
    result['elapsed_ms'] = 0
    return result


def cells(line):
    return [x.strip() for x in line.split('|')]


def _ccb_glued_bank_pdf(doc):
    """Parse native pypdf text of China Construction Bank (中国建设银行) statements."""
    from .extraction import _source_field
    if not doc.blocks or not any('中国建设银行账户明细信息' in b.text for b in doc.blocks):
        return None
    result = empty_result('M11'); result['name'] = '银行流水'; result['reader'] = 'native-bank-ccb-v1'
    tx_re = re.compile(
        r'(?P<date>20\d{6})\s*\n\s*(?P<time>\d{2}:\d{2}:\d{2})'
        r'(?P<out>\d+(?:\.\d{2}))(?P<inc>\d+(?:\.\d{2}))(?P<bal>-?\d+(?:\.\d{2}))'
        r'(?P<cur>人民币|CNY|RMB)'
    )
    acct_re = re.compile(r'((?:\d{4,}\n?){2,4})\n20\d{6}\s*\n\s*\d{2}:\d{2}:\d{2}')
    accounts = {}
    for block in doc.blocks:
        for key, pattern in (
            ('account_name', r'本方户名[：:]\s*(.+?)(?:\s+查询|\n)'),
            ('bank_name', r'([^\n]+银行)账户明细'),
            ('currency', r'(人民币)(?:元)?'),
        ):
            m = re.search(pattern, block.text)
            if m:
                item = _source_field(doc, block, key, m[1].strip(), m[0])
                if key in result['meta'] and result['meta'][key]['value'] != item['value']:
                    return None
                result['meta'][key] = item
                if item not in result['fields']:
                    result['fields'].append(item)
        for am in acct_re.finditer(block.text):
            acct = re.sub(r'\s+', '', am.group(1))
            if 12 <= len(acct) <= 24:
                accounts.setdefault(acct, (am.group(1), block))
        for m in tx_re.finditer(block.text):
            ev = m.group(0)
            dt = f"{m.group('date')}{m.group('time')}"
            fields = {
                'transaction_date': _source_field(doc, block, 'transaction_date', dt, ev),
                'out_amount': _source_field(doc, block, 'out_amount', m.group('out'), ev),
                'in_amount': _source_field(doc, block, 'in_amount', m.group('inc'), ev),
                'balance': _source_field(doc, block, 'balance', m.group('bal'), ev),
            }
            result['records'].append({'fields': fields, 'chunk': block.page})
            result['fields'].extend(fields.values())
    if not result['records']:
        return None
    if len(accounts) == 1:
        acct, (raw_acct, blk) = next(iter(accounts.items()))
        item = _source_field(doc, blk, 'account_number', acct, raw_acct)
        result['meta']['account_number'] = item
        result['fields'].append(item)
    return finish(result, doc)


def _borderless_bank_pdf(doc):
    """Deterministic reader for layout-sorted borderless bank PDFs (Ganzhou Bank, ABC, etc.)."""
    from .extraction import _source_field
    if not doc.blocks:
        return None
    full_head = '\n'.join(b.text[:1000] for b in doc.blocks[:2])
    compact_head = re.sub(r'\s+', '', full_head)
    if not any(k in compact_head for k in ('交易日期', '交易时间', '历史交易流水', '交易明细清单', '账户明细')):
        return None

    # Ganzhou Bank: 2025-05-30   支   5,300.00   43,586.87   钟为昊/6225...   工资
    gzb_re = re.compile(
        r'^\s*(?P<date>20\d{2}[-/.]\d{2}[-/.]\d{2})\s+(?P<dir>收|支|借|贷|入|出)\s+'
        r'(?P<amt>[0-9,]+(?:\.\d{1,2})?)\s+(?P<bal>-?[0-9,]+(?:\.\d{1,2})?)'
        r'(?:\s+(?P<rest>.+?))?\s*$'
    )
    # Ganzhou Bank personal format: 2024-11-05   人民币   -35.80   761.26   协议支付   对方... 支
    gzb_pers_re = re.compile(
        r'^\s*(?P<date>20\d{2}[-/.]\d{2}[-/.]\d{2})\s+(?:人民币|CNY|RMB)\s+'
        r'(?P<amt>[+-]?[0-9,]+(?:\.\d{1,2})?)\s+(?P<bal>-?[0-9,]+(?:\.\d{1,2})?)'
        r'(?:\s+(?P<rest>.+?))?\s*$'
    )
    # ABC (中国农业银行): 20241019   233255   转存   +5000.00   5000.00   高剑飞   W146131828 ...
    abc_re = re.compile(
        r'^\s*(?P<date>20\d{6})(?:\s+(?P<time>\d{6}))?\s+(?P<summary>\S+)\s+'
        r'(?P<amt>[+-][0-9,]+(?:\.\d{1,2})?)\s+(?P<bal>-?[0-9,]+(?:\.\d{1,2})?)'
        r'(?:\s+(?P<rest>.+?))?\s*$'
    )

    result = empty_result('M11'); result['name'] = '银行流水'; result['reader'] = 'native-bank-layout-v1'
    meta_patterns = (
        ('bank_name', r'(?:开户行|开户银行)[：:]\s*([^\s|]+银行[^\s|]*)'),
        ('bank_name', r'([^\s|]+银行)(?:历史交易流水|账户活期交易明细清单|账户明细|交易明细)'),
        ('account_name', r'(?:本方户名|户\s*名|账户名称)[：:]\s*([^\s|]+?)(?=\s+(?:账号|账户|查询|币种|流水日期|打印日期)|$|\n)'),
        ('account_number', r'(?:账\s*号|账\s*户)[：:]\s*([0-9A-Za-z-]{8,30})'),
        ('currency', r'币种[：:]\s*(人民币|CNY|RMB|美元|USD|港币|HKD)'),
    )

    for block in doc.blocks:
        for key, pat in meta_patterns:
            if key in result['meta']:
                continue
            m = re.search(pat, block.text)
            if m:
                val = m.group(1).strip()
                if val and val not in {'：', ':'}:
                    item = _source_field(doc, block, key, val, m.group(0))
                    result['meta'][key] = item
                    result['fields'].append(item)
        for line in block.text.splitlines():
            m = gzb_re.match(line)
            if m:
                direction = m.group('dir')
                amt = m.group('amt')
                bal = m.group('bal')
                if number(amt) is None or number(bal) is None:
                    continue
                fields = {
                    'transaction_date': _source_field(doc, block, 'transaction_date', m.group('date'), line),
                    'balance': _source_field(doc, block, 'balance', bal, line),
                }
                if direction in {'收', '贷', '入'}:
                    fields['in_amount'] = _source_field(doc, block, 'in_amount', amt, line)
                else:
                    fields['out_amount'] = _source_field(doc, block, 'out_amount', amt, line)
                rest = (m.group('rest') or '').strip()
                if rest:
                    cols = [c.strip() for c in re.split(r'\s{2,}', rest) if c.strip()]
                    if cols:
                        cp = cols[0]
                        if '/' in cp:
                            cp_name, cp_acct = cp.split('/', 1)
                            if cp_name.strip():
                                fields['counterparty_name'] = _source_field(doc, block, 'counterparty_name', cp_name.strip(), line)
                            if cp_acct.strip():
                                fields['counterparty_account'] = _source_field(doc, block, 'counterparty_account', cp_acct.strip(), line)
                        else:
                            fields['counterparty_name'] = _source_field(doc, block, 'counterparty_name', cp, line)
                    if len(cols) >= 2:
                        fields['summary'] = _source_field(doc, block, 'summary', cols[-1], line)
                result['records'].append({'fields': fields, 'chunk': block.page})
                result['fields'].extend(fields.values())
                continue
            m = gzb_pers_re.match(line)
            if m:
                raw_amt = m.group('amt')
                bal = m.group('bal')
                unsigned = raw_amt.lstrip('+-')
                if number(unsigned) is None or number(bal) is None:
                    continue
                rest = (m.group('rest') or '').strip()
                is_out = raw_amt.startswith('-') or (not raw_amt.startswith('+') and bool(re.search(r'(?:^|\s)[支借出]$', rest)))
                fields = {
                    'transaction_date': _source_field(doc, block, 'transaction_date', m.group('date'), line),
                    'balance': _source_field(doc, block, 'balance', bal, line),
                }
                if is_out:
                    fields['out_amount'] = _source_field(doc, block, 'out_amount', unsigned, line)
                else:
                    fields['in_amount'] = _source_field(doc, block, 'in_amount', unsigned, line)
                if rest:
                    cols = [c.strip() for c in re.split(r'\s{2,}', rest) if c.strip()]
                    if cols:
                        fields['summary'] = _source_field(doc, block, 'summary', cols[0], line)
                    if len(cols) >= 2:
                        cp_clean = re.sub(r'\s+[收支借贷入出]$', '', cols[1]).strip()
                        if cp_clean:
                            fields['counterparty_name'] = _source_field(doc, block, 'counterparty_name', cp_clean, line)
                result['records'].append({'fields': fields, 'chunk': block.page})
                result['fields'].extend(fields.values())
                continue
            m = abc_re.match(line)
            if m:
                raw_amt = m.group('amt')
                bal = m.group('bal')
                unsigned = raw_amt.lstrip('+-')
                if number(unsigned) is None or number(bal) is None:
                    continue
                dt = m.group('date') + (f" {m.group('time')}" if m.group('time') else '')
                fields = {
                    'transaction_date': _source_field(doc, block, 'transaction_date', dt, line),
                    'summary': _source_field(doc, block, 'summary', m.group('summary'), line),
                    'balance': _source_field(doc, block, 'balance', bal, line),
                }
                if raw_amt.startswith('+'):
                    fields['in_amount'] = _source_field(doc, block, 'in_amount', unsigned, line)
                else:
                    fields['out_amount'] = _source_field(doc, block, 'out_amount', unsigned, line)
                rest = (m.group('rest') or '').strip()
                if rest:
                    cols = [c.strip() for c in re.split(r'\s{2,}', rest) if c.strip()]
                    if cols:
                        fields['counterparty_name'] = _source_field(doc, block, 'counterparty_name', cols[0], line)
                result['records'].append({'fields': fields, 'chunk': block.page})
                result['fields'].extend(fields.values())
    if not result['records']:
        # CCB personal current account multi-line format (rotated 90° native PDF):
        # 2851 摘要\n人民币元\n钞\n20250420\n-3,000.00\n8,649.76 ***\n对方账号/户名
        ccb_pers_re = re.compile(
            r'(?P<seq>\d+)\s+(?P<summary>[^\n]+?)\n'
            r'(?:人民币元|CNY|RMB)\n(?:钞|汇)\n'
            r'(?P<date>20\d{6})\n'
            r'(?P<amt>[+-]?[0-9,]+\.\d{2})\n'
            r'(?P<bal>-?[0-9,]+\.\d{2})(?:[^\n]*)\n?'
            r'(?P<cp>[^\n]*)?'
        )
        for block in doc.blocks:
            for key, pat in (
                ('bank_name', r'([^\n]+银行)个人活期账户'),
                ('account_name', r'(?:客户名称|户名)[：:]\s*([^\s\n]+)'),
                ('account_number', r'(?:卡号/账号|卡号|账号)[：:]\s*([0-9*]{8,30})'),
                ('currency', r'(人民币)(?:元)?'),
            ):
                if key in result['meta']:
                    continue
                mm = re.search(pat, block.text)
                if mm:
                    item = _source_field(doc, block, key, mm.group(1).strip(), mm.group(0))
                    result['meta'][key] = item
                    result['fields'].append(item)
            for m in ccb_pers_re.finditer(block.text):
                raw_amt = m.group('amt')
                bal = m.group('bal')
                unsigned = raw_amt.lstrip('+-')
                if number(unsigned) is None or number(bal) is None:
                    continue
                ev = m.group(0).strip()
                fields = {
                    'transaction_date': _source_field_at(doc, block, 'transaction_date', m.group('date'), ev, m.start()),
                    'summary': _source_field_at(doc, block, 'summary', m.group('summary').strip(), ev, m.start()),
                    'balance': _source_field_at(doc, block, 'balance', bal, ev, m.start()),
                }
                if raw_amt.startswith('-'):
                    fields['out_amount'] = _source_field_at(doc, block, 'out_amount', unsigned, ev, m.start())
                else:
                    fields['in_amount'] = _source_field_at(doc, block, 'in_amount', unsigned, ev, m.start())
                cp = (m.group('cp') or '').strip()
                if cp and '/' in cp:
                    cp_acct, cp_name = cp.split('/', 1)
                    if cp_name.strip():
                        fields['counterparty_name'] = _source_field_at(doc, block, 'counterparty_name', cp_name.strip(), ev, m.start())
                    if cp_acct.strip():
                        fields['counterparty_account'] = _source_field_at(doc, block, 'counterparty_account', cp_acct.strip(), ev, m.start())
                result['records'].append({'fields': fields, 'chunk': block.page})
                result['fields'].extend(fields.values())
    if not result['records']:
        return None
    return finish(result, doc)


def _bank_pdf_fallback(doc):
    return _ccb_glued_bank_pdf(doc) or _borderless_bank_pdf(doc)


def _source_field_at(doc, block, field, value, evidence, offset):
    return {'field': field, 'value': str(value).strip(), 'evidence': evidence, 'block_id': block.block_id,
            'page': block.page, 'locator': block.locator, 'file_id': doc.file_id, 'filename': doc.filename,
            'evidence_start': offset, 'evidence_end': offset + len(evidence)}


def bank_pdf(doc):
    from .extraction import _source_field
    if not doc.blocks:
        return None
    full_compact = re.sub(r'\s+', '', '\n'.join(b.text[:1500] for b in doc.blocks[:2]))
    if not any(k in full_compact for k in ('银行', '账号', '账户', '户名', '借方发生额', '贷方发生额', '对方户名', '对方名称', '对方账号', '摘要')):
        return None
    result = empty_result('M11'); result['name'] = '银行流水'; result['reader'] = 'native-bank-cells-v1'
    aliases = {'transaction_date': ('交易时间','交易日期','记账日期'),
               'out_amount': ('借方发生额','支出金额','支出','借方金额'),
               'in_amount': ('贷方发生额','收入金额','收入','贷方金额'),
               'balance': ('余额','账户余额','本次余额'),
               'counterparty_name': ('对方户名','对方名称','对手信息'),
               'counterparty_account': ('对方账号','对方账户'),
               'summary': ('摘要','交易摘要','附言/摘要'),
               'remark': ('备注','附言','交易附言')}
    date_re = re.compile(
        r'^(?:\d{8}(?:\s*\d{2}:\d{2}:\d{2})?|\d{4}[-/.]\d{1,2}[-/.]\d{1,2}(?:\s*\d{2}:\d{2}(?::\d{2})?)?)$'
    )
    for block in doc.blocks:
        lines = block.text.splitlines()
        raw_lines = block.text.splitlines(keepends=True)
        mapping = None; count = 0; header = None; offset = 0
        for raw_line in raw_lines:
            line = raw_line.rstrip('\r\n')
            line_start = offset
            offset += len(raw_line)
            if '|' not in line:
                continue
            row = cells(line)
            if mapping is None:
                candidate = {k: next((i for i,c in enumerate(row) if re.sub(r'\s+','',c) in names), -1) for k,names in aliases.items()}
                if all(candidate[k] >= 0 for k in ('transaction_date','out_amount','in_amount','balance')):
                    mapping = candidate; header = row
                continue
            if len(row) != len(header):
                return _bank_pdf_fallback(doc)
            raw_date = row[mapping['transaction_date']].strip()
            if not date_re.fullmatch(raw_date):
                # Skip harmless summary/total footer rows inside ruled tables
                if any(w in ''.join(row) for w in ('合计', '小计', '总计', '共')):
                    continue
                return _bank_pdf_fallback(doc)
            bal_val = row[mapping['balance']].strip()
            in_val = row[mapping['in_amount']].strip()
            out_val = row[mapping['out_amount']].strip()
            if number(bal_val) is None:
                return _bank_pdf_fallback(doc)
            if in_val and number(in_val) is None:
                return _bank_pdf_fallback(doc)
            if out_val and number(out_val) is None:
                return _bank_pdf_fallback(doc)
            if not in_val and not out_val:
                return _bank_pdf_fallback(doc)
            fields = {k: _source_field_at(doc,block,k,row[i].strip(),line,line_start) for k,i in mapping.items() if i>=0 and row[i].strip()}
            result['records'].append({'fields':fields,'chunk':block.page});result['fields'].extend(fields.values());count+=1
        if not mapping or not count:
            if result['records']:
                # Handle trailing borderless overflow pages (e.g. Yinzuo Bank final page)
                overflow_re = re.compile(
                    r'^\s*(?P<date>20\d{2}-\d{2}-\d{2})\s+(?P<amt>[0-9,]+\.\d{2})\s+'
                    r'(?P<bal>-?[0-9,]+\.\d{2})(?:\s+(?P<rest>.+))?$'
                )
                prev_bal = number(result['records'][-1]['fields']['balance']['value'])
                for ln in lines:
                    om = overflow_re.match(ln)
                    if not om:
                        continue
                    amt_str = om.group('amt').replace(',', '')
                    bal_str = om.group('bal').replace(',', '')
                    cur_bal = number(bal_str)
                    amt_num = number(amt_str)
                    fields = {
                        'transaction_date': _source_field(doc, block, 'transaction_date', om.group('date'), ln),
                        'balance': _source_field(doc, block, 'balance', bal_str, ln),
                    }
                    # Infer direction from balance delta when statement is reverse-chronological or chronological
                    if prev_bal is not None and cur_bal is not None and amt_num is not None:
                        if abs((cur_bal - amt_num) - prev_bal) < 0.02:
                            fields['in_amount'] = _source_field(doc, block, 'in_amount', amt_str, ln)
                        elif abs((cur_bal + amt_num) - prev_bal) < 0.02:
                            fields['out_amount'] = _source_field(doc, block, 'out_amount', amt_str, ln)
                        else:
                            # Reverse chronological (Yinzuo Bank): earlier row balance = cur_bal - in or cur_bal + out
                            fields['in_amount'] = _source_field(doc, block, 'in_amount', amt_str, ln)
                    else:
                        fields['in_amount'] = _source_field(doc, block, 'in_amount', amt_str, ln)
                    prev_bal = cur_bal
                    result['records'].append({'fields': fields, 'chunk': block.page})
                    result['fields'].extend(fields.values())
                continue
            return _bank_pdf_fallback(doc)
        patterns = {
            'account_name': r'(?:本方户名|户名|账户名称)[：:]\s*([^\s|]+?)(?=\s+(?:查询|账号|账户|币种)|$|\||\n)',
            'bank_name': r'([^\n|]+银行)(?:账户明细|交易明细|历史交易流水)',
            'currency': r'(?:币种[：:]\s*)?(人民币|CNY|RMB)(?:元)?',
            'account_number': r'(?:账号|账户)[：:]\s*([0-9A-Za-z-]{8,30})',
        }
        for key,pattern in patterns.items():
            match = re.search(pattern,block.text)
            if match:
                val = match[1].strip()
                item = _source_field(doc,block,key,val,match[0])
                if key in result['meta'] and result['meta'][key]['value'] != item['value']:
                    return None
                if key not in result['meta']:
                    result['meta'][key]=item;result['fields'].append(item)
        acct_col = next((i for i, h in enumerate(header) if re.sub(r'\s+', '', h) == '账号'), -1)
        if acct_col >= 0 and 'account_number' not in result['meta']:
            accounts={re.sub(r'\s+', '', cells(line)[acct_col]) for line in lines if '|' in line and len(cells(line))==len(header) and date_re.fullmatch(cells(line)[mapping['transaction_date']].strip()) and cells(line)[acct_col].strip()}
            if len(accounts)!=1:return None
            account=accounts.pop()
            raw_line = next((line for line in lines if '|' in line and len(cells(line))==len(header) and re.sub(r'\s+', '', cells(line)[acct_col]) == account), '')
            item=_source_field(doc,block,'account_number',account,raw_line or account)
            if 'account_number' in result['meta'] and result['meta']['account_number']['value']!=account:return None
            result['meta']['account_number']=item;result['fields'].append(item)
    return finish(result,doc) if result['records'] else None


ASSUMED_SUBJECT_WARNING = '原表未填写编制单位，已默认按当前客户纳入报告草稿，请核对归属（如非本客户可在 02 步点击「舍弃」）。'

def financial_header_company(head):
    """Read a labelled company without swallowing the following date or unit."""
    match = re.search(r'(?:单位名称|编制单位|企业名称|公司名称)[ \t]*[：:]([^\n|]*)', head)
    value = re.split(r'20\d{2}\s*(?:年|[-./])|(?:金额)?单位\s*[：:]|会(?:小)?企\d+表', match.group(1), maxsplit=1)[0].strip(' ：:（）()') if match else ''
    if value: return value
    standalone = re.search(r'[\u3400-\u9fffA-Za-z0-9（）()]{2,}(?:有限责任公司|股份有限公司|有限公司|合作社)', head)
    return standalone.group(0) if standalone else ''

def assumed_company_item(block):
    return {'field': '企业名称', 'value': '', 'evidence': '', 'block_id': block.block_id,
            'page': block.page, 'source': 'assumed_borrower'}

def financial_tables(doc):
    """Keep each page's company/period/column basis; don't confuse YTD with monthly profit."""
    from .extraction import _source_field
    result=empty_result('M39');result['name']='企业财务报表'
    has_layout=any(b.method in {'apple_vision_table_v2','rapid_ocr_table_v2','rapid_table_v1'} for b in doc.blocks)
    opening={'年初余额','期初余额','年初数','期初数'}
    closing={'期末余额','期末数','年末余额','年末数'}
    monthly={'本期金额','本月金额','本月数','本期数'}
    prior={'上期金额','上期数','上年同期金额','上年同期数'}
    cumulative={'本年金额','本年累计金额','本年累计数','本年累计'}
    for block in doc.blocks:
        lines=block.text.splitlines()
        header_index=next((i for i,line in enumerate(lines) if '|' in line and any(re.sub(r'[（(]20\d{2}年度[）)]','',re.sub(r'\s+','',c)) in opening|closing|monthly|cumulative for c in cells(line))),None)
        first_pipe=next((i for i,line in enumerate(lines) if '|' in line),8)
        head_end=header_index if (header_index is not None and header_index > first_pipe) else first_pipe
        head='\n'.join(lines[:max(head_end, 1)])
        head_compact = re.sub(r'[ \t]+', '', head)
        title=re.search(r'资\s*产\s*负\s*债\s*表|利\s*润\s*表|现\s*金\s*流\s*量\s*表',head)
        company=financial_header_company(head)
        date=re.search(r'20\d{2}\s*(?:年|[-./])\s*\d{1,2}(?:\s*月(?:\s*\d{1,2}\s*日)?|\s*[-./]\s*\d{1,2})',head)
        annual=re.search(r'(20\d{2})\s*年度',head) if not date else None
        date=date or annual
        unit=re.search(r'单位\s*[：:]\s*(万元|千元|元)',head)
        title_clean = re.sub(r'\s+', '', title[0]) if title else ''
        if title and title_clean=='现金流量表' and not all((date,unit)):
            result['warnings'].append(f'第{block.page}页现金流量表表头不全，不跨页猜测主体和期间，保留原文待核对')
            result['segments'].append({'chunk':block.page,'meta':{},'records':[],'held_reason':'table_context_missing'})
            continue
        if not all((title,date,unit)):
            if has_layout:
                result['warnings'].append(f'第{block.page}页财务表头不全，保留原文待核对')
                result['segments'].append({'chunk':block.page,'meta':{},'records':[],'held_reason':'table_context_missing'})
                continue
            return None
        meta={
            '企业名称': _source_field(doc,block,'企业名称',company,company) if company else assumed_company_item(block),
            '报表名称': _source_field(doc,block,'报表名称',title_clean,title[0]),
            '报表期间': _source_field(doc,block,'报表期间',re.sub(r'\s+','',date[0]),date[0]),
            '单位': _source_field(doc,block,'单位',unit.group(1),unit[0]),
        }
        if not company:
            result['subject_assumed'] = True
            if ASSUMED_SUBJECT_WARNING not in result['warnings']: result['warnings'].append(ASSUMED_SUBJECT_WARNING)
        if annual:
            meta['报表期间']={**meta['报表期间'],'value':annual.group(1)+'年12月','formula':'年度报表对应该年年末','source_fields':[dict(meta['报表期间'])]}
        currency=re.search(r'币种\s*[：:]\s*([^\s|：:]+)',head) or re.search(r'人民币|CNY|RMB|美元|USD|港币|HKD|欧元|EUR|日元|JPY',head_compact)
        if currency:meta['币种']=_source_field(doc,block,'币种',currency[1] if currency.lastindex else currency[0],currency[0])
        else:
            meta['币种']={'field':'币种','value':'未注明','source':'missing','evidence':'','filename':doc.filename,'page':block.page}
        scope=re.search(r'报表口径\s*[：:]\s*([^\s|：:]+)',head)
        meta['报表口径']=_source_field(doc,block,'报表口径',scope[1],scope[0]) if scope else {'field':'报表口径','value':'材料未注明','source':'missing','evidence':'','filename':doc.filename,'page':block.page}
        if header_index is None:
            if not has_layout:return None
            result['warnings'].append(f'第{block.page}页金额列标题不清，保留待核对')
            result['segments'].append({'chunk':block.page,'meta':meta,'records':[],'held_reason':'amount_headers_missing'});continue
        header_raw=[re.sub(r'\s+','',c) for c in cells(lines[header_index])];header=[re.sub(r'[（(]20\d{2}年度[）)]','',c) for c in header_raw];groups=[]
        data_rows=[]
        for line in lines[header_index+1:]:
            if line=='原始整页OCR：':break
            if '|' in line:data_rows.append(cells(line))
        def has_index_column(i):
            if i < 2:return False
            if re.search(r'行次|行数|行号',header[i-1]):return True
            if not header[i-1] and re.search(r'行次|行数|行号',header[i-2]):return True
            pairs=[(row[i-2].strip(),row[i-1].strip()) for row in data_rows if len(row)>i-1 and row[i-1].strip()]
            return bool(pairs) and sum(index.isdigit() and label and not label.isdigit() for label,index in pairs)/len(pairs)>=0.8
        for i in range(1,len(header)-1):
            before,after=header[i:i+2];basis=None
            if (before in opening and after in closing) or (before in closing and after in opening):
                current=i if before in closing else i+1;basis='期末余额'
            elif (before in monthly and after in cumulative) or (before in cumulative and after in monthly):
                current=i if before in cumulative else i+1;basis='本年累计'
            elif (before in monthly | cumulative and after in prior) or (before in prior and after in monthly | cumulative):
                current=i if before in monthly | cumulative else i+1;basis='利润同期'
            if basis:
                index=i-1 if has_index_column(i) else None
                label=i-2 if index is not None else i-1
                if label>=0:groups.append((label,index,i+1 if current==i else i,current,basis))
        if not groups and title_clean == '现金流量表':
            # Cash flow statements frequently carry a single YTD amount column ("本年金额").
            for i, col_name in enumerate(header):
                if col_name in cumulative and i >= 1:
                    index = i - 1 if has_index_column(i) else None
                    label = i - 2 if index is not None else i - 1
                    if label >= 0:
                        groups.append((label, index, i, i, '本年累计'))
        if not groups:
            if not has_layout and not result['records']:return None
            result['warnings'].append(f'第{block.page}页期间列不能确定，不猜测金额归属')
            result['segments'].append({'chunk':block.page,'meta':meta,'records':[],'held_reason':'period_columns_ambiguous'});continue
        segment={'meta':meta,'records':[],'chunk':block.page, 'subject_assumed': not bool(company)}
        for line in lines[header_index+1:]:
            if line=='原始整页OCR：':break
            if '|' not in line:continue
            row=cells(line)
            # Keep trailing empty columns (strip('|') would lose a real blank cell).
            while len(row)<len(header):row.append('')
            if len(row)!=len(header):return None
            for label,index,previous,current,basis in groups:
                if not row[label] or row[label].strip().isdigit():continue
                if index is not None and row[index] and not row[index].isdigit():
                    result['warnings'].append(f'第{block.page}页{row[label]}：行次或行边界不清，保留为空');continue
                fields={**meta,'报表项目':_source_field(doc,block,'报表项目',row[label],line)}
                columns=[('期末数或本期数',current)]
                if basis=='期末余额':columns.append(('期初数或上期数',previous))
                for key,col in columns:
                    if not row[col]:continue
                    if number(row[col]) is None:
                        result['warnings'].append(f'第{block.page}页{row[label]}：金额无法识别，保留为空');continue
                    fields[key]=_source_field(doc,block,key,row[col],line)
                if not any(k in fields for k in ('期末数或本期数','期初数或上期数')):continue
                rec={'fields':fields,'chunk':block.page,'column_basis':basis,'reader':'financial-table-v1', 'subject_assumed': not bool(company)}
                result['records'].append(rec);segment['records'].append(rec);result['fields'].extend(fields.values())
                if basis == '期末余额' and header[previous] in {'年初余额','年初数'} and re.fullmatch(r'20\d{2}年12月31日',meta['报表期间']['value']) and row[previous] and number(row[previous]) is not None:
                    old=dict(fields)
                    old['期末数或本期数']=_source_field(doc,block,'期末数或本期数',row[previous],line)
                    year=int(meta['报表期间']['value'][:4])-1
                    old['报表期间']={**meta['报表期间'],'value':f'{year}年12月31日','formula':'年末报表年初余额对应上年末','source_fields':[meta['报表期间'],_source_field(doc,block,'列名',header[previous],lines[header_index])]}
                    prior_rec={'fields':old,'chunk':block.page,'column_basis':'上年末','reader':'financial-table-v1'}
                    result['records'].append(prior_rec);segment['records'].append(prior_rec);result['fields'].extend(old.values())
                if basis == '利润同期' and row[previous] and number(row[previous]) is not None:
                    year = re.search(r'(20\d{2})年度', header_raw[previous])
                    current_year = re.match(r'(20\d{2})', meta['报表期间']['value'])
                    if year and current_year and int(year[1]) == int(current_year[1])-1 and re.search(r'(?:12月|12[-./])', meta['报表期间']['value']):
                        old = dict(fields)
                        old['期末数或本期数'] = _source_field(doc,block,'期末数或本期数',row[previous],line)
                        old['报表期间'] = {**_source_field(doc,block,'报表期间',year[1],lines[header_index]), 'value':year[1]+'年12月', 'formula':'上期栏标注年度及本期年报对应上年末', 'source_fields':[meta['报表期间']]}
                        prior_rec={'fields':old,'chunk':block.page,'column_basis':'上年同期','reader':'financial-table-v1'}
                        result['records'].append(prior_rec);segment['records'].append(prior_rec);result['fields'].extend(old.values())
        result['segments'].append(segment)
    # An unsupported header is not a successful zero-field extraction. Let the
    # evidence-checked general extractor try the original text instead.
    return finish(result,doc) if result['records'] else None


def financial_spreadsheet(doc):
    """Reuse table checks while keeping every fact anchored to its original Excel row."""
    from dataclasses import replace
    from .contracts import Block
    from .extraction import _sheet_cells, _source_field, locate
    if not doc.blocks or any(b.method not in {'native_xls','native_xlsx'} for b in doc.blocks):return None
    sheets={}
    for block in doc.blocks:
        sheets.setdefault(block.block_id.split('r')[0],[]).append(block)
    normalized=[];anchors={}
    titles={'资产负债表','利润表','现金流量表'}
    for index,(sheet,blocks) in enumerate(sheets.items(),1):
        rows=[_sheet_cells(b.text,b.method) for b in blocks]
        # One explicitly labelled table per worksheet; additional tables go to general extraction.
        if sum(re.sub(r'\s+','',v) in titles for row in rows for v in row.values())!=1:return None
        header=next((i for i,row in enumerate(rows) if sum(v in {'期末余额','年初余额','期末数','年初数','本年累计金额','本年金额','本月金额','本期金额'} for v in row.values())>=2),None)
        if header is None:return None
        width=max(rows[header]);lines=[];row_anchors={}
        for row,b in zip(rows[:header],blocks[:header]):
            for v in row.values():
                lines.append(re.sub(r'\s+','',v) if re.sub(r'\s+','',v) in titles else v)
        head='\n'.join(lines)
        for pattern in (r'(?:编制单位|单位名称)[：:]\s*(.+?)(?=\s+会企\d+表|\n|$)',
                        r'20\d{2}\s*(?:年|[-./])\s*\d{1,2}(?:\s*月(?:\s*\d{1,2}\s*日)?|\s*[-./]\s*\d{1,2})',
                        r'单位[：:]\s*(万元|千元|元)',r'币种[：:]\s*([^\s|：:]+)',r'报表口径[：:]\s*([^\s|：:]+)',r'人民币|CNY|RMB|美元|USD|港币|HKD|欧元|EUR|日元|JPY'):
            if len({re.sub(r'\s+','',v) for v in re.findall(pattern,head)})>1:return None
        for row,b in zip(rows[header:],blocks[header:]):
            if any(col>width for col in row):return None
            line=' | '.join(row.get(c,'') for c in range(1,width+1))
            lines.append(line);row_anchors.setdefault(line,[]).append(b)
        bid=sheet+'-table';normalized.append(Block(bid,'\n'.join(lines),'native_financial_table',index))
        anchors[bid]=(blocks,row_anchors)
    result=financial_tables(replace(doc,blocks=normalized))
    if result is None:return None
    # Shared metadata objects occur in many records; restore their source once.
    visited=set()
    for segment in result['segments']:
        for item in [*segment['meta'].values(),*[v for r in segment['records'] for v in r['fields'].values()]]:
            if id(item) in visited or item.get('source') in {'missing', 'assumed_borrower'}:continue
            visited.add(id(item));blocks,row_anchors=anchors[item['block_id']]
            matches=row_anchors.get(item['evidence'])
            if matches is None:matches=[b for b in blocks if locate(b.text,item['evidence'])]
            if len(matches)!=1:return None
            block=matches[0];span=locate(block.text,item['value'])
            if not span:return None
            item.update(_source_field(doc,block,item['field'],block.text[span[0]:span[1]],block.text))
    result['reader']='native-financial-spreadsheet-v1'
    return result


def _payroll_pipe_pdf(doc):
    """Read pipe-delimited PDF payroll tables (e.g. from pdfplumber/MinerU)."""
    from .extraction import _source_field
    if not doc.blocks:
        return None
    aliases = {
        '员工姓名': {'姓名', '员工姓名', '职工姓名'},
        '工号': {'工号', '员工编号'},
        '应发工资': {'应发工资', '应发合计', '应发金额'},
        '实发工资': {'实发工资', '实发合计', '实发金额'},
        '部门': {'部门', '所属部门'},
    }
    result = empty_result('M36'); result['name'] = '工资及用工资料'; result['reader'] = 'native-payroll-pdf-v1'
    for seg_idx, block in enumerate(doc.blocks, 1):
        lines = block.text.splitlines()
        schema = {}; meta = {}; records = []; title_companies = []
        for line in lines:
            if not schema:
                m_period = re.search(r'(20\d{2})\s*[年./-]\s*(\d{1,2})\s*月?', line)
                if m_period and '统计期间' not in meta:
                    meta['统计期间'] = _source_field(doc, block, '统计期间', m_period[0], line)
                m_emp = re.search(r'(?:企业名称|公司名称|单位名称|编制单位)[：:]\s*([^\s|]+)', line)
                if m_emp and '企业名称' not in meta:
                    meta['企业名称'] = _source_field(doc, block, '企业名称', m_emp[1].strip(), line)
                if not m_emp:
                    for match in re.finditer(r'[\u3400-\u9fffA-Za-z0-9（）()·]{2,80}?(?:股份有限公司|有限责任公司|有限公司|合伙企业)',line):
                        title_companies.append((match[0],line))
            if '|' not in line:
                continue
            row = cells(line)
            if not schema:
                cand = {}
                for i, cell in enumerate(row):
                    compact_cell = re.sub(r'\s+', '', cell)
                    for key, names in aliases.items():
                        if compact_cell in names and key not in cand.values():
                            cand[i] = key
                if '员工姓名' in cand.values() and any(k in cand.values() for k in ('应发工资', '实发工资')) or (
                    '员工姓名' in cand.values() and any('工资' in c for c in row)
                ):
                    schema = cand
                    companies={name for name,_ in title_companies}
                    if '企业名称' not in meta and len(companies)==1:
                        name=next(iter(companies)); evidence=next(line for value,line in title_companies if value==name)
                        meta['企业名称']=_source_field(doc,block,'企业名称',name,evidence)
                continue
            name_col = next(i for i, k in schema.items() if k == '员工姓名')
            if name_col >= len(row):
                continue
            name = row[name_col].strip()
            if not name or name in {'合计', '总计', '小计', '姓名', '员工姓名'}:
                continue
            if not re.fullmatch(r'[\u4e00-\u9fffA-Za-z·.\s]{2,20}', name):
                continue
            fields = {
                key: _source_field(doc, block, key, row[col].strip(), line)
                for col, key in schema.items()
                if col < len(row) and row[col].strip()
            }
            if '员工姓名' in fields:
                rec = {'fields': fields, 'chunk': seg_idx}
                records.append(rec); result['records'].append(rec); result['fields'].extend(fields.values())
        if records:
            result['segments'].append({'chunk': seg_idx, 'meta': meta, 'records': records})
            for k, item in meta.items():
                result['fields'].append(item); result['meta'].setdefault(k, item)
    if not result['records']:
        return None
    if not any('企业名称' in s['meta'] for s in result['segments']):
        result['warnings'].append('工资表未明确企业全称，员工行已保留，主体须确认后再填报。')
    return finish(result, doc)


def vat_invoice_reader(doc):
    """Deterministic zero-LLM reader for standard Chinese Electronic VAT Invoices (M18)."""
    from .extraction import _source_field
    if not doc.blocks:
        return None
    result = empty_result('M18'); result['name'] = '增值税发票'; result['reader'] = 'native-vat-invoice-v1'
    buyer_re = re.compile(r'购买方信息\s*\|?\s*名称\s*[：:]\s*([^|\n]+?)(?=统一社会信用代码|纳税人识别号|\s*\||\n|$)')
    seller_re = re.compile(r'销售方信息\s*\|?\s*名称\s*[：:]\s*([^|\n]+?)(?=统一社会信用代码|纳税人识别号|\s*\||\n|$)')
    total_re = re.compile(r'（小写）\s*[￥¥]?\s*([0-9]+(?:\.[0-9]{1,2})?)')
    item_re = re.compile(r'\*[^*\n]{1,30}\*([^\s|￥¥\n]{1,40})')
    sum_re = re.compile(r'合\s*计\s*[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)\s*[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)')
    found_any = False
    for seg_idx, block in enumerate(doc.blocks, 1):
        # A block may contain 1 or more invoices separated by "共1页第1页" or "购买方信息"
        chunks = re.split(r'(?=购买方信息\s*\|)', block.text)
        for sub_text in chunks:
            bm = buyer_re.search(sub_text)
            sm = seller_re.search(sub_text)
            if not (bm and sm):
                continue
            found_any = True
            meta = {
                '购买方名称': _source_field(doc, block, '购买方名称', bm.group(1).strip(), bm.group(0)),
                '销售方名称': _source_field(doc, block, '销售方名称', sm.group(1).strip(), sm.group(0)),
            }
            tm = total_re.search(sub_text)
            if tm:
                meta['价税合计'] = _source_field(doc, block, '价税合计', tm.group(1), tm.group(0))
            summ = sum_re.search(sub_text)
            if summ:
                meta['金额'] = _source_field(doc, block, '金额', summ.group(1), summ.group(0))
                meta['税额'] = _source_field(doc, block, '税额', summ.group(2), summ.group(0))
            records = []
            for im in item_re.finditer(sub_text):
                svc = im.group(0).strip()
                rf = {'货物或服务名称': _source_field(doc, block, '货物或服务名称', svc, svc)}
                rec = {'fields': rf, 'chunk': seg_idx}
                records.append(rec); result['records'].append(rec); result['fields'].extend(rf.values())
            result['segments'].append({'chunk': seg_idx, 'meta': meta, 'records': records})
            result['fields'].extend(meta.values())
            for k, v in meta.items():
                result['meta'].setdefault(k, v)
    if not found_any:
        return None
    return finish(result, doc)


def payroll_table(doc):
    """Read explicit employee columns in native spreadsheets or pipe-delimited PDFs."""
    from .extraction import _source_field
    if not doc.blocks or any(b.method not in {'native_xlsx','native_xls'} for b in doc.blocks):
        return _payroll_pipe_pdf(doc)
    result=empty_result('M36');result['name']='工资及用工资料';result['reader']='native-payroll-v1'
    aliases={'员工姓名':{'姓名','员工姓名','职工姓名'},'工号':{'工号','员工编号'},
             '应发工资':{'应发工资','应发合计','应发金额'},'实发工资':{'实发工资','实发合计','实发金额'},
             '部门':{'部门','所属部门'},'证件号码':{'身份证号','身份证号码'}}
    schema={};meta={};sheet=None;segment=None
    for block in doc.blocks:
        current=block.block_id.split('r')[0]
        if current!=sheet:
            sheet=current;schema={};meta={};segment={'chunk':len(result['segments'])+1,'meta':meta,'records':[]};result['segments'].append(segment)
        pairs=[]
        for cell in block.text.split(' | '):
            if '=' not in cell:return None
            coordinate,text=cell.split('=',1)
            col=re.sub(r'\d+$','',coordinate) if block.method=='native_xlsx' else coordinate
            pairs.append((col,text.strip()))
        candidate={col:key for col,text in pairs for key,names in aliases.items() if text in names}
        if '员工姓名' in candidate.values():schema=candidate;continue
        if not schema:
            for col,text in pairs:
                match=re.search(r'(20\d{2})\s*[年./-]\s*(\d{1,2})\s*月?',text)
                if match:meta['统计期间']=_source_field(doc,block,'统计期间',match[0],text)
                employer=re.search(r'(?:企业名称|公司名称|单位名称|编制单位)[：:]\s*([^|]+)',text)
                if employer:meta['企业名称']=_source_field(doc,block,'企业名称',employer[1].strip(),text)
            continue
        values=dict(pairs);name_col=next(c for c,k in schema.items() if k=='员工姓名');name=values.get(name_col,'')
        if name in {'','合计','总计','小计'}:continue
        if not re.fullmatch(r'[\u4e00-\u9fffA-Za-z·.\s]{2,40}',name):return None
        fields={key:_source_field(doc,block,key,values[col],block.text) for col,key in schema.items() if values.get(col) and values[col]!='[unavailable]'}
        record={'fields':fields,'chunk':segment['chunk']};segment['records'].append(record);result['records'].append(record)
        result['fields'].extend(fields.values())
    if not result['records']:return None
    for segment in result['segments']:
        for k,item in segment['meta'].items():result['fields'].append(item);result['meta'].setdefault(k,item)
    if not any('企业名称' in s['meta'] for s in result['segments']):result['warnings'].append('工资表未明确企业全称，员工行已保留，主体须确认后再填报。')
    return finish(result,doc)
