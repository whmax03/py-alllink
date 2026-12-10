"""
Excel 读取服务 — 读取 ERP 数据源目录下的所有库存 Excel 文件，适配新表结构。

数据源路径: C:\\Users\\Administrator\\Desktop\\ERP数据源
  ├── 国内仓/
  │   ├── 即时库存澳霖汇总/即时库存澳霖汇总.xlsx   (澳霖国内仓)
  │   └── 澳霖金蝶云库存/澳霖金蝶云.xlsx           (金蝶云国内仓，原「金蝶」目录)
  └── 海外仓/
      ├── Shopee/  (印尼.xls/泰国.xlsx/菲律宾.xlsx/马来.xlsx)
      ├── Tiktok/  (泰国库存.xlsx/马来库存.xlsx + 印尼/子目录)
      ├── eBay/    (AU仓库.xlsx/UK仓库.xlsx)
      └── 亚马逊/  (VC海外仓德国站/中邮德国/中邮英国/字米前置转运仓美国/字米美国/派速捷德国)

国内仓与海外仓数据结构完全一致：
  {warehouse: {name, code, type, platform, country, warehouse_type},
   sku, name_cn, name_en, spec, barcode, product_code,
   stock_qty, available_qty, frozen_qty, outbound_qty, inbound_qty,
   inbound_ids?, raw_data}
"""
import os
import re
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


def _fmt_num(val) -> Optional[str]:
    """数字转文本：37.0 → '37'，37.5 → '37.5'，None → None（源表库龄是浮点，直接落库会出现 .0）"""
    if val is None:
        return None
    f = _to_float(val)
    if f is None:
        return _to_str(val)
    return str(int(f)) if float(f).is_integer() else str(f)


def _fmt_num_list(values) -> Optional[str]:
    """库龄列表 → '37, 92, 151'；空列表返回 None"""
    nums = [_fmt_num(v) for v in (values or [])]
    nums = [n for n in nums if n]
    return ", ".join(nums) if nums else None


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
        # read_only 模式按工作表的 <dimension> 标签流式读，某些导出工具（WPS / 自研导出）
        # 会把这个标签写成 "A1:A1"，结果只能读到表头一行。
        # 出现这种残缺时退回普通模式重读一次（慢一点，但能拿到真实数据）。
        if len(rows) <= 1:
            wb2 = openpyxl.load_workbook(file_path, data_only=True)
            ws2 = wb2[wb2.sheetnames[0]]
            rows = list(ws2.iter_rows(values_only=True))
            wb2.close()
            if len(rows) > 1:
                logger.warning("%s 的 dimension 标签不准确（read_only 只读到 %d 行），已回退普通模式读取",
                               os.path.basename(file_path), 1)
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

# 子文件夹名 → platform。子文件夹是给运营用的目录名（如「澳霖金蝶云库存」），
# 平台编码要稳定，不能随目录改名而漂移（一改就得动历史数据 + 已授权角色），
# 所以这里做一次显式映射；不在表里的子文件夹仍按目录名当平台。
DOMESTIC_DIR_PLATFORM = {
    "即时库存澳霖汇总": "澳霖",
    "澳霖金蝶云库存": "澳霖金蝶云",
    "捷顺金蝶云库存": "捷顺金蝶云",
}

# 平台 → 仓库名前缀。仓库名沿用「平台-仓名」，改名后旧仓库名对不上会导致整批新增，
# 所以平台改名时前缀可以保持历史值（历史行原地更新）。
# 捷顺：数据虽也来自金蝶云，但和历史「金蝶」是两家公司的账（库存组织不同），
# 不能合并，仓库名前缀单独用「捷顺」。
DOMESTIC_PLATFORM_WH_PREFIX: Dict[str, str] = {
    "澳霖金蝶云": "金蝶",
}

# ---------- 国内仓仓库展示名规则（业务口径，长期有效）----------
# 源表里的「仓库名称」是金蝶云的内部叫法（成品库 / 洁具成品仓库），
# 业务上要统一成「<公司>成品仓」。规则按「平台 + 源表仓名」命中：
#
#   澳霖金蝶云  成品仓        → 澳霖成品仓
#   捷顺金蝶云  洁具成品仓库   → 捷顺成品仓
#
# 这里是**唯一权威来源**：read_domestic_inventory() 每次导入都走这张表，
# 脚本/接口重新导入、全量导入都会得到同一个名字，不会因为名字漂移把数据拆成两批。
# 命中的仓库 name 与 code 都写成映射结果（前端「仓库」列展示的就是 code，要与 name 一致）；
# 源表原仓名仍保留在 raw_data["仓库名称"]。
# 源表以后新增别的仓，不在表里就按「前缀-原仓名」的默认规则取名，不需要改代码。
#
# 注意：改名必须同步迁移已有 warehouse 行（见 scripts/rename_domestic_warehouses.py），
# 否则导入时仓库名对不上，会新增一批仓库并把旧库存整体下架。
DOMESTIC_WAREHOUSE_NAME_RULES: Dict[str, Dict[str, str]] = {
    "澳霖金蝶云": {
        "成品仓": "澳霖成品仓",      # 业务口径的规范名（源表如果改成这个也叫这个）
        "成品库": "澳霖成品仓",      # 源表现名叫法
    },
    "捷顺金蝶云": {
        "洁具成品仓库": "捷顺成品仓",
    },
}


