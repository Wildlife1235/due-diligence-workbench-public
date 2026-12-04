"""Audited corrections of extracted text. Uploaded source bytes never change."""
import copy
import json


def signature(item):
    return json.dumps({k:item.get(k) for k in ('field','value','evidence','page','block_id','evidence_start','evidence_end')},ensure_ascii=False,sort_keys=True)


def apply_correction(data,correction):
    original=correction['original'];marker=signature(original);count=0
    def visit(value):
        nonlocal count
        if isinstance(value,dict):
            if value.get('field') and signature(value)==marker:
                count+=1
                return {**value,'value':correction['value'],'raw_value':original['value'],
                        'evidence':'原件复核转录：'+correction['value']+'；原OCR摘录：'+str(original.get('evidence','')),
                        'normalization':'原件复核更正；'+correction['reason'],
                        'source_review':{'at':correction['at'],'reason':correction['reason'],'original':original}}
            return {k:visit(v) for k,v in value.items()}
        if isinstance(value,list):return [visit(v) for v in value]
        return value
    return visit(copy.deepcopy(data)),count


def replay_corrections(file,data):
    for correction in file.get('source_corrections',[]):
        if correction.get('sha256')!=file.get('sha256'):continue
        data,count=apply_correction(data,correction)
        if not count:data.setdefault('warnings',[]).append('先前原件复核更正未匹配当前识别位置，请重新核对：'+correction['original']['field'])
    return data
