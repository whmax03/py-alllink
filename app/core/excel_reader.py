"""
Excel 读取服务 — 读取 ERP 数据源目录下的所有库存 Excel 文件，适配新表结构。

数据源路径: C:\\Users\\Administrator\\Desktop\\ERP数据源
  ├── 国内仓/
  │   ├── 即时库存澳霖汇总/即时库存澳霖汇总.xlsx   (澳霖国内仓)
  │   └── 金蝶/金蝶.xlsx                          (金蝶国内仓)
  └── 海外仓/
      ├── Shopee/  (印尼.xls/泰国.xlsx/菲律宾.xlsx/马来.xlsx)
      ├── Tiktok/  (泰国库存.xlsx/马来库存.xlsx)
      ├── eBay/    (AU仓库.xlsx/UK仓库.xlsx)
      └── 亚马逊/  (VC海外仓德国站/中邮德国/中邮英国/字米前置转运仓美国/字米美国/派速捷德国)

国内仓与海外仓数据结构完全一致：
  {warehouse: {name, code, type, platform, country, warehouse_type},
   sku, name_cn, name_en, spec, barcode, product_code,
   stock_qty, available_qty, frozen_qty, outbound_qty, inbound_qty,
   inbound_ids?, raw_data}
"""
import os
import logging
import openpyxl
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional

logger = logging.getLogger(__name__)

# 数据源根目录
ERP_DATA_SOURCE = r"C:\Users\Administrator\Desktop\ERP数据源"


# ========== 工具函数 ==========

def _safe_get(row, idx):
    """安全取值"""
    if idx < len(row) and row[idx] is not None:
        val = row[idx]
        if isinstance(val, str):
            return val.strip()
        return val
    return None


def _to_float(val) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def _to_str(val) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


# 入库时间可能出现的几种格式（字米美国是 YYYY-MM-DD，Shopee 印尼带时分秒）
_INBOUND_TIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d",
)


def _to_datetime(val) -> Optional[datetime]:
    """
    把源表里的「入库时间」单元格解析成 datetime。

    容错原则：解析不出来就返回 None，绝不抛异常 ——
    单个单元格格式异常不应该让整批导入失败（导入是批量操作，一条坏数据不能拖垮全局）。
    额外处理：
      - Excel 可能把它读成 datetime 对象（openpyxl 对真日期单元格就是这样）→ 直接用
      - Excel 日期序列号（float，如 45000）→ 按 1899-12-30 起算转换
      - 字符串带多余空白 / 全角空格 → 先清洗再解析
    """
    if val is None or isinstance(val, bool):
        return None

    # 真日期单元格：openpyxl 直接给 datetime
    if isinstance(val, datetime):
        return val

    # Excel 日期序列号（float/int）：1900 日期系统以 1899-12-30 为基准
    if isinstance(val, (int, float)):
        try:
            if 1 <= float(val) <= 2958465:  # 合法 Excel 日期范围
                return datetime(1899, 12, 30) + timedelta(days=float(val))
        except (ValueError, OverflowError):
            return None
        return None

    s = str(val).strip().replace("\u3000", " ").replace(" ", " ")
    if not s:
        return None
    for fmt in _INBOUND_TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _read_excel(file_path: str) -> List[tuple]:
    """读取 Excel 文件所有行（支持 .xlsx），返回 (header, data_rows) 的列表"""
    if file_path.endswith(".xls"):
        # .xls 格式需要 xlrd
        import xlrd
        wb = xlrd.open_workbook(file_path)
        sheet = wb.sheet_by_index(0)
        rows = []
        for r in range(sheet.nrows):
            rows.append(tuple(sheet.cell_value(r, c) for c in range(sheet.ncols)))
        return rows
    else:
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        rows = list(ws.iter_rows(values_only=True))
        wb.close()
        return rows


