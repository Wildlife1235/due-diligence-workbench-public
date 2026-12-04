"""Report display text; source ids, paths and original names stay in evidence metadata."""
import re

EXTENSION = r'(?:pdf|docx?|wps|xlsx?|csv|txt|png|jpe?g|json)'
DESCRIPTORS = {'资料名称', '资料类型', '文件名称', '文件类型'}


def source_title(name):
    """Hide classification prefixes and generated hashes, not the original-file identity."""
    text = str(name or '')
    text = re.sub(r'^(?:M\d{2}|MIX)_.+?__', '', text)
    text = re.sub(r'__[0-9a-f]{8,64}(?=\.' + EXTENSION + r'$|$)', '', text, flags=re.I)
    return re.sub(r'\.' + EXTENSION + r'$', '', text, flags=re.I) or '原始材料'


def material_excerpt(items):
    return '；'.join(dict.fromkeys(
        f"{i['field']}：{i['value']}" for i in items
        if i['field'] not in DESCRIPTORS and str(i.get('value', '')).strip()))


def report_value(value, filenames=()):
    """Also handles saved review values from reports created before the routing fix."""
    text = str(value) if value is not None else ''
    text = re.sub(r'【[^【】]*[/／][^【】]*\.' + EXTENSION + r'\s*】', '', text, flags=re.I)
    text = re.sub(r'【AgentMate [^】]*】', '', text).replace('【已提取字段】', '')
    text = re.sub(r'(?:^|[；;\n])\s*(?:资料名称|资料类型|文件名称|文件类型)\s*[:：][^；;\n]*', '', text)
    for name in sorted(set(str(n) for n in filenames if n), key=len, reverse=True):
        text = text.replace(name, source_title(name))
    return text.strip('；; \n')