def domestic_warehouse_name(platform: str, source_name: str, prefix: Optional[str] = None) -> str:
    """
    国内仓仓库展示名：先查规则表，未命中按「<前缀>-<源表仓名>」兜底。

    platform:    平台编码（澳霖金蝶云 / 捷顺金蝶云 / 澳霖…）
    source_name: 源表「仓库名称」列的原值
    prefix:      兜底用前缀，默认取 DOMESTIC_PLATFORM_WH_PREFIX
    """
    rules = DOMESTIC_WAREHOUSE_NAME_RULES.get(platform) or {}
    mapped = rules.get(source_name)
    if mapped:
        return mapped
    wh_prefix = prefix or DOMESTIC_PLATFORM_WH_PREFIX.get(platform, platform)
    return f"{wh_prefix}-{source_name}"


def _skip_domestic_row(d: dict) -> bool:
    """
    国内仓通用行过滤：丢掉「合计/小计」汇总行和完全空行。

    金蝶云导出的最后一行常是「合计」，若入库会变成一个假 SKU（合计 58,477 件）。
    """
    material_code = _to_str(d.get("物料编码"))
    if material_code and ("合计" in material_code or "小计" in material_code):
        return True
    if not material_code and not d.get("物料名称"):
        return True
    return False


def read_domestic_inventory() -> List[Dict[str, Any]]:
    """
    读取国内仓目录下所有子文件夹的 Excel 文件。
    每个子文件夹名映射为 platform（见 DOMESTIC_DIR_PLATFORM），
    文件名（不含扩展名）作为 warehouse_type。

    支持的金蝶云导出格式（2026-12 起）：
      - 完整版: 物料编码 | 物料名称 | 规格型号 | 计划跟踪号 | 仓库名称 | 批号 |
                库存主单位 | 库存量(主单位) | 可用量(主单位) | 库存状态 | ... | 条码 | CDC
      - 精简版: 物料编码 | 物料名称 | 规格型号 | [计划跟踪号] | 仓库名称 | 批号 |
                库存主单位 | 库存量(主单位) | 库存组织 | 条码 | CDC
        以「库存量(主单位)」为判断锚点：精简版没有「可用量」，可用量按库存量取值。
        仓库名不是「仓库」列时会有「库存组织」区分账套（捷顺 / 澳霖）。
      旧版还有澳霖「即时库存汇总」格式（无批号、无库存组织），一并兼容。

    返回与海外仓完全一致的 inventory 行格式。

    仓库展示名走 DOMESTIC_WAREHOUSE_NAME_RULES（业务口径），name 与 code 同值：
      澳霖金蝶云 成品库 → 澳霖成品仓
      捷顺金蝶云 洁具成品仓库 → 捷顺成品仓
    源表原仓名仍保留在 raw_data["仓库名称"] 里，信息不丢。
    """
    base = os.path.join(ERP_DATA_SOURCE, "国内仓")
    result = []

    for sub_dir in os.listdir(base) if os.path.isdir(base) else []:
        sub_path = os.path.join(base, sub_dir)
        if not os.path.isdir(sub_path):
            continue
        platform = DOMESTIC_DIR_PLATFORM.get(sub_dir, sub_dir)  # 子文件夹名映射为平台编码
        wh_prefix = DOMESTIC_PLATFORM_WH_PREFIX.get(platform, platform)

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
            # 判断锚点：只要是金蝶云导出就一定有「库存量(主单位)」
            is_kingdee = "库存量(主单位)" in first
            has_available = "可用量(主单位)" in first

            for d in parsed:
                if _skip_domestic_row(d):
                    continue

                warehouse_name = _to_str(d.get("仓库名称")) or "国内仓"
                display_name = domestic_warehouse_name(platform, warehouse_name, wh_prefix)
                qty = _to_float(d.get("库存量(主单位)")) or 0
                avail = (_to_float(d.get("可用量(主单位)")) or 0) if has_available else qty
                result.append({
                    "warehouse": {
                        # name 与 code 都用业务规则表的口径（澳霖成品仓 / 捷顺成品仓…）
                        "name": display_name,
                        "code": display_name,
                        "type": "domestic",
                        "platform": platform,
                        "country": "中国",
                        "warehouse_type": wh_type,
                    },
                    "sku": _to_str(d.get("物料编码")),
                    "name_cn": _to_str(d.get("物料名称")),
                    "name_en": None,
                    "spec": _to_str(d.get("规格型号")),
                    # 条码：金蝶云导出有该列（澳霖物料往往是后面补录的，可能为空）
                    "barcode": _to_str(d.get("条码")),
                    "product_code": None,
                    "stock_qty": qty,
                    "available_qty": avail,
                    "frozen_qty": 0,
                    "outbound_qty": 0,
                    "inbound_qty": 0,
                    "raw_data": {k: _to_str(v) for k, v in d.items()},
                })
            if not is_kingdee:
                logger.warning("国内仓/%s 表头未匹配金蝶云格式（缺「库存量(主单位)」），仍按通用字段读取",
                               fname)

    logger.info("国内仓读取完成: %d 条", len(result))
    return result