def _read_excel_sheets(file_path: str, names: Optional[List[str]] = None) -> Dict[str, List[tuple]]:
    """
    读取 Excel 中所有 Sheet（或指定的几个），返回 {sheet名: [行元组, ...]}。

    只读模式必须遍历 wb.worksheets —— 用 wb[名字] 会让 openpyxl 在建索引时
    把整个工作簿实体化，read_only 的流式读取优势就没了。
    """
    if not file_path.endswith(".xlsx"):
        # .xls 由 xlrd 走另一条路径，这里只处理 xlsx
        return {}
    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    try:
        sheets = {}
        for ws in wb.worksheets:
            if names and ws.title not in names:
                continue
            sheets[ws.title] = list(ws.iter_rows(values_only=True))
        return sheets
    finally:
        wb.close()


def _parse_rows(rows: list, expected_header_len: int = None) -> List[dict]:
    """将行数据解析为 list[dict]，第一行为表头"""
    if not rows:
        return []
    header = rows[0]
    result = []
    for row in rows[1:]:
        if all(cell is None or str(cell).strip() == "" for cell in row):
            continue
        d = {}
        for idx, h in enumerate(header):
            if h is None:
                continue
            key = str(h).strip()
            d[key] = _safe_get(row, idx)
        result.append(d)
    return result


def _group_by_sku_merged(parsed: List[dict], key_field: str = "sku") -> List[dict]:
    """
    合并「纵向展开」型表格：同一 SKU 因多个入库批次占多行时，
    续行仅包含批次信息（入库ID/入库时间），业务字段为空。

    返回: 每条记录一个 SKU，附带
      _inbound_ids    — 入库ID 字符串列表
      _inbound_times  — 入库时间字符串列表
      _raw_rows       — 原始所有行的字段列表（供 raw_data 完整保留）
    """
    groups: List[dict] = []
    for d in parsed:
        sku = _to_str(d.get(key_field))
        if sku:
            # 新 SKU 起始行
            g = dict(d)
            g["_inbound_ids"] = []
            g["_inbound_times"] = []
            g["_raw_rows"] = [dict(d)]
            inbound_id = _to_str(d.get("入库ID"))
            if inbound_id:
                g["_inbound_ids"].append(inbound_id)
                g["_inbound_times"].append(_to_str(d.get("入库时间")) or "")
            groups.append(g)
        elif groups:
            # 续行：把批次信息追加到上一个 SKU
            g = groups[-1]
            g["_raw_rows"].append(dict(d))
            inbound_id = _to_str(d.get("入库ID"))
            if inbound_id:
                g["_inbound_ids"].append(inbound_id)
                g["_inbound_times"].append(_to_str(d.get("入库时间")) or "")
                # 续行若带有库存数，取第一个非空值补充（部分表续行才有库存）
                for f in ("库存", "库存总数"):
                    if not g.get(f) and d.get(f) is not None:
                        g[f] = d.get(f)
                        break
    return groups


def pick_inbound_time(rows: List[dict],
                      time_field: str = "入库时间",
                      qty_fields: tuple = ("库存", "库存总数")) -> Optional[datetime]:
    """
    从「纵向展开」的多个批次行里挑一个入库时间作为该库存行的代表值。

    取值规则（有货优先）：
      1. 优先取「库存 > 0」的批次里入库最早的那个 —— 这才是真正压仓、最该被关注的那批
      2. 若所有批次库存都是 0（已全部售罄），退化为取全部批次里入库最早的
      3. 一个可解析的入库时间都没有 → None

    为什么不用「最新批次」：最新批次往往刚进仓、还没开始压货，
    用它排序会让「压了一年的老库存」看起来像新货，失去排序意义。

    rows: 原始批次行列表（每行含 入库时间 与 库存 字段，续行业务字段为空属正常）
    """
    parsed = []  # [(datetime, qty)]
    for row in rows:
        if not isinstance(row, dict):
            continue
        dt = _to_datetime(row.get(time_field))
        if dt is None:
            continue
        qty = None
        for f in qty_fields:
            if row.get(f) is not None and str(row.get(f)).strip() != "":
                qty = _to_float(row.get(f))
                if qty is not None:
                    break
        parsed.append((dt, qty or 0))

    if not parsed:
        return None

    in_stock = [dt for dt, qty in parsed if qty > 0]
    return min(in_stock) if in_stock else min(dt for dt, _ in parsed)


