"""
权限目录：平台 → 子权限（数据中心）的官方清单。

权限页里的「平台」是父节点，「子权限」是平台下的数据中心（仓库组）。
子权限编码统一为 `platform:<平台编码>:<子权限编码>`，数据隔离按「平台 + 子权限」两级生效：

  平台节点 platform:亚马逊          → 该平台下全部子权限
  子权限节点 platform:亚马逊:中邮英国 → 只放行「亚马逊 / 中邮英国」这一组仓库

为什么子权限要落到编码上而不是只做展示：
  权限勾选是逐条存进 role_permissions 的，只改名字不改编码的话，前端勾了子权限
  后端也无从校验，等于没生效。所以这里同时维护「编码 ↔ 仓库匹配规则」。

子权限 → 仓库的映射规则（match）：
  warehouse_type: [..]  按 warehouse.warehouse_type（数据来源文件名）匹配
  country: [..]         按 warehouse.country 匹配
  platform: [..]        按 warehouse.platform 匹配（子权限规则里的兜底口径，如 eBay 国家匹配需配合 platform 限定）
规则内多口径是「或」关系，同时叠加所属平台的限定；同一个平台下允许不同子权限用不同口径。
"""
from typing import Dict, List, Optional, Tuple


# 平台编码展示名（Shopee 已合并 Lazada，故改名为 Shopee & Lazada）
PLATFORM_LABELS: Dict[str, str] = {
    "澳霖金蝶云": "澳霖金蝶云平台",
    "捷顺金蝶云": "捷顺金蝶云平台",
    "亚马逊": "亚马逊平台",
    "eBay": "eBay平台",
    "Shopee": "Shopee & Lazada平台",
    "Tiktok": "Tiktok平台",
}

# 平台编码改名映射：老编码 → 当前编码。
# 金蝶已改名为「澳霖金蝶云」（数据源目录也改成了 澳霖金蝶云库存），
# 老角色手里的 platform:金蝶 靠这里自动归一，不用重新授权。
# 澳霖（即时库存澳霖汇总）已从数据源移除，数据并入 澳霖金蝶云；
# 保留 alias 是为了不让历史的 platform:澳霖 直接失效（归一后等同于澳霖金蝶云）。
# 欧洲速派捷曾独立成平台，现已并回亚马逊（仓库类型仍是「派速捷德国」），
# 老角色手里的 platform:欧洲速派捷 靠这里归一，不用重新授权。
PLATFORM_CODE_ALIASES: Dict[str, str] = {
    "Lazada": "Shopee",
    "金蝶": "澳霖金蝶云",
    "澳霖": "澳霖金蝶云",
    "欧洲速派捷": "亚马逊",
}

# 子权限编码改名映射：老编码 → 当前编码。
# 速派捷德国（用户口径）旧的子权限编码是「派速捷德国」（与 warehouse_type 同名），
# catalog 统一改为「速派捷德国」后，老角色手里的 platform:亚马逊:派速捷德国
# 靠这里归一，不用重新授权。
CHILD_CODE_ALIASES: Dict[str, Dict[str, str]] = {
    "亚马逊": {"派速捷德国": "速派捷德国"},
}


def normalize_child(platform: str, child: str) -> str:
    """子权限编码归一（老编码 → 当前编码）"""
    return CHILD_CODE_ALIASES.get(platform, {}).get(child, child)