# ========== 海外仓 — eBay ==========

# eBay 仓库串形如 "AUME Warehouse" / "AU Warehouse" / "UKTW Warehouse"，去掉通用后缀取核心代码
_EBAY_WH_SUFFIX_RE = re.compile(r"\s*warehouse\s*$", re.IGNORECASE)

# 源表里出现过的仓库代码（AU/UK 各自独立维护，长代码优先匹配，避免 'AU' 抢走 'AUME'）
_EBAY_AU_CODES = ("AUME", "AU")
_EBAY_UK_CODES = ("UKTW", "UKGF")


def _parse_ebay_warehouse(raw, wh_type: str) -> Optional[str]:
    """
    'AUME Warehouse' → 'AUME'，'AU Warehouse' → 'AU'，'UKTW Warehouse' → 'UKTW'

    先按文件名（AU仓库 / UK仓库）确定国家，再从仓库串里取出该国家下已知的仓库代码
    （忽略 Warehouse 后缀与大小写做模糊匹配），都匹配不上时退回原始串。

    注意：新报表已经没有 EWD 仓，AU 国家下只有 AUME 和 AU 两个。
    早期曾把 'AU Warehouse' 当成 EWD 的别称，是误判，现已去掉。
    """
    s = _to_str(raw) or ""
    core = _EBAY_WH_SUFFIX_RE.sub("", s).strip()
    up = core.upper()
    codes = _EBAY_UK_CODES if "UK" in wh_type.upper() else _EBAY_AU_CODES
    # 长代码优先，避免 'AU' 抢先匹配掉 'AUME'
    for code in sorted(codes, key=len, reverse=True):
        if up == code.upper() or up.startswith(code.upper()):
            return code
    return core or None


def read_ebay_inventory() -> List[Dict[str, Any]]:
    """
    读取 eBay AU/UK 仓库文件。

    新版表头（2026-12 起）：
      仓库 / 商品编码 / 中文名称 / 英文名称 / 规格 / 货型 / 库龄 / 库龄段内最大库龄
      / 在库数量 / 在库体积 / 货值 / 未出库天数 / 未出库天数段 / 近30天平均销量 / DOI / 统计分析日期

    同一 仓库+商品编码 会按**库龄段**拆成多行（如 365天以上 7 件 + 61-90天 120 件），
    这些行代表不同批次的真实库存，不能合并，所以库龄段进入业务键
    （复用 inventory_business_key 的「库存类型」槽位），一行 Excel = 一条库存。
    旧版表头（国家/商品编号/在库库存）仍然兼容。
    """
    base = os.path.join(ERP_DATA_SOURCE, "海外仓", "eBay")
    result = []
    if not os.path.isdir(base):
        return result

    for fname in sorted(os.listdir(base)):
        if not fname.endswith((".xlsx", ".xls")) or fname.startswith("~$"):
            continue
        file_path = os.path.join(base, fname)
        wh_type = os.path.splitext(fname)[0]          # AU仓库 / UK仓库
        logger.info("读取 eBay: %s", fname)

        rows = _read_excel(file_path)
        parsed = _parse_rows(rows)

        for d in parsed:
            is_new = "商品编码" in d
            sku = _to_str(d.get("商品编码") or d.get("商品编号"))
            if not sku:
                continue

            if is_new:
                # 国家由文件名决定（AU仓库 → AU），表里没有国家列
                country = "UK" if "UK" in wh_type.upper() else "AU"
                wh_code = _parse_ebay_warehouse(d.get("仓库"), wh_type)
                age_bucket = _to_str(d.get("库龄"))          # 211-240天
                stock = _to_float(d.get("在库数量")) or 0
                raw = {k: _to_str(v) for k, v in d.items()}
                raw["_库存类型"] = age_bucket                  # 供业务键使用
            else:
                country = _to_str(d.get("国家")) or ""
                wh_code = _to_str(d.get("仓库"))
                age_bucket = None
                stock = _to_float(d.get("在库库存")) or 0
                raw = {k: _to_str(v) for k, v in d.items()}

            result.append({
                "warehouse": {
                    "name": f"eBay-{country}-{wh_code}",
                    "code": wh_code,
                    "type": "overseas",
                    "platform": "eBay",
                    "country": country,
                    "warehouse_type": wh_type,
                },
                "sku": sku,
                "name_cn": _to_str(d.get("中文名称")),
                "name_en": _to_str(d.get("英文名称")),
                "spec": _to_str(d.get("规格")),
                # 新版只有「在库数量」一个口径，全部计入可售；待出库/冻结表里没有 → 0
                "stock_qty": stock,
                "available_qty": _to_float(d.get("可用库存")) if not is_new else stock,
                "frozen_qty": _to_float(d.get("返架中")) or 0,
                "outbound_qty": _to_float(d.get("待出库")) or 0,
                "inbound_qty": 0,
                # 库龄段：合并业务键时优先取它（见 inventory_business_key）
                "stock_batch": age_bucket,
                "raw_data": raw,
            })

    logger.info("eBay 读取完成: %d 条", len(result))
    return result


# ========== 海外仓 — Shopee ==========