# ========== 字米前置转运仓：明细 Sheet 按 (sku, 货架) 回填 ==========

def _norm_key(val) -> str:
    """
    匹配键归一化：去空白、统一大写。

    sku 在不同文件里大小写可能不一致（ALUS-FS01-1 / alus-fs01-1），
    货架号也可能带空格；不归一化会出现「明明有却匹配不上」。
    """
    s = _to_str(val)
    if not s:
        return ""
    return "".join(s.split()).upper()


def build_detail_index(detail_parsed: List[dict]) -> Dict[tuple, dict]:
    """
    把「库存明细信息」Sheet 按 (sku, 货架) 聚合成索引。

    **严格按源表原样保留，不做任何去重/折叠。**
    源表一个 (sku, 货架) 组合平均 18 行、最多 820 行，其中绝大多数是九个字段完全相同的
    重复行（ERP 导出时的笛卡尔积）。业务上确认「源表给什么就存什么」，
    所以这里逐行保留，行序也与源表一致（不做排序），便于回溯原始 Excel。

    注意：因此一条库存的 raw_data.rows 可能很大（极端 130KB），
    raw_data 列的字段类型必须能容纳（MySQL LONGTEXT），且列表接口绝不能整行返回。

    返回: {(SKU归一化, 货架归一化): {"rows": [...], "inbound_ids": [...]}}
    """
    buckets: Dict[tuple, dict] = {}
    for d in detail_parsed:
        sku_key = _norm_key(d.get("sku"))
        shelf_key = _norm_key(d.get("货架"))
        if not sku_key:
            continue
        bucket = buckets.setdefault((sku_key, shelf_key), {"rows": []})
        bucket["rows"].append({
            "入库ID": _to_str(d.get("入库ID")),
            "箱唛号": _to_str(d.get("箱唛号")),
            "sku": _to_str(d.get("sku")),
            "产品数量": _to_str(d.get("产品数量")),
            "产品代码": _to_str(d.get("产品代码")),
            "状态": _to_str(d.get("状态")),
            "货架": _to_str(d.get("货架")),
            "入库时间": _to_str(d.get("入库时间")),
            "存放天数": _to_str(d.get("存放天数")),
        })
    return buckets


def _build_detail_index_from_sheets(sheets: Dict[str, List[tuple]]) -> Dict[tuple, dict]:
    """
    从已读出的所有 Sheet 里找到「库存明细信息」并建索引。

    识别方式看表头而不是看名字：只要某个 Sheet 同时含 入库ID / sku / 货架 / 入库时间
    就当作明细表 —— 客户换个 Sheet 名（「库存明细」「明细信息」）也不用改代码。
    """
    if not sheets:
        return {}
    first_name = next(iter(sheets))
    for name, rows in sheets.items():
        if name == first_name or not rows:
            continue
        header = {_to_str(h) for h in rows[0] if h is not None}
        if {"入库ID", "sku", "货架", "入库时间"} <= header:
            parsed = _parse_rows(rows)
            index = build_detail_index(parsed)
            logger.info("明细 Sheet「%s」: %d 行 → %d 个 (sku,货架) 组合",
                        name, len(parsed), len(index))
            return index
    return {}


def _pick_from_detail(bucket: dict) -> dict:
    """
    从明细批次里取出入库ID列表与代表入库时间。

    入库ID 按出现顺序去重 —— 这里只做「列表去重」用于展示批次号，
    源表行本身仍原样保留在 raw_data.rows 里（不去重）。
    """
    rows = bucket.get("rows") or []
    inbound_ids = []
    seen = set()
    for r in rows:
        iid = r.get("入库ID")
        if iid and iid not in seen:
            seen.add(iid)
            inbound_ids.append(iid)
    times = [r.get("入库时间") or "" for r in rows if r.get("入库ID") or r.get("入库时间")]
    return {
        "inbound_ids": inbound_ids,
        "inbound_times": times,
        "inbound_at": pick_inbound_time(rows, qty_fields=("产品数量",)),
    }


