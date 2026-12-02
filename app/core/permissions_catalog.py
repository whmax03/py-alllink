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
两者是「或」关系；同一个平台下允许不同子权限用不同口径（eBay 用国家、亚马逊用文件名）。
"""
from typing import Dict, List, Optional, Tuple


# 平台编码展示名（Shopee 已合并 Lazada，故改名为 Shopee & Lazada）
PLATFORM_LABELS: Dict[str, str] = {
    "金蝶": "金蝶平台",
    "澳霖": "澳霖平台",
    "亚马逊": "亚马逊平台",
    "欧洲速派捷": "欧洲速派捷平台",
    "eBay": "eBay平台",
    "Shopee": "Shopee & Lazada平台",
    "Tiktok": "Tiktok平台",
}

# Shopee 已并入 Lazada：库里历史数据 platform 仍写 Shopee，权限码保持 platform:Shopee 不变，
# 只换展示名。这样已配置的角色不用重新授权，接口过滤逻辑也不用改。
PLATFORM_CODE_ALIASES: Dict[str, str] = {"Lazada": "Shopee"}

# 子权限清单：平台编码 → [(子权限编码, 展示名, 仓库匹配规则)]
PLATFORM_CHILDREN: Dict[str, List[Tuple[str, str, Dict[str, List[str]]]]] = {
    "亚马逊": [
        ("中邮英国", "中邮英国", {"warehouse_type": ["中邮英国"]}),
        ("中邮德国", "中邮德国", {"warehouse_type": ["中邮德国"]}),
        ("VC海外仓德国站", "VC海外仓德国站", {"warehouse_type": ["VC海外仓德国站"]}),
        ("字米美国", "字米美国", {"warehouse_type": ["字米美国"]}),
        ("字米前置转运仓美国", "字米前置转运仓美国", {"warehouse_type": ["字米前置转运仓美国"]}),
    ],
    # 欧洲速派捷目前只有德国一个仓（海外仓/欧洲速派捷/派速捷德国.xls）
    "欧洲速派捷": [
        ("派速捷德国", "派速捷德国", {"warehouse_type": ["派速捷德国"]}),
    ],
    "eBay": [
        # eBay 文件的 warehouse_type 是「AU仓库 / UK仓库」，子权限按国家表述
        ("澳大利亚-AU", "澳大利亚-AU", {"country": ["AU"]}),
        ("英国-UK", "英国-UK", {"country": ["UK"]}),
    ],
    "Shopee": [
        ("菲律宾", "菲律宾", {"country": ["菲律宾"]}),
        ("马来西亚", "马来西亚", {"country": ["马来西亚"]}),
        ("泰国", "泰国", {"country": ["泰国"]}),
        ("印尼", "印尼", {"country": ["印度尼西亚"]}),
    ],
    "Tiktok": [
        ("马来西亚", "马来西亚", {"country": ["马来西亚"]}),
        ("泰国", "泰国", {"country": ["泰国"]}),
    ],
}

# 子权限父节点中文名（权限页分组展示用）
PLATFORM_PARENT_NAME = "库存管理页面"


def normalize_platform(code: str) -> str:
    """平台编码归一：Lazada → Shopee（历史/手填别名兜底）"""
    return PLATFORM_CODE_ALIASES.get(code, code)


def display_platform(platform: str, default: str = "-") -> str:
    """
    平台对外展示名：Shopee 已合并 Lazada，页面统一显示 Shopee & Lazada。
    只影响展示文案，库里 platform 字段和权限码仍是 Shopee（否则要动历史数据+已授权角色）。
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