def read_shopee_inventory() -> List[Dict[str, Any]]:
    """
    读取 Shopee 各国家文件（兼容多种表头格式）。

    - 印尼.xls（新格式）：每 sheet 一个仓库，sheet 名即仓库名（三宝垄仓库/雅加达仓库），
      列：库存SKU | 库存量 | 产品中文名 | 入库时间（与 Tiktok 印尼同款极简表）
    - 泰国/菲律宾/马来.xlsx：新版表头含「仓库代码」列（TH-BKK-03 等）；
      旧版表头含「仓库名称/编码」列。
    """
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

        # 印尼新格式：.xls 且首个 sheet 表头为极简四列（库存SKU/库存量/产品中文名/入库时间）
        # → 每个 sheet 一个仓库，sheet 名即仓库名
        if fname.endswith(".xls"):
            try:
                import xlrd
                wb = xlrd.open_workbook(file_path)
                sheet0 = wb.sheet_by_index(0)
                hdr0 = tuple(_to_str(sheet0.cell_value(0, c)) for c in range(sheet0.ncols))
                is_simple = ("库存SKU" in hdr0 and "库存量" in hdr0 and "仓库" not in hdr0)
                if is_simple:
                    for si in range(wb.nsheets):
                        sheet = wb.sheet_by_index(si)
                        sheet_name = (sheet.name or "").strip()
                        # 仓库名带平台+国家前缀：与其他平台命名一致（Tiktok-印度尼西亚-三宝垄仓库），
                        # 跨平台同名仓（Shopee 与 Tiktok 都有三宝垄仓库）业务键才不会相撞
                        wh_name = f"Shopee-{country}-{sheet_name}" if sheet_name else f"Shopee-{country}"
                        srows = [tuple(sheet.cell_value(r, c) for c in range(sheet.ncols))
                                 for r in range(sheet.nrows)]
                        parsed = _parse_rows(srows)
                        if not parsed:
                            continue
                        logger.info("读取 Shopee 印尼 sheet: %s（%d 行）", wh_name, len(parsed))
                        for d in parsed:
                            result.append({
                                "warehouse": {
                                    "name": wh_name,
                                    "code": sheet_name,
                                    "type": "overseas",
                                    "platform": "Shopee",
                                    "country": country,
                                    "warehouse_type": wh_type,
                                },
                                "sku": _to_str(d.get("库存SKU")),
                                "name_cn": _to_str(d.get("产品中文名")),
                                "name_en": None,
                                "spec": None,
                                "barcode": None,
                                "stock_qty": _to_float(d.get("库存量")) or 0,
                                "available_qty": _to_float(d.get("库存量")) or 0,
                                "frozen_qty": 0,
                                "outbound_qty": 0,
                                "inbound_qty": 0,
                                "inbound_at": _to_datetime(d.get("入库时间")),
                                "raw_data": {k: _to_str(v) for k, v in d.items()},
                            })
                    wb.release_resources()
                    continue  # 印尼文件处理完毕，走下一个文件
                wb.release_resources()
            except ImportError:
                pass  # 无 xlrd 则继续按旧路径读（.xls 老版格式）

        # 旧印尼格式 / 泰国/菲律宾/马来（xlsx 或带完整列的 xls）
        rows = _read_excel(file_path)
        parsed = _parse_rows(rows)
        if not parsed:
            continue

        first = parsed[0]

        if "库存SKU" in first and "仓库" in first:
            # 印尼旧格式：产品中文名 | 产品英文名 | 库存量 | 仓库 | 库存SKU | 在途量 | 待发货量 | 入库时间 | 可用库存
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
        elif "库存SKU" in first:
            # 印尼新格式的 .xls 已在上面按 sheet 处理；此分支兜底无仓库列的其他形态
            for d in parsed:
                result.append({
                    "warehouse": {
                        "name": f"Shopee-{country}",
                        "code": wh_type,
                        "type": "overseas",
                        "platform": "Shopee",
                        "country": country,
                        "warehouse_type": wh_type,
                    },
                    "sku": _to_str(d.get("库存SKU")),
                    "name_cn": _to_str(d.get("产品中文名")),
                    "name_en": None,
                    "spec": None,
                    "barcode": None,
                    "stock_qty": _to_float(d.get("库存量")) or 0,
                    "available_qty": _to_float(d.get("库存量")) or 0,
                    "frozen_qty": 0,
                    "outbound_qty": 0,
                    "inbound_qty": 0,
                    "inbound_at": _to_datetime(d.get("入库时间")),
                    "raw_data": {k: _to_str(v) for k, v in d.items()},
                })
        else:
            # 泰国/菲律宾/马来 格式：新版用「仓库代码」，旧版用「仓库名称/编码」
            for d in parsed:
                wh_code = _to_str(d.get("仓库代码") or d.get("仓库名称/编码")) or ""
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

# 规范的「商家内部SKU / Barcode」形态：纯 ASCII、无空白，形如 GLGBP-245814 / YC1511-G80
_TT_CODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")