# ========== 国内仓 ==========

def read_domestic_inventory() -> List[Dict[str, Any]]:
    """
    读取国内仓目录下所有子文件夹的 Excel 文件。
    每个子文件夹名作为 platform（如 "即时库存澳霖汇总" / "金蝶"），
    文件名（不含扩展名）作为 warehouse_type。

    支持两种表头格式：
    - 澳霖格式: 物料编码 | 物料名称 | 规格型号 | 计划跟踪号 | 仓库名称 | 库存主单位 | 库存量(主单位)
    - 金蝶格式: 物料编码 | 物料名称 | 规格型号 | 计划跟踪号 | 仓库名称 | 批号 | 库存主单位 |
                库存量(主单位) | 可用量(主单位) | 库存状态 | ... | 条码 | CDC

    返回与海外仓完全一致的 inventory 行格式。
    """
    base = os.path.join(ERP_DATA_SOURCE, "国内仓")
    result = []

    for sub_dir in os.listdir(base) if os.path.isdir(base) else []:
        sub_path = os.path.join(base, sub_dir)
        if not os.path.isdir(sub_path):
            continue
        platform = sub_dir  # 子文件夹名作为 platform

        for fname in os.listdir(sub_path):
            if not fname.endswith((".xlsx", ".xls")):
                continue
            if fname.startswith("~$"):
                continue
            file_path = os.path.join(sub_path, fname)
            wh_type = os.path.splitext(fname)[0]
            logger.info("读取国内仓/%s: %s", sub_dir, fname)

            rows = _read_excel(file_path)
            parsed = _parse_rows(rows)
            if not parsed:
                continue

            first = parsed[0]

            if "可用量(主单位)" in first:
                # 金蝶格式 — 含可用量、条码等额外字段
                for d in parsed:
                    material_code = _to_str(d.get("物料编码"))
                    # 跳过合计行
                    if material_code and "合计" in material_code:
                        continue
                    # 跳过空行
                    if not material_code and not d.get("物料名称"):
                        continue

                    warehouse_name = _to_str(d.get("仓库名称")) or "国内仓"
                    barcode = _to_str(d.get("条码"))
                    result.append({
                        "warehouse": {
                            "name": f"金蝶-{warehouse_name}",
                            "code": warehouse_name,
                            "type": "domestic",
                            "platform": "金蝶",
                            "country": "中国",
                            "warehouse_type": wh_type,
                        },
                        "sku": material_code,
                        "name_cn": _to_str(d.get("物料名称")),
                        "name_en": None,
                        "spec": _to_str(d.get("规格型号")),
                        "barcode": barcode,
                        "product_code": None,
                        "stock_qty": _to_float(d.get("库存量(主单位)")) or 0,
                        "available_qty": _to_float(d.get("可用量(主单位)")) or 0,
                        "frozen_qty": 0,
                        "outbound_qty": 0,
                        "inbound_qty": 0,
                        "raw_data": {k: _to_str(v) for k, v in d.items()},
                    })
            else:
                # 澳霖格式 — 基础字段
                for d in parsed:
                    material_code = _to_str(d.get("物料编码"))
                    if material_code and "合计" in material_code:
                        continue
                    if not material_code and not d.get("物料名称"):
                        continue

                    warehouse_name = _to_str(d.get("仓库名称")) or "国内仓"
                    result.append({
                        "warehouse": {
                            "name": f"澳霖-{warehouse_name}",
                            "code": warehouse_name,
                            "type": "domestic",
                            "platform": "澳霖",
                            "country": "中国",
                            "warehouse_type": wh_type,
                        },
                        "sku": material_code,
                        "name_cn": _to_str(d.get("物料名称")),
                        "name_en": None,
                        "spec": _to_str(d.get("规格型号")),
                        "barcode": None,
                        "product_code": None,
                        "stock_qty": _to_float(d.get("库存量(主单位)")) or 0,
                        "available_qty": _to_float(d.get("库存量(主单位)")) or 0,
                        "frozen_qty": 0,
                        "outbound_qty": 0,
                        "inbound_qty": 0,
                        "raw_data": {k: _to_str(v) for k, v in d.items()},
                    })

    logger.info("国内仓读取完成: %d 条", len(result))
    return result


