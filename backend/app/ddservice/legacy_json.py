"""
JSON解析工具，用于将嵌套的JSON结构转换为扁平结构，并处理数组
"""

import logging
import re


# 特殊字段别名，用于处理不同层级/名称冲突的字段
FIELD_ALIASES = {
    "授信结论期限": "八、授信结论.期限",
    "授信结论利率": "八、授信结论.利率",
    "授信结论担保方式": "八、授信结论.担保方式",
    "授信用途_借款人申请": "一、借款人申请授信情况.授信用途",  # 修正字段名差异
    "担保方式_借款人申请": "一、借款人申请授信情况.担保方式",
    "利率_借款人申请": "一、借款人申请授信情况.利率",
    "期限_借款人申请": "一、借款人申请授信情况.期限",  # 补齐：原缺此条，导致 0-50 档 Text6 取空
}

# 特殊数组字段配置：从嵌套 JSON 中按顺序取数组元素
SPECIAL_ARRAY_FIELDS = {
    # 三、借款人经营情况 - 关联企业名称，前三个元素
    "与借款人有实质经营的关联企业客户名称": (
        "三、借款人经营情况",
        "与借款人有实质经营的关联企业客户名称",
        0,
    ),
    "与借款人有实质经营的关联企业客户名称1": (
        "三、借款人经营情况",
        "与借款人有实质经营的关联企业客户名称",
        1,
    ),
    "与借款人有实质经营的关联企业客户名称3": (
        "三、借款人经营情况",
        "与借款人有实质经营的关联企业客户名称",
        2,
    ),
    # 三、借款人经营情况 - 与借款人或实际控制人关系，前两个元素
    "与借款人或实际控制人关系": (
        "三、借款人经营情况",
        "与借款人或实际控制人关系",
        0,
    ),
    "与借款人或实际控制人关系1": (
        "三、借款人经营情况",
        "与借款人或实际控制人关系",
        1,
    ),
    "与借款人或实际控制人关系3": (
        "三、借款人经营情况",
        "与借款人或实际控制人关系",
        2,
    ),
    # 三、借款人经营情况 - 经营情况简述，前两个元素
    "经营情况简述": (
        "三、借款人经营情况",
        "经营情况简述",
        0,
    ),
    "经营情况简述1": (
        "三、借款人经营情况",
        "经营情况简述",
        1,
    ),
    "经营情况简述3": (
        "三、借款人经营情况",
        "经营情况简述",
        2,
    ),
    # 三、借款人经营情况 - 财务情况，前三个元素
    "财务情况": (
        "三、借款人经营情况",
        "财务情况",
        0,
    ),
    "财务情况1": (
        "三、借款人经营情况",
        "财务情况",
        1,
    ),
    "财务情况3": (
        "三、借款人经营情况",
        "财务情况",
        2,
    ),
    "授信情况": (
        "三、借款人经营情况",
        "授信情况",
        0,
    ),
    "授信情况1": (
        "三、借款人经营情况",
        "授信情况",
        1,
    ),
    "授信情况3": (
        "三、借款人经营情况",
        "授信情况",
        2,
    ),
    "与借款人关联交易情况": (
        "三、借款人经营情况",
        "与借款人关联交易情况",
        0,
    ),
    "与借款人关联交易情况1": (
        "三、借款人经营情况",
        "与借款人关联交易情况",
        1,
    ),
    "与借款人关联交易情况3": (
        "三、借款人经营情况",
        "与借款人关联交易情况",
        2,
    ),
    # 二、借款人基本情况 - 主要股东/股权比例，最多前6个
    "主要股东": (
        "二、借款人基本情况",
        "主要股东",
        0,
    ),
    "主要股东1": (
        "二、借款人基本情况",
        "主要股东",
        1,
    ),
    "主要股东2": (
        "二、借款人基本情况",
        "主要股东",
        2,
    ),
    "主要股东3": (
        "二、借款人基本情况",
        "主要股东",
        3,
    ),
    "主要股东4": (
        "二、借款人基本情况",
        "主要股东",
        4,
    ),
    "主要股东5": (
        "二、借款人基本情况",
        "主要股东",
        5,
    ),

    "股权比例": (
        "二、借款人基本情况",
        "股权比例",
        0,
    ),
    "股权比例1": (
        "二、借款人基本情况",
        "股权比例",
        1,
    ),
    "股权比例2": (
        "二、借款人基本情况",
        "股权比例",
        2,
    ),
    "股权比例3": (
        "二、借款人基本情况",
        "股权比例",
        3,
    ),
    "股权比例4": (
        "二、借款人基本情况",
        "股权比例",
        4,
    ),
    "股权比例5": (
        "二、借款人基本情况",
        "股权比例",
        5,
    ),
}