def _normalize_tiktok_sku(raw_sku: str, pid: str) -> str:
    """
    Tiktok 报表里的「商家内部SKU」是运营手填字段，经常被当成备注框用：
      GLGBP-245814请问请问企鹅 / YC1511-Q64asd asd as d / P20-2123213213213
    这类值既不能当 SKU 用（对不上货、对不上责任人映射），还会在页面上显得像脏数据。

    规则（保守，只动明显填错的）：
      1. SKU 本身规范（无中文、无空格）→ 原样返回；
      2. SKU 以主商品ID 开头、后面挂着中文/空格/乱敲 → 取主商品ID；
      3. SKU 不规范但与主商品ID 无关（如 YC1511-G80）→ 原样保留，
         这是运营的另一套货号习惯，不能擅自改成 GLGBP 号，否则和仓库实际贴着
         的条码 / 后续来源对不上。
    原始值始终保留在 raw_data.商家内部SKU 里，不丢信息。
    """
    sku = (raw_sku or "").strip()
    if not sku:
        return pid or ""
    if _TT_CODE_RE.match(sku):
        return sku
    if pid and sku.startswith(pid):
        return pid
    return sku


def read_tiktok_inventory() -> List[Dict[str, Any]]:
    """
    读取 Tiktok 库存文件（泰国/马来 .xlsx 直放目录 + 印尼 .xls 放子目录）。

    泰国/马来（base 目录，兼容新旧两版表头）：
      新版表头（2026-12 起，带库龄分档）：
        统计时间 / 主商品ID / 商家内部SKU / 主商品名称 / 主商品规格 / 是否组合商品
        / Barcode / 是否启用Barcode为入库商品标签 / 主商品主图链接 / 仓库反馈-包装尺寸(长宽高重)
        / 仓库代码 / 库存类型 / 仓内总库存 / 平均库龄 / 总体积
        / 0-30天 … 360天以上（8 个库龄档位）/ 创建人
      旧版表头：仓库名称/编码 / 库存类型 / 总库存/可用库存 …

    印尼（印尼/ 子目录，.xls 格式，极简三列）：
      库存SKU | 库存量 | 入库时间
      仓库名取文件名（去掉「库存.xls」后缀，如 三宝垄仓库库存.xls → 三宝垄仓库）

    业务键里的「库存类型」槽位（良品/非良品）两版一致，用于区分同 SKU 的不同库存性质。
    """
    base = os.path.join(ERP_DATA_SOURCE, "海外仓", "Tiktok")
    result = []

    country_map = {"泰国库存": "泰国", "马来库存": "马来西亚"}

    # ---------- 1) base 目录：泰国/马来 .xlsx（兼容新旧两版表头）----------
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
        if not parsed:
            continue
        is_new = "仓内总库存" in parsed[0]

        for d in parsed:
            # 新版用「仓库代码」，旧版用「仓库名称/编码」
            wh_code = _to_str(d.get("仓库代码") or d.get("仓库名称/编码")) or ""
            if is_new:
                stock = _to_float(d.get("仓内总库存")) or 0
                raw = {k: _to_str(v) for k, v in d.items()}
            else:
                stock = _to_float(d.get("总库存/可用库存") or d.get("可用库存")) or 0
                raw = {k: _to_str(v) for k, v in d.items()}
            # 商家内部SKU 常被填成「主商品ID + 随手敲的字」，这里规整成可用 SKU；
            # 原始值仍在 raw_data.商家内部SKU 里
            raw_sku = _to_str(d.get("商家内部SKU"))
            pid = _to_str(d.get("主商品ID")) or ""
            result.append({
                "warehouse": {
                    "name": f"Tiktok-{country}-{wh_code}",
                    "code": wh_code,
                    "type": "overseas",
                    "platform": "Tiktok",
                    "country": country,
                    "warehouse_type": wh_type,
                },
                "sku": _normalize_tiktok_sku(raw_sku, pid),
                "name_cn": _to_str(d.get("主商品名称")),
                "name_en": None,
                "spec": _to_str(d.get("主商品规格")),
                "barcode": _to_str(d.get("Barcode")),
                # 两版都只有「可售」一个口径；冻结/出库/在途表里没有 → 0
                "stock_qty": stock,
                "available_qty": stock,
                "frozen_qty": 0,
                "outbound_qty": 0,
                "inbound_qty": 0,
                "raw_data": raw,
            })

    # ---------- 2) 子目录：印尼 .xls（极简三列格式，仓库名取文件名）----------
    id_dir = os.path.join(base, "印尼")
    if os.path.isdir(id_dir):
        id_country = "印度尼西亚"
        for fname in os.listdir(id_dir) if os.listdir(id_dir) else []:
            if not fname.endswith(".xls"):
                continue
            file_path = os.path.join(id_dir, fname)
            if fname.startswith("~$"):
                continue
            # 仓库名 = 平台+国家+文件名（去掉「库存.xls」后缀）：
            # 三宝垄仓库库存.xls → Tiktok-印度尼西亚-三宝垄仓库
            # 带前缀保证跨平台同名仓（Shopee 也有三宝垄仓库）业务键不相撞
            sheet_wh = os.path.splitext(fname)[0]
            if sheet_wh.endswith("库存"):
                sheet_wh = sheet_wh[:-2]
            wh_name = f"Tiktok-{id_country}-{sheet_wh}"
            wh_type = os.path.splitext(fname)[0]
            logger.info("读取 Tiktok 印尼: %s → 仓库名=%s", fname, wh_name)

            rows = _read_excel(file_path)
            parsed = _parse_rows(rows)
            if not parsed:
                continue

            for d in parsed:
                sku = _to_str(d.get("库存SKU")) or ""
                stock = _to_float(d.get("库存量")) or 0
                inbound_at = _to_datetime(d.get("入库时间"))
                result.append({
                    "warehouse": {
                        "name": wh_name,
                        "code": sheet_wh,
                        "type": "overseas",
                        "platform": "Tiktok",
                        "country": id_country,
                        "warehouse_type": wh_type,
                    },
                    "sku": sku,
                    "name_cn": None,
                    "name_en": None,
                    "spec": None,
                    "barcode": None,
                    "stock_qty": stock,
                    "available_qty": stock,
                    "frozen_qty": 0,
                    "outbound_qty": 0,
                    "inbound_qty": 0,
                    "inbound_at": inbound_at,
                    "raw_data": {k: _to_str(v) for k, v in d.items()},
                })

    logger.info("Tiktok 读取完成: %d 条", len(result))
    return result


