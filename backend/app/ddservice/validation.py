"""Deterministic business checks. Derived values keep their inputs and formula."""
import calendar
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
import re


def value(fields, key):
    return fields.get(key, {}).get('value', '').strip()


def number(raw):
    text=re.sub(r'[\s,，￥¥]', '', str(raw))
    if text.startswith('(') and text.endswith(')'):text='-'+text[1:-1]
    if not re.fullmatch(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)',text):return None
    try:
        n=Decimal(text)
        return n if n.is_finite() else None
    except InvalidOperation:return None


def period(raw):
    raw=re.sub(r'\s+','',raw)
    m=re.fullmatch(r'(\d{4})[年/.-](\d{1,2})(?:[月/.-](\d{1,2})日?)?月?',raw)
    if not m:return None
    y,mth,day=m.groups()
    try:datetime(int(y),int(mth),int(day or 1))
    except ValueError:return None
    if not 1980<=int(y)<=2100:return None
    return int(y),int(mth),int(day or 1)


def bank_date(raw):
    match=re.fullmatch(r'(\d{4})(?:[-/.年](\d{1,2})[-/.月](\d{1,2})日?|(\d{2})(\d{2}))(?:[ T]?(\d{2}):?(\d{2})(?::?(\d{2}))?)?',raw.strip())
    if not match:return None
    year,month,day,compact_month,compact_day,hour,minute,second=match.groups()
    try:return datetime(int(year),int(month or compact_month),int(day or compact_day),int(hour or 0),int(minute or 0),int(second or 0))
    except ValueError:return None