# ========== 海外仓 — eBay ==========

def read_ebay_inventory() -> List[Dict[str, Any]]:
    """读取 eBay AU/UK 仓库文件"""
    base = os.path.join(ERP_DATA_SOURCE, "海外仓", "eBay")
    result = []

    for fname in os.listdir(base) if os.path.isdir(base) else []:
        if not fname.endswith(".xlsx"):
            continue
        file_path = os.path.join(base, fname)
        # 跳过 Excel 临时文件
        if fname.startswith("~$"):
            continue
        wh_type = os.path.splitext(fname)[0]  # 文件名（不含扩展名）
        logger.info("读取 eBay: %s", fname)
        rows = _read_excel(file_path)
        parsed = _parse_rows(rows)

        for d in parsed:
            country = _to_str(d.get("国家")) or ""
            wh_code = _to_str(d.get("仓库")) or ""
            result.append({
                "warehouse": {
                    "name": f"eBay-{country}-{wh_code}",
                    "code": wh_code,
                    "type": "overseas",
                    "platform": "eBay",
                    "country": country,
                    "warehouse_type": wh_type,
                },
                "sku": _to_str(d.get("商品编号")),
                "name_cn": _to_str(d.get("中文名称")),
                "name_en": _to_str(d.get("英文名称")),
                "spec": _to_str(d.get("规格")),
                "stock_qty": _to_float(d.get("在库库存")) or 0,
                "available_qty": _to_float(d.get("可用库存")) or 0,
                "frozen_qty": _to_float(d.get("返架中")) or 0,
                "outbound_qty": _to_float(d.get("待出库")) or 0,
                "inbound_qty": 0,
                "raw_data": {k: _to_str(v) for k, v in d.items()},
            })

    logger.info("eBay 读取完成: %d 条", len(result))
    return result


# ========== 海外仓 — Shopee ==========

def read_shopee_inventory() -> List[Dict[str, Any]]:
    """读取 Shopee 各国家文件（兼容两种表头格式）"""
    base = os.path.join(ERP_DATA_SOURCE, "海外仓", "Shopee")
    result = []

    country_map = {"印尼": "印度尼西亚", "泰国": "泰国", "菲律宾": "菲律宾", "马来": "马来西亚"}

    for fname in os.listdir(base) if os.path.isdir(base) else []:
        if not fname.endswith((".xlsx", ".xls")):
            continue
        file_path = os.path.join(base, fname)
        if fname.startswith("~$"):
            continue
        wh_type = os.path.splitext(fname)[0]
        country = country_map.get(wh_type, wh_type)
        logger.info("读取 Shopee: %s", fname)

        rows = _read_excel(file_path)
        parsed = _parse_rows(rows)
        if not parsed:
            continue

        first = parsed[0]

        if "库存SKU" in first:
            # 印尼.xls 格式：产品中文名 | 产品英文名 | 库存量 | 仓库 | 库存SKU | 在途量 | 待发货量 | 入库时间 | 可用库存
            for d in parsed:
                wh_code = _to_str(d.get("仓库")) or ""
                result.append({
                    "warehouse": {
                        "name": f"Shopee-{country}-{wh_code}",
                        "code": wh_code,
                        "type": "overseas",
                        "platform": "Shopee",
                        "country": country,
                        "warehouse_type": wh_type,
                    },
                    "sku": _to_str(d.get("库存SKU")),
                    "name_cn": _to_str(d.get("产品中文名")),
                    "name_en": _to_str(d.get("产品英文名")),
                    "spec": None,
                    "barcode": None,
                    "stock_qty": _to_float(d.get("库存量")) or 0,
                    "available_qty": _to_float(d.get("可用库存")) or 0,
                    "frozen_qty": 0,
                    "outbound_qty": _to_float(d.get("待发货量")) or 0,
                    "inbound_qty": _to_float(d.get("在途量")) or 0,
                    # 印尼表每行只有一个入库时间（含时分秒），直接落库
                    "inbound_at": _to_datetime(d.get("入库时间")),
                    "raw_data": {k: _to_str(v) for k, v in d.items()},
                })
        else:
            # 泰国/菲律宾/马来 格式：含 商家内部SKU/主商品名称/仓库名称/编码/总库存/可用库存 等
            for d in parsed:
                wh_code = _to_str(d.get("仓库名称/编码")) or ""
                result.append({
                    "warehouse": {
                        "name": f"Shopee-{country}-{wh_code}",
                        "code": wh_code,
                        "type": "overseas",
                        "platform": "Shopee",
                        "country": country,
                        "warehouse_type": wh_type,
                    },
                    "sku": _to_str(d.get("商家内部SKU")),
                    "name_cn": _to_str(d.get("主商品名称")),
                    "name_en": None,
                    "spec": _to_str(d.get("主商品规格")),
                    "barcode": _to_str(d.get("Barcode")),
                    "stock_qty": _to_float(d.get("总库存/总在库库存")) or 0,
                    "available_qty": _to_float(d.get("总库存/可用库存")) or 0,
                    "frozen_qty": _to_float(d.get("总库存/已占用库存")) or 0,
                    "outbound_qty": _to_float(d.get("总库存/已占用库存")) or 0,
                    "inbound_qty": _to_float(d.get("总库存/在途库存")) or 0,
                    "raw_data": {k: _to_str(v) for k, v in d.items()},
                })

    logger.info("Shopee 读取完成: %d 条", len(result))
    return result