# ========== 海外仓 — 亚马逊 ==========

# 中邮英国新版报表的产品代码带门店前缀：11529-YMJD-SZ-03 → YMJD-SZ-03
_STORE_PREFIX_RE = re.compile(r"^\d{4,6}-(?=.+-)")
# 仓库串 "UK[英国仓库]" → ("UK", "英国仓库")
_BRACKET_WH_RE = re.compile(r"^(?P<code>[^\[\]]*?)\s*\[(?P<label>[^\[\]]*)\]\s*$")


def _strip_store_prefix(code: str) -> str:
    """去掉产品代码前的门店号前缀，库里历史 SKU 都不带这个前缀"""
    return _STORE_PREFIX_RE.sub("", code or "")


def _parse_bracket_warehouse(raw) -> tuple:
    """'UK[英国仓库]' → ('UK', '英国仓库')；无方括号时整串当代码"""
    s = _to_str(raw) or ""
    m = _BRACKET_WH_RE.match(s)
    if m:
        return m.group("code").strip(), (m.group("label").strip() or None)
    return s, None


def _group_speedy_like_by_sku(parsed: List[dict]) -> List[dict]:
    """
    「反复上架快照」型报表按 (仓库 + 产品代码) 合并成一条库存。

    源表形态：同一个 SKU 在一个批次里会被反复上架，每次生成一行，
    可用数量相同、只有上架时间差几分钟（如中邮英国 YMJD-SZ-03 有 32 行 × 18 件）。
    这类行不能当成 32 份独立库存展示，需要合并成一行、数量相加（= 567）。

    返回每条包含：
      raw_code / wh_code / wh_label / name_cn / qty(合计)
      buckets   — 出现过的库龄分段（去重）
      inbounds  — 出现过的入库单号（去重）
      inbound_at— 最早上架时间
      rows      — 全部原始行（保持源表顺序）
      first     — 首行的业务字段，供 raw_data 平铺展示
    """
    groups: Dict[tuple, Dict[str, Any]] = {}
    for d in parsed:
        raw_code = _to_str(d.get("产品代码")) or ""
        if not raw_code:
            continue
        wh_code, wh_label = _parse_bracket_warehouse(d.get("仓库"))
        key = (wh_code, wh_label, raw_code)

        g = groups.get(key)
        if g is None:
            g = {
                "raw_code": raw_code,
                "wh_code": wh_code,
                "wh_label": wh_label,
                "name_cn": _to_str(d.get("产品名称")),
                "qty": 0.0,
                "buckets": [],
                "inbounds": [],
                "inbound_at": None,
                "rows": [],
                "first": {k: _to_str(v) for k, v in d.items() if k is not None},
            }
            groups[key] = g

        g["qty"] += _to_float(d.get("可用数量")) or 0
        g["rows"].append({k: _to_str(v) for k, v in d.items() if k is not None})

        bucket = _to_str(d.get("库龄分段"))
        if bucket and bucket not in g["buckets"]:
            g["buckets"].append(bucket)
        inbound = _to_str(d.get("入库单单号"))
        if inbound and inbound not in g["inbounds"]:
            g["inbounds"].append(inbound)

        dt = _to_datetime(d.get("上架时间"))
        if dt and (g["inbound_at"] is None or dt < g["inbound_at"]):
            g["inbound_at"] = dt

    return list(groups.values())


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
        # 派速捷德国的表头是专用格式，由 read_europe_speedy_inventory() 负责；
        # 万一它改成 .xlsx 放进来了，这里也要跳过，避免同一份数据被读两遍
        if _is_speedy_file(file_path):
            logger.info("跳过速派捷专用文件（由 read_europe_speedy_inventory 处理）: %s", fname)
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
        if "库龄分段" in first and "产品代码" in first:
            # 中邮英国（新版报表，2026-12 起）
            # 表头：库龄分段 / 产品代码 / 产品名称 / 品类 / 仓库 / 入库单单号 / 可用数量 / 库龄 / 上架时间 / 更新时间
            # 特点：同一 SKU 会被反复上架，产生几十行快照（同一个库龄段、同一入库单，
            #       可用数量相同，只有上架时间差几分钟）。
            # 处理：按 (仓库 + 产品代码) **合并成一行**，可用数量全部相加（= 该 SKU 真实总库存），
            #       原始行完整保留在 raw_data.rows 里供详情查看，不丢明细。
            grouped = _group_speedy_like_by_sku(parsed)
            for g in grouped:
                raw_code = g["raw_code"]
                sku_val = _strip_store_prefix(raw_code)
                result.append({
                    "warehouse": {
                        "name": f"亚马逊-{wh_type}-{g['wh_label'] or g['wh_code']}",
                        "code": g["wh_label"] or g["wh_code"],
                        "type": "overseas",
                        "platform": platform,
                        "country": None,
                        "warehouse_type": wh_type,
                    },
                    "sku": sku_val,
                    "name_cn": g["name_cn"],
                    "name_en": None,
                    "spec": None,
                    "barcode": raw_code,
                    "product_code": raw_code,
                    "stock_qty": g["qty"],
                    "available_qty": g["qty"],
                    "frozen_qty": 0,
                    "outbound_qty": 0,
                    "inbound_qty": 0,
                    # 合并后取最早上架时间，代表该 SKU 最早压仓的时间
                    "inbound_at": g["inbound_at"],
                    "raw_data": {
                        # rows 保留全部快照明细行，首行即业务字段
                        "rows": g["rows"],
                        "合计行数": len(g["rows"]),
                        "库龄分段": g["buckets"],
                        "入库单列表": g["inbounds"],
                        "产品代码": raw_code,
                        **g["first"],
                    },
                })

        elif "客户" in first and "国家(仓库)" in first:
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