def bank_checks(data):
    rows=data.get('records',[]);warnings=[];transactions=[]
    for r in rows:
        f=r['fields'];incoming=number(value(f,'in_amount'));outgoing=number(value(f,'out_amount'))
        transactions.append({'income':incoming,'expense':outgoing,'balance':number(value(f,'balance')),
                             'date':value(f,'transaction_date'),'source':f})
    if any(c['field'] in {'bank_name','account_name','account_number','currency'} for c in data.get('conflicts',[])):
        return {'status':'needs_review','warnings':['流水账户或币种冲突，不跨账户计算余额及汇总。'],'row_count':len(rows)}
    dates=[t['date'] for t in transactions]
    keys=[bank_date(d) for d in dates]
    if any(k is None for k in keys):warnings.append('流水含缺失或无效交易日期，暂不输出期间合计。')
    order=None
    if keys and all(k is not None for k in keys):
        changes=[(b>a)-(b<a) for a,b in zip(keys,keys[1:]) if a!=b]
        if data.get('reader')=='native-bank-cells-v1':
            # Original statement order is authoritative within one posting day;
            # transaction time can precede another already-posted transaction.
            days=[k.date() for k in keys]
            if all(a<=b for a,b in zip(days,days[1:])):order=1
            elif all(a>=b for a,b in zip(days,days[1:])):order=-1
        elif changes and len(set(changes))==1:order=changes[0]
    checks=[]
    if order is None and len(rows)>1:warnings.append('流水时间顺序不明确，不能自动用余额修正收支方向。')
    ordered=list(reversed(transactions)) if order==-1 else transactions
    previous=None
    for i,t in enumerate(ordered):
        current=t['balance'];inc=t['income'];out=t['expense']
        if previous is not None and current is not None and inc is not None and out is not None:
            delta=current-previous;expected=inc-out
            if abs(delta-expected)>Decimal('.01'):
                warnings.append('余额变动与收支列不符，保留原值并要求核对。')
                checks.append({'row':i+1,'status':'conflict','balance_change':str(delta),'income_minus_expense':str(expected)})
        previous=current
    # Blank side is not a proven zero: do not quietly total partial amounts.
    currency=value(data.get('meta',{}),'currency')
    if not currency or currency in {'元','万元','未注明','未知'}:warnings.append('流水币种未明确，暂不合计金额。')
    complete=bool(rows) and data.get('coverage',{}).get('complete',False) and all(t['income'] is not None and t['expense'] is not None for t in transactions)
    totals=None
    monthly_summary=None
    if complete and not warnings:
        min_dt=min(keys).date();max_dt=max(keys).date()
        totals={'income':str(sum((t['income'] for t in transactions),Decimal(0))),
                'expense':str(sum((t['expense'] for t in transactions),Decimal(0))),
                'currency':value(data.get('meta',{}),'currency'),
                'period_start':min_dt.isoformat(),'period_end':max_dt.isoformat(),
                'formula':'按原文交易逐行求和，未去重，不等于经营收入或可还款现金流'}
        if totals['currency'].upper() in {'人民币','人民币元','CNY','RMB'}:
            by_month=defaultdict(lambda:{'income':Decimal(0),'expense':Decimal(0),'count':0})
            for t,dt in zip(transactions,keys):
                ym=(dt.year,dt.month)
                by_month[ym]['income']+=t['income']
                by_month[ym]['expense']+=t['expense']
                by_month[ym]['count']+=1
            # A natural month is covered completely when strictly inside [min_dt, max_dt],
            # or starts on day 1 (for min_dt's month) / ends on calendar month-end (for max_dt's month).
            y,m=min_dt.year,min_dt.month
            covered=[]
            while (y,m)<=(max_dt.year,max_dt.month):
                last_day=calendar.monthrange(y,m)[1]
                starts_ok=(y,m)>(min_dt.year,min_dt.month) or min_dt.day==1
                ends_ok=(y,m)<(max_dt.year,max_dt.month) or max_dt.day==last_day
                if starts_ok and ends_ok:
                    covered.append((y,m))
                y,m=(y+1,1) if m==12 else (y,m+1)
            if covered:
                in_sum=sum((by_month[ym]['income'] for ym in covered),Decimal(0))
                out_sum=sum((by_month[ym]['expense'] for ym in covered),Decimal(0))
                n=Decimal(len(covered))
                monthly_summary={
                    'complete_months':[f'{y:04d}-{m:02d}' for y,m in covered],
                    'month_count':len(covered),
                    'avg_in_wan':format((in_sum/n/Decimal(10000)).quantize(Decimal('.01')),'f'),
                    'avg_out_wan':format((out_sum/n/Decimal(10000)).quantize(Decimal('.01')),'f'),
                    'months':{f'{y:04d}-{m:02d}':{'income':str(by_month[(y,m)]['income']),'expense':str(by_month[(y,m)]['expense']),'count':by_month[(y,m)]['count']} for y,m in covered},
                }
    else:warnings.append('缺少明确收支金额或存在校验问题，暂不输出完整流水合计。')
    return {'status':'needs_review' if warnings else 'checked','warnings':list(dict.fromkeys(warnings)),
            'row_count':len(rows),'balance_checks':checks,'totals':totals,'monthly_summary':monthly_summary}


# Only exact-equivalent labels; a single account never fills a broader composite.
SUBJECTS={'流动资产小计':'流动资产合计','非流动资产小计':'非流动资产合计','流动负债小计':'流动负债合计','非流动负债小计':'非流动负债合计','长期负债合计':'非流动负债合计','负债总计':'负债合计','实收资本（或股本）':'实收资本','实收资本(或股本)':'实收资本','应付职工薪酬':'应付工资','应交税费':'应交税金','固定资产账面价值':'固定资产净额',
          '负债及所有者权益总计':'负债和所有者权益合计','负债和所有者权益总计':'负债和所有者权益合计',
          '所有者权益（或股东权益）合计':'所有者权益合计','资产合计':'资产总计',
          '短期借款':'短期贷款','预付款项':'预付账款','预收账款':'预收款项',
          '营业成本':'减：营业成本','税金及附加':'营业税金及附加','销售费用':'营业费用',
          '公允价值变动收益':'加：公允价值变动收益','营业外收入':'加：营业外收入',
          '营业外支出':'减：营业外支出','所得税费用':'减：所得税'}