def convert_array_to_text(value):
    """
    将数组转换为文本，数组的所有元素输出为文本

    :param value: 数组值
    :return: 转换后的文本
    """
    if isinstance(value, list):
        # 将所有元素转换为字符串并连接（用空格分隔）
        return ' '.join(str(item) for item in value)
    return value


def flatten_nested_dict(data, parent_key='', separator='.'):
    """
    将嵌套字典扁平化，递归处理所有层级

    :param data: 嵌套字典或值
    :param parent_key: 父级键
    :param separator: 键分隔符
    :return: 扁平化的字典
    """
    items = []

    if isinstance(data, dict):
        for key, value in data.items():
            new_key = f"{parent_key}{separator}{key}" if parent_key else key

            if isinstance(value, dict):
                # 递归处理嵌套字典
                items.extend(flatten_nested_dict(value, new_key, separator).items())
            elif isinstance(value, list):
                # 如果是数组，转换为文本
                text_value = convert_array_to_text(value)
                items.append((new_key, text_value))
            else:
                # 普通值直接添加
                items.append((new_key, value))
    elif isinstance(data, list):
        # 如果顶层就是数组，转换为文本
        text_value = convert_array_to_text(data)
        if parent_key:
            items.append((parent_key, text_value))

    return dict(items)


def build_financial_data_json_200_1000(nested_data, flattened_data):
    """
    专门为 file_mapping_200_1000.py 模板构建资产负债表和 利润表JSON数据

    从嵌套数据中提取所有资产负债表和 利润表相关字段，合并成一个JSON对象

    :param nested_data: 嵌套的JSON数据
    :param flattened_data: 扁平化的JSON数据
    :return: 包含资产负债表和 利润表数据的字典
    """
    financial_json = {
        "资产负债表": {
            "上期时间": "",
            "本期时间": "",
            "上期": {},
            "本期": {},
        },
        " 利润表": {
            "上期时间": "",
            "本期时间": "",
            "上期": {},
            "本期": {},
        },
    }

    # 辅助函数：从扁平数据中查找值
    def find_value(possible_keys):
        """从扁平数据中查找值，支持多种可能的键名"""
        for key in possible_keys:
            if key in flattened_data:
                value = flattened_data[key]
                if isinstance(value, list):
                    return convert_array_to_text(value)
                return value if value is not None else ""
            # 也尝试查找以该key结尾的字段
            for flat_key, flat_value in flattened_data.items():
                if flat_key.endswith(f'.{key}') or flat_key == key:
                    if isinstance(flat_value, list):
                        return convert_array_to_text(flat_value)
                    return flat_value if flat_value is not None else ""
        return ""

    # 提取资产负债表时间
    financial_json["资产负债表"]["上期时间"] = find_value([
        "资产负债表上期时间",
        "资产负债表.上期时间",
        "四、借款人财务情况.资产负债表上期时间"
    ])
    financial_json["资产负债表"]["本期时间"] = find_value([
        "资产负债表本期时间",
        "资产负债表.本期时间",
        "四、借款人财务情况.资产负债表本期时间"
    ])

    # 资产负债表字段映射（上期）
    balance_sheet_fields_previous = {
        "现金及银行存款、微信、支付宝": ["现金及银行存款、微信、支付宝（上期）", "资产负债表.现金及银行存款、微信、支付宝（上期）"],
        "短期贷款": ["短期贷款（上期）", "资产负债表.短期贷款（上期）"],
        "应收账款": ["应收账款（上期）", "资产负债表.应收账款（上期）"],
        "应付账款": ["应付账款（上期）", "资产负债表.应付账款（上期）"],
        "预付账款": ["预付账款（上期）", "资产负债表.预付账款（上期）"],
        "预收账款": ["预收账款（上期）", "资产负债表.预收账款（上期）"],
        "存货": ["存货（上期）", "资产负债表.存货（上期）"],
        "短期私人借款": ["短期私人借款（上期）", "资产负债表.短期私人借款（上期）"],
        "其他流动资产": ["其他流动资产（上期）", "资产负债表.其他流动资产（上期）"],
        "其他短期债务": ["其他短期债务（上期）", "资产负债表.其他短期债务（上期）"],
        "流动资产合计": ["流动资产合计（上期）", "资产负债表.流动资产合计（上期）"],
        "流动负债合计": ["流动负债合计（上期）", "资产负债表.流动负债合计（上期）"],
        "固定资产": ["固定资产（上期）", "资产负债表.固定资产（上期）"],
        "非流动负债合计": ["非流动负债合计（上期）", "资产负债表.非流动负债合计（上期）"],
        "其他资产合计": ["其他资产合计（上期）", "资产负债表.其他资产合计（上期）"],
        "其他负债合计": ["其他负债合计（上期）", "资产负债表.其他负债合计（上期）"],
        "其他经营资产": ["其他经营资产（上期）", "资产负债表.其他经营资产（上期）"],
        "其他非经营资产": ["其他非经营资产（上期）", "资产负债表.其他非经营资产（上期）"],
        "负债合计": ["负债合计（上期）", "资产负债表.负债合计（上期）"],
        "所有者权益合计": ["所有者权益合计（上期）", "资产负债表.所有者权益合计（上期）"],
        "资产总计": ["资产总计（上期）", "资产负债表.资产总计（上期）"],
        "总负债+权益": ["总负债+权益（上期）", "资产负债表.总负债+权益（上期）"],
    }

    # 资产负债表字段映射（本期）
    balance_sheet_fields_current = {
        "现金及银行存款、微信、支付宝": ["现金及银行存款、微信、支付宝（本期）", "资产负债表.现金及银行存款、微信、支付宝（本期）"],
        "短期贷款": ["短期贷款（本期）", "资产负债表.短期贷款（本期）"],
        "应收账款": ["应收账款（本期）", "资产负债表.应收账款（本期）"],
        "应付账款": ["应付账款（本期）", "资产负债表.应付账款（本期）"],
        "预付账款": ["预付账款（本期）", "资产负债表.预付账款（本期）"],
        "预收账款": ["预收账款（本期）", "资产负债表.预收账款（本期）"],
        "存货": ["存货（本期）", "资产负债表.存货（本期）"],
        "短期私人借款": ["短期私人借款（本期）", "资产负债表.短期私人借款（本期）"],
        "其他流动资产": ["其他流动资产（本期）", "资产负债表.其他流动资产（本期）"],
        "其他短期债务": ["其他短期债务（本期）", "资产负债表.其他短期债务（本期）"],
        "流动资产合计": ["流动资产合计（本期）", "资产负债表.流动资产合计（本期）"],
        "流动负债合计": ["流动负债合计（本期）", "资产负债表.流动负债合计（本期）"],
        "固定资产": ["固定资产（本期）", "资产负债表.固定资产（本期）"],
        "非流动负债合计": ["非流动负债合计（本期）", "资产负债表.非流动负债合计（本期）"],
        "其他资产合计": ["其他资产合计（本期）", "资产负债表.其他资产合计（本期）"],
        "其他负债合计": ["其他负债合计（本期）", "资产负债表.其他负债合计（本期）"],
        "其他经营资产": ["其他经营资产（本期）", "资产负债表.其他经营资产（本期）"],
        "其他非经营资产": ["其他非经营资产（本期）", "资产负债表.其他非经营资产（本期）"],
        "负债合计": ["负债合计（本期）", "资产负债表.负债合计（本期）"],
        "所有者权益合计": ["所有者权益合计（本期）", "资产负债表.所有者权益合计（本期）"],
        "资产总计": ["资产总计（本期）", "资产负债表.资产总计（本期）"],
        "负债和所有者权益合计": ["负债和所有者权益合计（本期）", "资产负债表.负债和所有者权益合计（本期）"],
    }

    # 利润表字段映射
    income_statement_fields_previous = {
        "营业收入": ["营业收入（上期）", " 利润表.营业收入（上期）"],
        "减：营业成本": ["减：营业成本（上期）", " 利润表.减：营业成本（上期）"],
        "营业税金及附加": ["营业税金及附加（上期）", " 利润表.营业税金及附加（上期）"],
        "营业费用": ["营业费用（上期）", " 利润表.营业费用（上期）"],
        "管理费用": ["管理费用（上期）", " 利润表.管理费用（上期）"],
        "财务费用": ["财务费用（上期）", " 利润表.财务费用（上期）"],
        "资产减值损失": ["资产减值损失（上期）", " 利润表.资产减值损失（上期）"],
        "加：公允价值变动收益": ["加：公允价值变动收益（上期）", " 利润表.加：公允价值变动收益（上期）"],
        "投资收益": ["投资收益（上期）", " 利润表.投资收益（上期）"],
        "营业利润": ["营业利润（上期）", " 利润表.营业利润（上期）"],
        "加：营业外收入": ["加：营业外收入（上期）", " 利润表.加：营业外收入（上期）"],
        "减：营业外支出": ["减：营业外支出（上期）", " 利润表.减：营业外支出（上期）"],
        "利润总额": ["利润总额（上期）", " 利润表.利润总额（上期）"],
        "减：所得税": ["减：所得税（上期）", " 利润表.减：所得税（上期）"],
        "净利润": ["净利润（上期）", " 利润表.净利润（上期）"],
    }

    income_statement_fields_current = {
        "营业收入": ["营业收入（本期）", " 利润表.营业收入（本期）"],
        "减：营业成本": ["减：营业成本（本期）", " 利润表.减：营业成本（本期）"],
        "营业税金及附加": ["营业税金及附加（本期）", " 利润表.营业税金及附加（本期）"],
        "营业费用": ["营业费用（本期）", " 利润表.营业费用（本期）"],
        "管理费用": ["管理费用（本期）", " 利润表.管理费用（本期）"],
        "财务费用": ["财务费用（本期）", " 利润表.财务费用（本期）"],
        "资产减值损失": ["资产减值损失（本期）", " 利润表.资产减值损失（本期）"],
        "加：公允价值变动收益": ["加：公允价值变动收益（本期）", " 利润表.加：公允价值变动收益（本期）"],
        "投资收益": ["投资收益（本期）", " 利润表.投资收益（本期）"],
        "营业利润": ["营业利润（本期）", " 利润表.营业利润（本期）"],
        "加：营业外收入": ["加：营业外收入（本期）", " 利润表.加：营业外收入（本期）"],
        "减：营业外支出": ["减：营业外支出（本期）", " 利润表.减：营业外支出（本期）"],
        "利润总额": ["利润总额（本期）", " 利润表.利润总额（本期）"],
        "减：所得税": ["减：所得税（本期）", " 利润表.减：所得税（本期）"],
        "净利润": ["净利润（本期）", " 利润表.净利润（本期）"],
    }

    # 提取资产负债表数据（上期）
    for field_name, possible_keys in balance_sheet_fields_previous.items():
        financial_json["资产负债表"]["上期"][field_name] = find_value(possible_keys)

    # 提取资产负债表数据（本期）
    for field_name, possible_keys in balance_sheet_fields_current.items():
        financial_json["资产负债表"]["本期"][field_name] = find_value(possible_keys)

    # 提取 利润表时间
    financial_json[" 利润表"]["上期时间"] = find_value([
        " 利润表上期时间",
        " 利润表.上期时间",
        "四、借款人财务情况. 利润表上期时间"
    ])
    financial_json[" 利润表"]["本期时间"] = find_value([
        "损益本期时间",
        " 利润表.本期时间",
        "四、借款人财务情况.损益本期时间"
    ])

    # 提取 利润表数据（上期）
    for field_name, possible_keys in income_statement_fields_previous.items():
        financial_json[" 利润表"]["上期"][field_name] = find_value(possible_keys)

    # 提取 利润表数据（本期）
    for field_name, possible_keys in income_statement_fields_current.items():
        financial_json[" 利润表"]["本期"][field_name] = find_value(possible_keys)

    return financial_json