# ========== 海外仓 — Tiktok ==========

def read_tiktok_inventory() -> List[Dict[str, Any]]:
    """读取 Tiktok 泰国/马来库存文件"""
    base = os.path.join(ERP_DATA_SOURCE, "海外仓", "Tiktok")
    result = []

    country_map = {"泰国库存": "泰国", "马来库存": "马来西亚"}

    for fname in os.listdir(base) if os.path.isdir(base) else []:
        if not fname.endswith(".xlsx"):
            continue
        file_path = os.path.join(base, fname)
        if fname.startswith("~$"):
            continue
        wh_type = os.path.splitext(fname)[0]
        country_key = wh_type
        country = country_map.get(country_key, country_key)
        logger.info("读取 Tiktok: %s", fname)

        rows = _read_excel(file_path)
        parsed = _parse_rows(rows)

        for d in parsed:
            wh_code = _to_str(d.get("仓库名称/编码")) or ""
            result.append({
                "warehouse": {
                    "name": f"Tiktok-{country}-{wh_code}",
                    "code": wh_code,
                    "type": "overseas",
                    "platform": "Tiktok",
                    "country": country,
                    "warehouse_type": wh_type,
                },
                "sku": _to_str(d.get("商家内部SKU")),
                "name_cn": _to_str(d.get("主商品名称")),
                "name_en": None,
                "spec": _to_str(d.get("主商品规格")),
                "barcode": _to_str(d.get("Barcode")),
                "stock_qty": _to_float(d.get("可用库存")) or 0,
                "available_qty": _to_float(d.get("可用库存")) or 0,
                "frozen_qty": 0,
                "outbound_qty": _to_float(d.get("待出库")) or 0,
                "inbound_qty": 0,
                "raw_data": {k: _to_str(v) for k, v in d.items()},
            })

    logger.info("Tiktok 读取完成: %d 条", len(result))
    return result


# ========== 海外仓 — 亚马逊 ==========