TEMPLATE_EQUIV={'应交税金':'应交税费','实收资本':'股本'}


def financial_candidates(task, allowed):
    groups=defaultdict(lambda:defaultdict(list));warnings=[];checks=[];candidates=defaultdict(list);date_sources={}
    for file in task['files']:
        if file.get('excluded'): continue
        data=file.get('extraction',{})
        if data.get('type_id')!='M39' or data.get('coverage',{}).get('complete') is False:continue
        for rec in data.get('records',[]):
            f=rec['fields'];company=value(f,'企业名称');title=value(f,'报表名称');date=value(f,'报表期间')
            # Every row needs its own table context. Never borrow a conflicting global header.
            from .report_logic import subject_key
            assumed = not company and rec.get('subject_assumed') is True and (f.get('企业名称') or {}).get('source') == 'assumed_borrower'
            if not assumed and (not company or subject_key(company)!=subject_key(task['company'])):
                warnings.append('财务行主体缺失或与申请企业不同，未回填。');continue
            kind='资产负债表' if re.sub(r'\s+','',title)=='资产负债表' else '利润表' if re.sub(r'\s+','',title) in {'利润表','损益表'} else None
            key=period(date);unit=value(f,'单位');currency=value(f,'币种');scope=value(f,'报表口径')
            unit_only=(currency=='未注明' and rec.get('reader') in {'financial-table-v1', 'financial-focused-v1'})
            if not kind or not key or unit not in {'元','千元','万元'} or (currency not in {'人民币','CNY','RMB'} and not unit_only) or not scope:
                warnings.append('财务行缺少明确的表名、期间、口径、人民币币种或金额单位，未回填。');continue
            if scope=='材料未注明':warnings.append('财务报表未标注单体/合并口径，已保留候选值供人工核对。')
            if unit_only:warnings.append('财务报表仅注明元，按原单位换算为万元；币种未注明，需人工核实，不跨币种合并。')
            subject=value(f,'报表项目')
            subject=re.sub(r'^[一二三四五六七八九十0-9→\-—·•]*[、．.]','',subject)
            subject=re.sub(r'^(?:加|减)[：:]','',subject)
            subject=re.sub(r'（(?:亏损|净亏损|损失|亏损总额)以.*$','',subject)
            if subject.startswith('净利润'):subject='净利润'
            elif subject.startswith('所有者权益（或股东权益'):subject='所有者权益合计'
            elif subject.startswith('负债和所有者权益（或股'):subject='负债和所有者权益合计'
            subject=SUBJECTS.get(subject,subject)
            amount=number(value(f,'期末数或本期数'))
            if amount is None:continue
            factor={'元':Decimal('0.0001'),'千元':Decimal('.1'),'万元':Decimal(1)}[unit]
            converted=amount*factor
            item={**f['期末数或本期数'],'value':format(converted.quantize(Decimal('.01')),'f'),
                  'raw_value':value(f,'期末数或本期数'),'unit':'万元','exact_value_wan':str(converted), 'subject_assumed': assumed,
                  'formula':f'原值 × {factor}，{unit}转万元，报告显示保留2位小数','source_fields':list(f.values())}
            group_key=(kind,key,scope,currency)
            groups[group_key][subject].append(item)
            date_sources.setdefault(group_key,{**f['报表期间'], 'subject_assumed': assumed})
    for kind in ('资产负债表','利润表'):
        subset=[g for g in groups if g[0]==kind]
        scopes={(g[2],g[3]) for g in subset}
        if len(scopes)>1:
            warnings.append(kind+'同时包含多种报表口径，请选择口径后再回填。');continue
        # Most recent explicit date per year, at most three years. No invented dates.
        years={}
        for g in subset:
            year=g[1][0]
            if year not in years or g[1]>years[year][1]:years[year]=g
        for g,label in zip(sorted(years.values(),key=lambda g:g[1],reverse=True),('本期','上期','上两期')):
            subject_values=groups[g]
            date_field=kind+'日期（'+label+'）'
            if date_field not in allowed and label=='本期':date_field=kind+'日期'
            if date_field not in allowed and label=='上两期':date_field=kind+'日期（上上期）'
            if date_field in allowed:candidates[date_field].append({**date_sources[g],'field':date_field})
            cash_target='现金及银行存款、微信、支付宝（'+label+'）'
            if cash_target not in allowed and label=='本期':cash_target='现金及银行存款、微信、支付宝'
            if kind=='资产负债表' and cash_target in allowed and '现金及银行存款、微信、支付宝' not in subject_values and '货币资金' in subject_values:
                hint='按财报「货币资金」科目填入；如存在未入报表微信/支付宝余额，请客户经理核实调整'
                candidates[cash_target].extend({**item,'review_hint':hint} for item in subject_values['货币资金'])
            for subject,items in subject_values.items():
                alt=TEMPLATE_EQUIV.get(subject)
                target=subject+'（'+label+'）'
                alt_target=(alt+'（'+label+'）') if alt else None
                if target in allowed:candidates[target].extend(items)
                elif alt_target and alt_target in allowed:candidates[alt_target].extend(items)
                elif label=='本期' and subject in allowed:candidates[subject].extend(items)
                elif label=='本期' and alt and alt in allowed:candidates[alt].extend(items)
            if kind=='资产负债表':
                amounts={k:number(v[0].get('exact_value_wan',v[0]['value'])) for k,v in subject_values.items() if len({i.get('exact_value_wan',i['value']) for i in v})==1}
                keys=['资产总计','负债合计','所有者权益合计']
                if all(k in amounts for k in keys):
                    diff=amounts[keys[0]]-amounts[keys[1]]-amounts[keys[2]]
                    passed=abs(diff)<=Decimal('.000001')
                    checks.append({'period':date_sources[g]['value'],'check':'资产总计 = 负债合计 + 所有者权益合计','difference_wan':str(diff),'status':'pass' if passed else 'conflict'})
                    if not passed:warnings.append(date_sources[g]['value']+'资产负债平衡校验不通过，原值保留。')
    return dict(candidates),list(dict.fromkeys(warnings)),checks