def extract_data_by_mapping(nested_data, file_mapping):
    """
    从嵌套的JSON数据中提取数据，根据file_mapping的key来提取

    逻辑：
    1. 将嵌套JSON扁平化
    2. 根据file_mapping中的key提取对应的值
    3. 如果值是数组，转换为文本
    4. 返回 {中文描述：实际数据} 格式的字典

    :param nested_data: 嵌套的JSON数据（字典）
    :param file_mapping: 文件映射关系，格式为 {中文描述：占位符}，如 {"申请人名称": "Text1"}
    :return: 扁平化的数据字典，格式为 {中文描述：实际数据}，如 {"申请人名称": "实际的公司名称"}
    """
    # 首先将嵌套字典扁平化
    flattened_data = flatten_nested_dict(nested_data)

    # 结果字典：{中文描述：实际数据}
    result = {}

    # 检查是否是 file_mapping_200_1000.py 模板（通过检查是否有"资产负债表和 利润表数据（JSON）"字段）
    financial_data_field = "资产负债表和 利润表数据（JSON）"
    is_template_200_1000 = financial_data_field in file_mapping

    # 遍历file_mapping，从扁平化的数据中提取对应的值
    for field_name, placeholder in file_mapping.items():
        # 特殊处理：file_mapping_200_1000.py 模板的资产负债表和 利润表数据合并为JSON
        if field_name == financial_data_field and is_template_200_1000:
            # 构建财务数据JSON对象
            financial_json = build_financial_data_json_200_1000(nested_data, flattened_data)
            result[field_name] = financial_json
            continue

        # 先处理需要按数组元素切分的特殊字段
        if field_name in SPECIAL_ARRAY_FIELDS:
            section_key, array_key, index = SPECIAL_ARRAY_FIELDS[field_name]
            section = nested_data.get("structured_dict",{}).get(section_key, {})
            array_value = section.get(array_key, [])
            value = ""
            if isinstance(array_value, list) and len(array_value) > index:
                elem = array_value[index]
                # 如果元素本身还是数组，转成文本；否则直接使用元素
                if isinstance(elem, list):
                    value = convert_array_to_text(elem)
                else:
                    value = elem

            # 统一转换列表为文本
            if isinstance(value, list):
                value = convert_array_to_text(value)

            result[field_name] = value if value is not None else ""
            continue

        # 尝试多种方式查找字段值
        value = None

        # 优先根据别名查找（解决字段重名或自定义命名）
        # 修复：别名存在但值为空字符串时，应允许回退原字段，避免空别名遮蔽已有内容；
        # 同时保留真实 0/False 等有效但 falsy 的值。
        alias_key = FIELD_ALIASES.get(field_name)
        if alias_key:
            if alias_key in flattened_data:
                value = flattened_data[alias_key]
            else:
                for flat_key, flat_value in flattened_data.items():
                    if flat_key.endswith(f'.{alias_key}') or flat_key == alias_key:
                        value = flat_value
                        break
            if value is None or (isinstance(value, str) and value.strip() == ''):
                value = None

        # 方式1：直接查找（精确匹配）
        if value is None and field_name in flattened_data:
            value = flattened_data[field_name]
        if value is None:
            # 方式2：查找以该字段名结尾的key（如"总览.申请人名称"）
            # 修复：收集所有候选，多个不同非空值时报告冲突，不再静默取第一个。
            candidates = []
            for flat_key, flat_value in flattened_data.items():
                # 如果flat_key以field_name结尾（考虑分隔符）
                if flat_key.endswith(f'.{field_name}') or flat_key == field_name:
                    candidates.append(flat_value)
            non_empty = [v for v in candidates if v is not None and not (isinstance(v, str) and v.strip() == '')]
            unique = []
            for v in non_empty:
                if not any(v == u for u in unique):
                    unique.append(v)
            if unique:
                value = unique[0]
                if len(unique) > 1:
                    logging.warning(f"字段 '{field_name}' 存在多个不同非空值: {unique}，默认取第一个")

        # 如果找到了值，添加到结果中
        if value is not None:
            # 如果值是数组，转换为文本
            if isinstance(value, list):
                value = convert_array_to_text(value)
            result[field_name] = value
        else:
            # 如果找不到，设置为空字符串
            result[field_name] = ''

    return result

SPECIAL_ARRAY_FIELDS.update({"主要股东6": ("二、借款人基本情况", "主要股东", 6), "股权比例6": ("二、借款人基本情况", "股权比例", 6)})