def read_amazon_inventory() -> List[Dict[str, Any]]:
    """读取亚马逊各仓库文件"""
    base = os.path.join(ERP_DATA_SOURCE, "海外仓", "亚马逊")
    result = []

    for fname in os.listdir(base) if os.path.isdir(base) else []:
        if not fname.endswith(".xlsx"):
            continue
        file_path = os.path.join(base, fname)
        if fname.startswith("~$"):
            continue
        wh_type = os.path.splitext(fname)[0]
        logger.info("读取亚马逊: %s", fname)

        # 字米前置转运仓这类文件有两个 Sheet：
        #   ① 库存信息     — 一行 = 一个 (SKU, 货架) 的库存汇总
        #   ② 库存明细信息 — 一行 = 一个入库批次（同一批次会横向重复几十行，需要去重）
        # 明细表要按 (sku, 货架) 挂到对应库存行的 raw_data.rows 上，
        # 所以这里一次性把两个 Sheet 都读出来，后面按表头决定用不用得上。
        sheets = _read_excel_sheets(file_path)
        if sheets:
            sheet_names = list(sheets.keys())
            rows = sheets[sheet_names[0]]
        else:  # .xls 或异常情况退回原逻辑
            sheet_names = []
            rows = _read_excel(file_path)

        # 不同文件表头不同，需要兼容处理
        parsed = _parse_rows(rows)
        if not parsed:
            continue

        first = parsed[0]
        platform = "亚马逊"

        # 判断文件类型（顺序重要：具体格式优先，避免被通用条件抢先命中）
        if "客户" in first and "国家(仓库)" in first:
            # 字米美国 — Sheet: 一件代发库存
            # 该表为纵向展开结构：同一 SKU 因多个「入库ID/入库时间」占多行，
            # 前面的业务字段只在首行有值，续行仅填入库批次信息。
            # 这里按 SKU 分组合并，一个 SKU 一条库存记录，入库ID 汇总成 list。
            grouped = _group_by_sku_merged(parsed)
            for g in grouped:
                country_wh = g.get("国家(仓库)") or ""
                inbound_ids = g.get("_inbound_ids", [])
                inbound_times = g.get("_inbound_times", [])
                result.append({
                    "warehouse": {
                        "name": f"亚马逊-{country_wh}",
                        "code": country_wh,
                        "type": "overseas",
                        "platform": platform,
                        "country": None,
                        "warehouse_type": wh_type,
                    },
                    "sku": _to_str(g.get("sku")),
                    "name_cn": _to_str(g.get("中文品名")),
                    "name_en": _to_str(g.get("英文品名")),
                    "spec": None,
                    "stock_qty": _to_float(g.get("库存总数")) or 0,
                    "available_qty": _to_float(g.get("库存")) or 0,
                    "frozen_qty": 0,
                    "outbound_qty": _to_float(g.get("出库(已出库/出库数/冻结数)")) or 0,
                    "inbound_qty": 0,
                    "inbound_ids": inbound_ids,
                    # 一个 SKU 可能有多个入库批次，代表值取「有库存的批次中入库最早的那个」
                    # （= 真正压仓的那批）；全部批次的库存都是 0 时退回取最早批次。
                    "inbound_at": pick_inbound_time(g.get("_raw_rows") or []),
                    "raw_data": {
                        "rows": [
                            {k: _to_str(v) for k, v in row.items() if not k.startswith("_")}
                            for row in g.get("_raw_rows", [])
                        ],
                        "入库ID列表": inbound_ids,
                        "入库时间列表": inbound_times,
                        "入库批次数": len(inbound_ids),
                    },
                })

        elif "客户" in first and "箱唛号" in first:
            # 字米前置转运仓美国 — Sheet ①: 库存信息（一行 = 一个 SKU + 货架）
            # 另有 Sheet ②「库存明细信息」按 (sku, 货架) 提供入库批次，
            # 挂到 raw_data.rows 上供前端库存详情弹窗展示。
            detail_index = _build_detail_index_from_sheets(sheets)
            matched = 0
            for d in parsed:
                country = _to_str(d.get("国家")) or ""
                wh_name = _to_str(d.get("仓库")) or ""
                shelf = _to_str(d.get("货架"))
                bucket = detail_index.get((_norm_key(d.get("sku")), _norm_key(shelf))) or {}
                if bucket.get("rows"):
                    matched += 1
                detail = _pick_from_detail(bucket)
                result.append({
                    "warehouse": {
                        "name": f"亚马逊-{country}-{wh_name}",
                        "code": wh_name,
                        "type": "overseas",
                        "platform": platform,
                        "country": country,
                        "warehouse_type": wh_type,
                    },
                    "sku": _to_str(d.get("sku")),
                    "name_cn": None,
                    "name_en": None,
                    "spec": _to_str(d.get("箱唛号")),
                    "stock_qty": _to_float(d.get("库存数量")) or 0,
                    "available_qty": _to_float(d.get("库存")) or 0,
                    "frozen_qty": _to_float(d.get("冻结")) or 0,
                    "outbound_qty": 0,
                    "inbound_qty": 0,
                    "inbound_ids": detail["inbound_ids"],
                    "inbound_at": detail["inbound_at"],
                    "raw_data": {
                        # 首行 = 库存信息原样（保留全部列）
                        # 其后 = 「库存明细信息」Sheet 的全部原始行，严格不去重、不排序
                        "rows": [{k: _to_str(v) for k, v in d.items()}]
                                + bucket.get("rows", []),
                        "入库ID列表": detail["inbound_ids"],
                        "入库时间列表": detail["inbound_times"],
                        "入库批次数": len(detail["inbound_ids"]),
                        "明细行数": len(bucket.get("rows", [])),
                        "货架": shelf,
                    },
                })
            logger.info("字米前置转运仓 %s: %d 行，明细匹配 %d 行，明细 Sheet=%s",
                        fname, len(parsed), matched,
                        [n for n in sheet_names if n != (sheet_names[0] if sheet_names else "")])

        elif "产品条码" in first or "sku" in first or "SKU" in first:
            # 亚马逊标准格式（VC海外仓德国站/派速捷德国/中邮德国/中邮英国）
            for d in parsed:
                wh_code = _to_str(d.get("仓库")) or ""
                sku_val = _to_str(d.get("sku") or d.get("SKU"))
                barcode = _to_str(d.get("产品条码"))
                result.append({
                    "warehouse": {
                        "name": f"亚马逊-{wh_type}-{wh_code}",
                        "code": wh_code,
                        "type": "overseas",
                        "platform": platform,
                        "country": None,
                        "warehouse_type": wh_type,
                    },
                    "sku": sku_val,
                    "name_cn": _to_str(d.get("产品标题") or d.get("产品名称")),
                    "name_en": _to_str(d.get("产品标题EN")),
                    "spec": None,
                    "barcode": barcode,
                    "product_code": _to_str(d.get("自定义编码")),
                    "stock_qty": _to_float(d.get("可售")) or 0,
                    "available_qty": _to_float(d.get("可售")) or 0,
                    "frozen_qty": _to_float(d.get("冻结")) or 0,
                    "outbound_qty": _to_float(d.get("待出库")) or 0,
                    "inbound_qty": _to_float(d.get("在途")) or 0,
                    "raw_data": {k: _to_str(v) for k, v in d.items()},
                })

    logger.info("亚马逊读取完成: %d 条", len(result))
    return result


# ========== 一键读取全部 ==========

def read_all_inventory() -> Dict[str, List[Dict[str, Any]]]:
    """
    读取所有数据源，按仓库类型分组返回。
    返回: {"domestic": [...], "overseas": [...]}
    """
    domestic = []
    overseas = []

    # 国内仓
    try:
        domestic = read_domestic_inventory()
    except Exception as e:
        logger.error("读取国内仓失败: %s", e)

    # 海外仓 — 各平台
    for reader_fn in [read_ebay_inventory, read_shopee_inventory,
                      read_tiktok_inventory, read_amazon_inventory]:
        try:
            overseas.extend(reader_fn())
        except Exception as e:
            logger.error("读取海外仓失败 (%s): %s", reader_fn.__name__, e)

    logger.info("全部读取完成: 国内仓 %d 条, 海外仓 %d 条", len(domestic), len(overseas))
    return {"domestic": domestic, "overseas": overseas}