# 子权限清单：平台编码 → [(子权限编码, 展示名, 仓库匹配规则)]
PLATFORM_CHILDREN: Dict[str, List[Tuple[str, str, Dict[str, List[str]]]]] = {
    # 国内仓两家公司各自一套金蝶云账，按 warehouse_type（数据来源文件名）区分
    "澳霖金蝶云": [
        ("澳霖金蝶云库存", "澳霖（生活科技）", {"warehouse_type": ["澳霖金蝶云"]}),
    ],
    "捷顺金蝶云": [
        ("捷顺金蝶云库存", "捷顺（旅游制品）", {"warehouse_type": ["捷顺金蝶云"]}),
    ],
    # 亚马逊：中邮英国/中邮德国/VC海外仓德国站/字米美国/字米前置转运仓美国/速派捷德国
    # （速派捷德国已并回亚马逊平台，仓库名义上属「派速捷德国」仓库类型；
    #  子权限展示名用用户口径「速派捷德国」，匹配仍按 warehouse_type=派速捷德国）
    "亚马逊": [
        ("中邮英国", "中邮英国", {"warehouse_type": ["中邮英国"]}),
        ("中邮德国", "中邮德国", {"warehouse_type": ["中邮德国"]}),
        ("VC海外仓德国站", "VC海外仓德国站", {"warehouse_type": ["VC海外仓德国站"]}),
        ("字米美国", "字米美国", {"warehouse_type": ["字米美国"]}),
        ("字米前置转运仓美国", "字米前置转运仓美国", {"warehouse_type": ["字米前置转运仓美国"]}),
        ("速派捷德国", "速派捷德国", {"warehouse_type": ["派速捷德国"]}),  # noqa 用户口径「速派捷德国」，仓库类型仍是 派速捷德国
    ],
    # eBay：仓库维度按国家拆分（AU仓库 / UK仓库）
    "eBay": [
        ("澳大利亚-AU", "澳大利亚-AU", {"country": ["AU"]}),
        ("英国-UK", "英国-UK", {"country": ["UK"]}),
    ],
    # Shopee & Lazada：按国家拆分（子权限编码用国家名，印尼按国家=印度尼西亚匹配）
    "Shopee": [
        ("菲律宾", "菲律宾", {"country": ["菲律宾"]}),
        ("马来西亚", "马来西亚", {"country": ["马来西亚"]}),
        ("泰国", "泰国", {"country": ["泰国"]}),
        ("印尼", "印尼", {"country": ["印度尼西亚"]}),
    ],
    # Tiktok：按国家拆分
    "Tiktok": [
        ("马来西亚", "马来西亚", {"country": ["马来西亚"]}),
        ("泰国", "泰国", {"country": ["泰国"]}),
        ("印尼", "印尼", {"country": ["印度尼西亚"]}),
    ],
}

# 子权限父节点中文名（权限页分组展示用）
PLATFORM_PARENT_NAME = "库存管理页面"


def normalize_platform(code: str) -> str:
    """平台编码归一：Lazada → Shopee、金蝶/澳霖 → 澳霖金蝶云（历史/手填别名兜底）"""
    return PLATFORM_CODE_ALIASES.get(code, code)


def platform_code_variants(platform: str) -> List[str]:
    """
    某平台在库里可能存在的全部历史编码（含自身）。
    用于数据范围过滤：老角色手里还是 platform:金蝶 / platform:澳霖 时，
    归一成 澳霖金蝶云 后，仍要能命中库里 platform=金蝶 的历史仓库行。
    """
    code = normalize_platform(platform)
    variants = [code]
    for old, new in PLATFORM_CODE_ALIASES.items():
        if new == code and old not in variants:
            variants.append(old)
    return variants


def display_platform(platform: str, default: str = "-") -> str:
    """
    平台对外展示名：Shopee 已合并 Lazada、金蝶已改名澳霖金蝶云，页面统一显示新名字。
    只影响展示文案，不改库里 platform 字段（否则要连带迁移历史数据和已授权角色）。
    """
    if not platform:
        return default
    code = normalize_platform(platform)
    label = PLATFORM_LABELS.get(code)
    if not label:
        return platform
    return label[:-2] if label.endswith("平台") else label


def child_code(platform: str, child: str) -> str:
    """子权限权限码，如 platform:亚马逊:中邮英国"""
    return f"platform:{normalize_platform(platform)}:{child}"


def parse_platform_code(code: str) -> Optional[Tuple[str, Optional[str]]]:
    """
    拆解平台类权限码 → (平台, 子权限 or None)。
    platform:亚马逊        → ("亚马逊", None)         平台级（含全部子权限）
    platform:亚马逊:中邮英国 → ("亚马逊", "中邮英国")   子权限级
    非平台权限码 → None
    """
    if not code.startswith("platform:"):
        return None
    parts = code.split(":", 2)
    if len(parts) == 2:
        return normalize_platform(parts[1]), None
    return normalize_platform(parts[1]), parts[2]


def default_permissions() -> List[dict]:
    """
    权限页需要的全部平台/子权限定义（供 init_default_data 落库）。
    顺序即页面展示顺序：平台在前，子权限紧随其后。
    """
    items: List[dict] = []
    for platform, label in PLATFORM_LABELS.items():
        items.append({
            "name": label,
            "code": f"platform:{normalize_platform(platform)}",
            "type": "platform",
            "parent": PLATFORM_PARENT_NAME,
        })
        for child, child_label, _rule in PLATFORM_CHILDREN.get(platform, []):
            items.append({
                "name": child_label,
                "code": child_code(platform, child),
                "type": "platform",
                "parent": f"platform:{normalize_platform(platform)}",
                "description": f"{label} / {child_label}",
            })
    return items