def cashflow_candidates(task):
    """Extract borrower-scoped, unit-converted cashflow statement highlights from M39/M22."""
    from .report_logic import subject_key
    groups=defaultdict(dict);date_sources={}
    key_subjects={
        '经营活动产生的现金流量净额':'经营活动产生的现金流量净额',
        '经营活动现金流量净额':'经营活动产生的现金流量净额',
        '投资活动产生的现金流量净额':'投资活动产生的现金流量净额',
        '投资活动现金流量净额':'投资活动产生的现金流量净额',
        '筹资活动产生的现金流量净额':'筹资活动产生的现金流量净额',
        '筹资活动现金流量净额':'筹资活动产生的现金流量净额',
        '现金及现金等价物净增加额':'现金及现金等价物净增加额',
        '现金净增加额':'现金及现金等价物净增加额',
    }
    for file in task.get('files',[]):
        if file.get('excluded') or file.get('role')=='reference_output' or file.get('duplicate_of') is not None or file.get('status') in {'failed','interrupted'}:
            continue
        data=file.get('extraction') or {}
        tid=data.get('type_id')
        if tid not in {'M39','M22'} or data.get('coverage',{}).get('complete') is False:
            continue
        meta=data.get('meta') or {}
        for rec in data.get('records',[]):
            f=rec.get('fields') or {}
            company=value(f,'企业名称') or value(meta,'企业名称')
            assumed = not company and rec.get('subject_assumed') is True and (f.get('企业名称') or {}).get('source') == 'assumed_borrower'
            if not assumed and (not company or subject_key(company)!=subject_key(task.get('company'))):
                continue
            title=re.sub(r'\s+','',value(f,'报表名称') or value(meta,'报表名称') or ('现金流量表' if tid=='M22' else ''))
            if title!='现金流量表':
                continue
            raw_date=value(f,'报表期间') or value(meta,'报表期间')
            key=period(raw_date)
            unit=value(f,'单位') or value(meta,'单位')
            currency=value(f,'币种') or value(meta,'币种')
            scope=value(f,'报表口径') or value(meta,'报表口径') or '材料未注明'
            unit_only=(currency=='未注明' and rec.get('reader') in {'financial-table-v1', 'financial-focused-v1'})
            if not key or unit not in {'元','千元','万元'} or (currency not in {'人民币','CNY','RMB'} and not unit_only):
                continue
            raw_subj=value(f,'报表项目') or value(f,'项目')
            clean_subj=re.sub(r'^[一二三四五六七八九十0-9→\-—·•]*[、．.]','',re.sub(r'\s+','',raw_subj))
            clean_subj=re.sub(r'（(?:净流出|减少|亏损)以.*$','',clean_subj)
            canonical=key_subjects.get(clean_subj)
            if not canonical:
                continue
            amt_field=f.get('期末数或本期数') or f.get('本期金额')
            if not amt_field:
                continue
            amount=number(amt_field.get('value',''))
            if amount is None:
                continue
            factor={'元':Decimal('0.0001'),'千元':Decimal('.1'),'万元':Decimal(1)}[unit]
            converted=amount*factor
            item={**amt_field,'filename':amt_field.get('filename') or file.get('name',''),'file_id':amt_field.get('file_id') or file.get('id'),
                  'value':format(converted.quantize(Decimal('.01')),'f'),
                  'raw_value':amt_field.get('value',''),'unit':'万元', 'subject_assumed': assumed,
                  'formula':f'现金流量表原值 × {factor}，{unit}转万元（保留2位小数）',
                  'source_fields':[v for v in f.values() if isinstance(v,dict)]}
            gkey=(key,scope,currency)
            groups[gkey].setdefault(canonical,[]).append(item)
            date_sources.setdefault(gkey,raw_date)
    if not groups:
        return None
    latest=max(groups,key=lambda g:g[0])
    chosen={}
    evidence=[]
    for subj,items in groups[latest].items():
        vals={i['value'] for i in items}
        if len(vals)==1:
            chosen[subj]=items[0]['value']
            evidence.extend(items)
    if not chosen:
        return None
    return {'period':date_sources[latest],'items':chosen,'evidence':evidence}