# ========== 海外仓 — 亚马逊 / 派速捷德国 ==========
# 数据文件已随平台归属一起挪到「海外仓/亚马逊/派速捷德国.xls」（过去在 海外仓/欧洲速派捷/）。
# 表头是速派捷专用格式，与亚马逊标准格式不同，所以仍由本文件下面的
# read_europe_speedy_inventory() 单独读取，read_amazon_inventory() 会跳过它。
# platform 写「亚马逊」、warehouse_type 仍是文件名（派速捷德国），
# 权限与筛选都靠「亚马逊 + 派速捷德国」这一组条件命中。

# 速派捷仓库串形如 "DE06[德国吉森仓]"，拆成 仓库代码 + 仓库中文名
_SPEEDY_WH_RE = re.compile(r"^(?P<code>[^\[\]]+?)\s*\[(?P<label>[^\[\]]*)\]\s*$")

# 速派捷专用表头特征列：产品sku + 库龄 + 入库单号。
# read_amazon_inventory() 靠它把这些文件让给 read_europe_speedy_inventory()，
# 同目录下的亚马逊标准文件（中邮英国/字米美国…）没有这组列。
SPEEDY_HEADER_MARKERS = ("产品sku", "库龄", "入库单号")


def _parse_speedy_warehouse(raw) -> tuple:
    """'DE06[德国吉森仓]' → ('DE06', '德国吉森仓')；无方括号时整串当代码"""
    s = _to_str(raw) or ""
    m = _SPEEDY_WH_RE.match(s)
    if m:
        return m.group("code").strip(), (m.group("label").strip() or None)
    return s, None


def _is_speedy_file(file_path: str) -> bool:
    """
    判断文件是否为速派捷专用格式（而不是亚马逊标准格式）。

    两个读取器共用「海外仓/亚马逊」目录，靠表头区分归属：
    速派捷表头有 产品sku + 库龄 + 入库单号，亚马逊标准表头没有 库龄 / 入库单号。
    只读首行表头，读不出来就当「不是速派捷」，交给亚马逊读取器兜底。
    """
    try:
        rows = _read_excel(file_path)
        parsed = _parse_rows(rows)
    except Exception as e:
        logger.warning("判定速派捷表头失败 %s: %s", os.path.basename(file_path), e)
        return False
    if not parsed:
        return False
    header = parsed[0]
    return all(marker in header for marker in SPEEDY_HEADER_MARKERS)


