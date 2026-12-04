"""Evidence-led report composition for the official 50-200万 Word template.

The bank's completed investigation report is a writing standard, not customer
evidence.  This module composes only from verified extraction records, explicit
user input and deterministic calculations.  Fields that depend on intranet
credit/litigation services remain visible integration slots.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from datetime import date
import re
import unicodedata


EXTERNAL_PENDING_FIELDS = {
    "集团限额",
    "是否首贷户",
    "借款人征信情况及不良记录",
    "借款人涉诉情况",
    "实际控制人近24个月征信逾期及涉诉情况",
    "实际控制人主要负债明细及对外担保情况",
    "主要股东征信、涉诉情况",
    "本行担保金额",
    "他行担保金额",
    "其他或有负债",
}

SUBJECT_FIELDS = {
    "M03": {"申请人名称"}, "M04": {"公司名称"}, "M07": {"承租人"},
    "M11": {"account_name", "本方户名", "户名"},
    "M18": {"购买方名称", "销售方名称"}, "M01": {"甲方", "乙方"},
    "M28": {"借款人"}, "M29": {"债务人"},
    "M31": {"申请人或借款人", "客户名称"},
    "M35": {"企业名称"}, "M36": {"企业名称"}, "M39": {"企业名称"},
}


def compact(value) -> str:
    return "".join(unicodedata.normalize("NFKC", str(value or "")).split())


def subject_key(value) -> str:
    """Typography and sentence terminators only; never fuzzy-match entity characters."""
    return compact(value).strip('。；;，,')


def _number(value) -> Decimal | None:
    text=str(value or "").replace(",", "")
    match=re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)", text)
    if not match:
        return None
    try:
        result=Decimal(match.group())
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _file_matches_company(task, file) -> bool:
    """Keep narrative analysis scoped to the borrower named at entry."""
    data=file.get("extraction") or {}
    subject_names=SUBJECT_FIELDS.get(data.get("type_id"))
    if not subject_names:
        return True
    subjects=[compact(item.get("value")) for item in data.get("fields", [])
              if isinstance(item, dict) and item.get("field") in subject_names and item.get("value")]
    if not subjects:
        return data.get("type_id") not in {"M03","M04","M11","M31","M35","M36","M39"}
    company=compact(task.get("company"))
    if company in subjects:
        return True
    anchored=any(
        compact(item.get("value"))==company
        for candidate in task.get("files",[]) if (candidate.get("extraction") or {}).get("type_id") in {"M03","M35"}
        for item in (candidate.get("extraction") or {}).get("fields",[])
        if item.get("field") in {"申请人名称","企业名称"}
    )
    return anchored and any(len(subject)==len(company) and len(company)>=8 and sum(a!=b for a,b in zip(subject,company))==1 for subject in subjects)


def _all_items(task, type_ids=None, names=None, borrower_only=True):
    for file in task.get("files", []):
        if file.get("role") == "reference_output":
            continue
        data=file.get("extraction") or {}
        if type_ids and data.get("type_id") not in type_ids:
            continue
        if borrower_only and not _file_matches_company(task, file):
            continue
        for item in data.get("fields", []):
            if not isinstance(item, dict) or not item.get("value"):
                continue
            if names and item.get("field") not in names:
                continue
            yield {**item, "filename": item.get("filename") or file.get("name", "")}


def _unique_items(items):
    result=[];seen=set()
    for item in items:
        marker=(item.get("filename"),item.get("block_id"),item.get("evidence_start"),item.get("field"),compact(item.get("value")))
        if marker in seen:
            continue
        seen.add(marker);result.append(item)
    return result


def _derived(value: str, evidence, note: str = "") -> dict:
    sources=_unique_items(list(evidence or []))
    if note:
        sources.append({"filename": "系统计算", "evidence": note, "value": value})
    return {"value": value, "source": "derived", "evidence": sources}


def _set(fields, allowed, key, value, evidence=(), note="", overwrite=False):
    if key not in allowed or not str(value or "").strip():
        return
    current=fields.get(key) or {}
    if current.get("value") and not overwrite:
        return
    fields[key]=_derived(str(value).strip(), evidence, note)


def _value(fields, key):
    return str((fields.get(key) or {}).get("value") or "").strip()


def _format_decimal(value: Decimal, places=2):
    quant=Decimal(1).scaleb(-places)
    return format(value.quantize(quant), "f")


def _date_parts(value: str):
    match=re.search(r"(20\d{2})\D{0,3}(\d{1,2})\D{0,3}(\d{1,2})", str(value or ""))
    return match.groups() if match else None


def _id_birth(value: str):
    value=compact(value).upper()
    if not re.fullmatch(r'\d{17}[0-9X]',value):return None
    weights=(7,9,10,5,8,4,2,1,6,3,7,9,10,5,8,4,2);checks='10X98765432'
    if checks[sum(int(n)*w for n,w in zip(value[:17],weights))%11]!=value[-1]:return None
    try:return date(int(value[6:10]),int(value[10:12]),int(value[12:14]))
    except ValueError:return None


def enrich_report_fields(task: dict, fields: dict, allowed: dict) -> tuple[dict, list[str]]:
    """Fill analysis/conclusion fields without introducing unsupported facts."""
    warnings=[]
    company=task.get("company", "")

    birth=_id_birth(_value(fields, "身份证号"))
    if birth:
        report_dates=list(_all_items(task,{"M31"},{"编制日期"}))
        parts=_date_parts(report_dates[0]["value"]) if report_dates else None
        as_of=date(*(int(x) for x in parts)) if parts else date.today()
        age=as_of.year-birth.year-((as_of.month,as_of.day)<(birth.month,birth.day))
        _set(fields,allowed,"年龄",str(age),(fields.get("身份证号") or {}).get("evidence") or [],"按身份证出生日期计算")

    # Business licence description.
    credit=_value(fields, "统一社会信用代码")
    licence_items=list(_all_items(task, {"M03"}, {"申请人名称", "统一社会信用代码"}))
    if credit:
        _set(fields, allowed, "经营证照", f"营业执照（统一社会信用代码：{credit}）", licence_items)

    # Products, customers and operating model from contracts/invoices/licence.
    products=list(_all_items(task, {"M01", "M18"}, {"货物或服务名称"}))
    product_values=list(dict.fromkeys(str(x["value"]).strip() for x in products if str(x["value"]).strip()))[:8]
    if product_values:
        _set(fields, allowed, "主要产品", "、".join(product_values), products)
    counterparties=[]
    for item in _all_items(task, {"M01", "M18"}, {"甲方", "乙方", "购买方名称", "销售方名称"}):
        value=str(item["value"]).strip()
        if value and compact(value)!=compact(company):
            counterparties.append(item)
    customer_names=list(dict.fromkeys(x["value"] for x in counterparties))[:5]
    if customer_names:
        text="合同及发票样本涉及："+"、".join(customer_names[:3])+"；稳定性待全量明细复核。"
        _set(fields, allowed, "前五大客户稳定性", text, counterparties)
    scope=_value(fields, "经营范围")
    main_products=_value(fields, "主要产品")
    if main_products or scope:
        basis=main_products or scope[:180]
        text=f"主要从事{basis}，以合同约定服务内容和结算方式，并以发票及流水核验回款。"
        _set(fields, allowed, "经营模式", text, products+licence_items)

    # Corporate shareholder relation from the paired articles records already
    # written into the template fields.
    shareholder=_value(fields, "主要股东")
    ratio=_value(fields, "股权比例")
    if shareholder and compact(shareholder)!=compact(company):
        _set(fields, allowed, "与借款人有实质经营的关联企业客户名称", shareholder, (fields["主要股东"].get("evidence") or []))
        _set(fields, allowed, "与借款人或实际控制人关系", f"股东（持股{ratio or '比例待核实'}）", (fields["主要股东"].get("evidence") or []))

    # Financial ratios use the official report's deterministic definitions.
    current_assets=_number(_value(fields, "流动资产合计（本期）"))
    current_liabilities=_number(_value(fields, "流动负债合计（本期）"))
    inventory=_number(_value(fields, "存货（本期）"))
    liabilities=_number(_value(fields, "负债合计（本期）"))
    assets=_number(_value(fields, "资产总计（本期）"))
    ratio_evidence=[]
    for key in ("流动资产合计（本期）", "流动负债合计（本期）", "存货（本期）", "负债合计（本期）", "资产总计（本期）"):
        ratio_evidence.extend((fields.get(key) or {}).get("evidence") or [])
    if assets not in {None, Decimal(0)} and liabilities is not None:
        _set(fields, allowed, "资产负债率", _format_decimal(liabilities/assets*100)+"%", ratio_evidence, "负债合计÷资产总计×100%")
    if current_liabilities not in {None, Decimal(0)} and current_assets is not None:
        _set(fields, allowed, "流动比率", _format_decimal(current_assets/current_liabilities), ratio_evidence, "流动资产合计÷流动负债合计")
        if inventory is not None:
            _set(fields, allowed, "速动比率", _format_decimal((current_assets-inventory)/current_liabilities), ratio_evidence, "(流动资产合计-存货)÷流动负债合计")
    financial_bits=[]
    for label,key in (("资产总计","资产总计（本期）"),("负债合计","负债合计（本期）"),("营业收入","营业收入（本期）"),("净利润","净利润（本期）")):
        value=_value(fields,key)
        if value:
            financial_bits.append(f"{label}{value}万元")
    if financial_bits:
        _set(fields, allowed, "主要财务科目", "本期"+"，".join(financial_bits)+"。", ratio_evidence)

    # Bank-flow and turnover cross-check wording stays explicit about coverage.
    bank_files=[f for f in task.get("files",[]) if (f.get("extraction") or {}).get("type_id")=="M11" and _file_matches_company(task,f)]
    complete_totals=[]
    for file in bank_files:
        totals=(file.get("business_checks") or {}).get("totals")
        if totals:
            complete_totals.append((file,totals))
    if complete_totals:
        income=sum((_number(t["income"]) or Decimal(0) for _,t in complete_totals),Decimal(0))
        expense=sum((_number(t["expense"]) or Decimal(0) for _,t in complete_totals),Decimal(0))
        text=f"已校验{len(complete_totals)}个账户流水，收入合计{income}元，支出合计{expense}元。流水收入不直接等同于营业收入。"
        evidence=[{"filename":f.get("name",""),"evidence":"逐笔流水余额和收支汇总校验","value":str(t)} for f,t in complete_totals]
        _set(fields, allowed, "对现金流的分析", text, evidence)
        _set(fields, allowed, "主要结算情况", text, evidence)
    elif bank_files:
        evidence=[{"filename":f.get("name",""),"evidence":"已上传流水，完整性或余额校验待复核","value":"待复核"} for f in bank_files]
        _set(fields, allowed, "对现金流的分析", "已提供银行流水，但当前识别结果未通过完整性和余额校验，收支及平均余额待复核。", evidence)
    revenue=_value(fields, "营业收入（本期）")
    turnover_sources=list(_all_items(task, {"M01", "M18", "M38"}))
    if revenue and turnover_sources:
        types=[]
        for tid,label in (("M01","合同"),("M18","发票"),("M38","纳税申报")):
            if any((f.get("extraction") or {}).get("type_id")==tid for f in task.get("files",[])):
                types.append(label)
        _set(fields, allowed, "营业额交叉检验", f"财务报表显示本期营业收入{revenue}万元；已取得{'、'.join(types)}材料作交叉核验。完整性以全量明细与流水复核结果为准。", turnover_sources+ratio_evidence)

    # Application and conclusion. These are summaries of already selected facts.
    amount=_value(fields, "申请授信额度") or str(task.get("amount_wan", ""))
    purpose=_value(fields, "授信用途_借款人申请")
    term=_value(fields, "期限_借款人申请")
    rate=_value(fields, "利率_借款人申请")
    guarantee=_value(fields, "担保方式_借款人申请")
    application=_value(fields, "申请产品")
    summary_fields=(("授信额度",amount,"申请授信额度"),("授信用途_授信综述",purpose,"授信用途_借款人申请"),
                    ("授信期限",term,"期限_借款人申请"),("利率_授信综述",rate,"利率_借款人申请"),
                    ("担保方式_授信综述",guarantee,"担保方式_借款人申请"))
    for target,value,source in summary_fields:
        if value:
            _set(fields, allowed, target, value, (fields.get(source) or {}).get("evidence") or [])
    renew=any(token in compact(application+purpose) for token in ("续贷","借新还旧"))
    if renew:
        _set(fields, allowed, "续贷", amount, (fields.get("申请授信额度") or {}).get("evidence") or [])
        _set(fields, allowed, "is_续贷", "√", [])
    else:
        _set(fields, allowed, "新增", amount, (fields.get("申请授信额度") or {}).get("evidence") or [])
        _set(fields, allowed, "is_新增", "√", [])
    if "循环" in compact(application):
        _set(fields, allowed, "流动资金循环贷款", amount, (fields.get("申请授信额度") or {}).get("evidence") or [])
    report_dates=list(_all_items(task,{"M31"},{"编制日期"}))
    if report_dates:
        parts=_date_parts(report_dates[0]["value"])
        if parts:
            for key,value in zip(("授信综述_年","授信综述_月","授信综述_日"),parts):
                _set(fields,allowed,key,value,report_dates)
    if amount or purpose:
        text=f"本次申请授信{amount}万元"+(f"，用途为{purpose}" if purpose else "")+"。第一还款来源为企业主营业务回款，需结合完整流水、合同履行及内网征信结果最终确认。"
        _set(fields, allowed, "资金需求测算及还款来源分析", text, [])
        _set(fields, allowed, "本次授信用途", purpose or "待从申请材料确认", [])
    for source,target in (("申请授信额度","授信金额"),("期限_借款人申请","授信结论期限"),("利率_借款人申请","授信结论利率"),("担保方式_借款人申请","授信结论担保方式")):
        if _value(fields,source):
            _set(fields, allowed, target, _value(fields,source), (fields[source].get("evidence") or []))

    guarantee_items=list(_all_items(task, {"M29", "M30"}, {"担保人或反担保人", "担保方式", "保证期间", "担保范围"}))
    guarantors=list(dict.fromkeys(x["value"] for x in guarantee_items if x.get("field")=="担保人或反担保人"))
    pending="企业、实际控制人及主要股东的征信、涉诉、被执行及对外担保信息本地未接入，需在内网查询后完成最终判断。"
    risk_parts=[pending]
    if renew:
        risk_parts.insert(0, "本次为续贷或借新还旧安排，需关注主营业务回款稳定性和持续偿债能力。")
    _set(fields, allowed, "风险分析", "".join(risk_parts), [])
    measures=[]
    if guarantors:
        measures.append("落实"+"、".join(guarantors)+"提供的担保及反担保措施")
    measures.extend(["放款前通过内网完成征信、涉诉和对外担保查询", "核验合同、发票、纳税申报和流水之间的一致性", "贷后跟踪主营业务回款和资金用途"])
    _set(fields, allowed, "风险防控措施", "；".join(measures)+"。", guarantee_items)
    _set(fields, allowed, "详细用信条件", "以审批结论为准；放款前完成内网征信、涉诉及担保核验，落实有效担保和资金用途管理。", guarantee_items)

    # Explicit intranet integration slots. They are values in the draft so the
    # reviewer sees what is pending, while diligence.formal_ready remains false.
    for key in EXTERNAL_PENDING_FIELDS:
        if key in allowed and not _value(fields,key):
            fields[key]={"value":"内网待查询","source":"external_pending","evidence":[]}
    return fields,warnings