def generation_blockers(task):
    """Block a draft only when no trustworthy borrower anchor is available.

    A failed optional file must not hold every other document hostage.  Missing
    formal evidence is reported by the diligence checklist; it keeps the Word
    marked as a draft but does not prevent the reviewer from producing it.
    """
    if task.get('status') in {'queued','processing'}:
        return ['材料仍在处理中']
    verified=[]
    for file in task.get('files', []):
        if file.get('excluded'): continue
        extraction=file.get('extraction') or {}
        coverage=extraction.get('coverage') or {}
        if (extraction.get('fields') and extraction.get('business_field_count',1)>0
                and coverage.get('complete') is True and not extraction.get('failed_chunks')):
            verified.append(file)
    if not verified:
        partial=sum(len((f.get('extraction') or {}).get('fields') or []) for f in task.get('files',[]) if not f.get('excluded'))
        if partial:
            return ['已提取部分原文证据，但材料解析或抽取尚未完整，请补全失败部分后再生成报告']
        return ['没有任何可验证的材料字段，暂不能生成报告']
    assessment=task.get('diligence') or {}
    identity=assessment.get('identity_check') or {}
    if identity.get('status')=='mismatch':
        details='、'.join(f"{x.get('file')}识别为{x.get('name')}" for x in identity.get('mismatches',[]))
        return ['入口客户名称与主体材料不一致：'+details+'；请更正客户名称或移除错误材料']
    if assessment and not assessment.get('draft_ready'):
        return ['缺少可核验的借款主体材料（营业执照或企业概况），暂不能生成报告']
    return []