def read_europe_speedy_inventory() -> List[Dict[str, Any]]:
    """
    读取「海外仓/亚马逊/派速捷德国.xls」。数据归属亚马逊平台。

    表头格式（与亚马逊标准格式不同）：
      产品sku / 产品名称 / 仓库 / 可售 / 冻结 / 合计可售 / 待出货 / 状态
      / 库存类型 / 库龄 / 入库单号 / 参考号 / 上架时间(时区) / 上架时间(系统) ...

    一处特殊结构：同一 SKU + 同一入库单号会因**上架时间**不同占多行
    （每个上架批次一行）。这些行如果各自入库，业务键含「入库ID」就会每批一条，
    库存会被拆成碎片；所以按 (sku, 仓库, 入库单号) 合并成一行，
    数量相加，入库时间取「该批在架行里最早的上架时间」，原始行全部保留在 raw_data.rows。
    """
    base = os.path.join(ERP_DATA_SOURCE, "海外仓", "亚马逊")
    result = []
    if not os.path.isdir(base):
        return result

    for fname in sorted(os.listdir(base)):
        if not fname.endswith((".xlsx", ".xls")) or fname.startswith("~$"):
            continue
        # 同目录还有亚马逊标准格式的文件，只认速派捷专用表头
        if not _is_speedy_file(os.path.join(base, fname)):
            continue
        file_path = os.path.join(base, fname)
        wh_type = os.path.splitext(fname)[0]          # 派速捷德国
        logger.info("读取派速捷德国（亚马逊）: %s", fname)

        rows = _read_excel(file_path)
        parsed = _parse_rows(rows)

        buckets: Dict[tuple, Dict[str, Any]] = {}
        for d in parsed:
            sku = _to_str(d.get("产品sku") or d.get("产品SKU") or d.get("sku") or d.get("SKU"))
            if not sku:
                continue
            wh_code, wh_label = _parse_speedy_warehouse(d.get("仓库"))
            inbound_no = _to_str(d.get("入库单号"))
            key = (sku, wh_code, inbound_no)
            shelf_time = d.get("上架时间(系统)") or d.get("上架时间(时区)")

            b = buckets.get(key)
            if b is None:
                b = {
                    "sku": sku,
                    "wh_code": wh_code,
                    "wh_label": wh_label,
                    "name_cn": _to_str(d.get("产品名称")),
                    "inventory_type": _to_str(d.get("库存类型")),
                    "status": _to_str(d.get("状态")),
                    "reference_no": _to_str(d.get("参考号")),
                    "stock_qty": 0.0,
                    "frozen_qty": 0.0,
                    "outbound_qty": 0.0,
                    "inbound_at": None,
                    "age_min": None,     # 组内最小库龄（天）
                    "age_max": None,     # 组内最大库龄（天）
                    "age_values": [],    # 组内出现过的库龄（去重、升序；用于多批次各不相同的场景）
                    "rows": [],
                }
                buckets[key] = b

            avail = _to_float(d.get("可售")) or 0
            b["stock_qty"] += avail
            b["available_qty"] = b["stock_qty"]
            b["frozen_qty"] += _to_float(d.get("冻结")) or 0
            b["outbound_qty"] += _to_float(d.get("待出货")) or 0
            dt = _to_datetime(shelf_time)
            if dt and (b["inbound_at"] is None or dt < b["inbound_at"]):
                b["inbound_at"] = dt
            age = _to_float(d.get("库龄"))
            if age is not None:
                if b["age_min"] is None or age < b["age_min"]:
                    b["age_min"] = age
                if b["age_max"] is None or age > b["age_max"]:
                    b["age_max"] = age
                if age not in b["age_values"]:
                    b["age_values"].append(age)
            b["rows"].append({k: _to_str(v) for k, v in d.items()})

        for b in buckets.values():
            # 仓库命名与亚马逊其它仓保持一致：亚马逊-<文件名>-<仓库代码>
            wh_name = f"亚马逊-{wh_type}-{b['wh_code']}" if b["wh_code"] else f"亚马逊-{wh_type}"
            # 库龄（天）：源表按上架批次给值，一组内多个批次可能不同。
            # 顶层「库龄」取组内最小值（该 SKU 最新一批货的库龄，最保守的可用口径），
            # 完整分布留在「库龄列表」，需要看最老批次用「最大库龄」。
            age_values = sorted(b["age_values"])
            age_main = age_values[0] if age_values else None
            age_max = age_values[-1] if age_values else None
            result.append({
                "warehouse": {
                    "name": wh_name,
                    "code": b["wh_code"],
                    "type": "overseas",
                    "platform": "亚马逊",
                    "country": None,
                    # warehouse_type=文件名，子权限/分仓筛选都按它匹配
                    "warehouse_type": wh_type,
                },
                "sku": b["sku"],
                "name_cn": b["name_cn"],
                "name_en": None,
                "spec": None,
                "barcode": None,
                "product_code": None,
                "stock_qty": b["stock_qty"],
                "available_qty": b["stock_qty"],
                "frozen_qty": b["frozen_qty"],
                "outbound_qty": b["outbound_qty"],
                "inbound_qty": 0,
                # 入库单号承担「批次」角色 → 显式放进业务键，不同入库单号仍是不同行
                "inbound_ids": [b["reference_no"]] if b["reference_no"] else None,
                "inbound_at": b["inbound_at"],
                "raw_data": {
                    "rows": b["rows"],
                    "仓库中文名": b["wh_label"],
                    "状态": b["status"],
                    "库存类型": b["inventory_type"],
                    # 库龄：与 eBay 同名列同语义，便于前端/导出统一取 raw_data["库龄"]
                    "库龄": _fmt_num(age_main),
                    "库龄列表": _fmt_num_list(age_values),
                    "最大库龄": _fmt_num(age_max),
                    "参考号": b["reference_no"],
                    "批次行数": len(b["rows"]),
                    "文件": fname,
                },
            })

    logger.info("派速捷德国（亚马逊）读取完成: %d 条", len(result))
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
                      read_tiktok_inventory, read_amazon_inventory,
                      read_europe_speedy_inventory]:
        try:
            overseas.extend(reader_fn())
        except Exception as e:
            logger.error("读取海外仓失败 (%s): %s", reader_fn.__name__, e)

    logger.info("全部读取完成: 国内仓 %d 条, 海外仓 %d 条", len(domestic), len(overseas))
    return {"domestic": domestic, "overseas": overseas}
