"""
库存 CRUD：warehouse / goods / sku_mapping / inventory 的数据库操作
"""
import json
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from typing import List, Optional, Tuple, Dict
from datetime import datetime

from app.models.inventory import Warehouse, Goods, SkuMapping, Inventory


# ========== 导出列定义 ==========
# (取值键, 表头文案)；取值键为特殊键时由 inventory_export._row_to_values 解析，
# 其余按 Inventory 字段直取。列顺序与页面表格保持一致。

DOMESTIC_EXPORT_COLUMNS: List[Tuple[str, str]] = [
    ("sku", "SKU 编码"),
    ("tracking_no", "计划跟踪号"),
    ("warehouse_code", "仓库"),
    ("platform", "平台"),
    ("product_name", "中文品名"),
    ("barcode", "产品条码"),
    ("stock_qty", "可用库存"),
    ("unit", "单位"),
    ("remark", "备注"),
    # 入库时间：源表里最早一批「有库存」的入库日期；没有该数据的来源导出为空
    ("inbound_at", "入库时间"),
    ("imported_at", "导入时间"),
]

OVERSEAS_EXPORT_COLUMNS: List[Tuple[str, str]] = [
    ("sku", "SKU 编码"),
    ("warehouse_name", "仓库类型"),
    ("platform", "平台"),
    ("product_name", "中文品名"),
    ("barcode", "产品条码"),
    ("stock_qty", "可用库存"),
    ("unit", "单位"),
    ("owner", "责任人"),
    ("remark", "备注"),
    # 入库时间：目前字米美国 / 字米前置转运仓美国 / Shopee 印尼 有值，其余来源为空
    ("inbound_at", "入库时间"),
    ("imported_at", "导入时间"),
]


# ========== 仓库 ==========

def get_or_create_warehouse(db: Session, name: str, code: str = None,
                            wh_type: str = "domestic", platform: str = None,
                            country: str = None, warehouse_type: str = None) -> Warehouse:
    """获取或创建仓库记录（按 name + type + warehouse_type 查找）"""
    wh = db.query(Warehouse).filter(
        Warehouse.name == name,
        Warehouse.type == wh_type,
        Warehouse.warehouse_type == warehouse_type if warehouse_type else Warehouse.warehouse_type.is_(None),
    ).first()
    if wh:
        return wh
    wh = Warehouse(
        name=name, code=code, type=wh_type,
        platform=platform, country=country,
        warehouse_type=warehouse_type,
    )
    db.add(wh)
    db.flush()
    return wh


def get_warehouses(db: Session, wh_type: Optional[str] = None,
                   allowed_platforms: Optional[List[str]] = None) -> List[Warehouse]:
    """获取仓库列表。allowed_platforms: 平台白名单（None=不过滤；list=仅这些平台的仓库）"""
    query = db.query(Warehouse)
    if allowed_platforms is not None:
        query = query.filter(Warehouse.platform.in_(allowed_platforms))
    if wh_type:
        query = query.filter(Warehouse.type == wh_type)
    return query.all()


# ========== 商品 ==========

def get_or_create_goods(db: Session, name: str, spec: str = None,
                        en_name: str = None) -> Goods:
    """获取或创建商品（按 name + spec 查找，自动生成内部编码）"""
    goods = db.query(Goods).filter(
        Goods.name == name,
        Goods.spec == (spec or "")
    ).first()
    if goods:
        return goods

    # 生成内部编码 G0001...
    count = db.query(Goods).count()
    internal_code = f"G{count + 1:04d}"

    goods = Goods(
        internal_code=internal_code,
        name=name, spec=spec, en_name=en_name,
    )
    db.add(goods)
    db.flush()
    return goods


def get_goods_list(db: Session, skip: int = 0, limit: int = 100) -> List[Goods]:
    return db.query(Goods).offset(skip).limit(limit).all()


# ========== SKU 映射 ==========

def get_or_create_sku_mapping(db: Session, goods_id: int, warehouse_id: int,
                              sku: str, barcode: str = None,
                              product_code: str = None) -> SkuMapping:
    """获取或创建 SKU 映射（按 goods_id + warehouse_id + sku 查找）"""
    mapping = db.query(SkuMapping).filter(
        SkuMapping.goods_id == goods_id,
        SkuMapping.warehouse_id == warehouse_id,
        SkuMapping.sku == sku,
    ).first()
    if mapping:
        return mapping
    mapping = SkuMapping(
        goods_id=goods_id, warehouse_id=warehouse_id,
        sku=sku, barcode=barcode, product_code=product_code,
    )
    db.add(mapping)
    db.flush()
    return mapping


# ========== 库存 ==========

def create_inventory_batch(db: Session, items: List[dict]) -> int:
    """批量插入库存数据，返回插入条数"""
    now = datetime.utcnow()
    db_items = [
        Inventory(
            warehouse_id=item["warehouse_id"],
            sku_mapping_id=item.get("sku_mapping_id"),
            sku=item.get("sku"),
            name_cn=item.get("name_cn"),
            name_en=item.get("name_en"),
            spec=item.get("spec"),
            stock_qty=item.get("stock_qty", 0),
            available_qty=item.get("available_qty", 0),
            frozen_qty=item.get("frozen_qty", 0),
            outbound_qty=item.get("outbound_qty", 0),
            inbound_qty=item.get("inbound_qty", 0),
            inbound_ids=json.dumps(item.get("inbound_ids"), ensure_ascii=False) if item.get("inbound_ids") else None,
            raw_data=json.dumps(item.get("raw_data"), ensure_ascii=False) if item.get("raw_data") else None,
            imported_at=now,
        )
        for item in items
    ]
    db.bulk_save_objects(db_items)
    db.commit()
    return len(db_items)


def serialize_inventory(item: Inventory, include_raw_rows: bool = True) -> Dict:
    """
    把 Inventory ORM 对象序列化为 dict，inbound_ids 自动转成 list。

    include_raw_rows=False 时，raw_data.rows 只保留第一行（业务字段那行），
    丢掉后续的入库批次行 —— 列表接口用它来瘦身。
    字米前置转运仓一条库存 raw_data.rows 最多 4 行，整页 500 条会白白多带几千行；
    但 raw_data.rows[0] 里放着 货架 / 计划跟踪号 / 产品条码 等页面直接取的字段
    （前端会把 raw_data 展开到行对象上），所以第一行必须留着。
    批次明细走 /inventory/detail/{id} 接口单独取。
    """
    raw_data = json.loads(item.raw_data) if item.raw_data else None
    if raw_data is not None and not include_raw_rows and isinstance(raw_data, dict):
        rows = raw_data.get("rows")
        if isinstance(rows, list) and len(rows) > 1:
            # 拷贝一份再裁，避免改到 ORM 对象上的 dict（同一 session 内可能被再次序列化）
            raw_data = {**raw_data, "rows": rows[:1], "rows_truncated": True}

    d = {
        "id": item.id,
        "warehouse_id": item.warehouse_id,
        "sku_mapping_id": item.sku_mapping_id,
        "sku": item.sku,
        "name_cn": item.name_cn,
        "name_en": item.name_en,
        "spec": item.spec,
        "stock_qty": item.stock_qty,
        "available_qty": item.available_qty,
        "frozen_qty": item.frozen_qty,
        "outbound_qty": item.outbound_qty,
        "inbound_qty": item.inbound_qty,
        "inbound_ids": item.inbound_id_list,
        "owner": item.owner,
        "remark": item.remark,
        "raw_data": raw_data,
        "imported_at": item.imported_at,
        "inbound_at": item.inbound_at,
        # 在架标记：False 表示本次导入中已消失（下架），前端可加「已下架」标签
        "is_active": bool(item.is_active) if item.is_active is not None else True,
    }
    if item.warehouse:
        d["warehouse"] = {
            "id": item.warehouse.id,
            "name": item.warehouse.name,
            "code": item.warehouse.code,
            "type": item.warehouse.type,
            "platform": item.warehouse.platform,
            "country": item.warehouse.country,
            "warehouse_type": item.warehouse.warehouse_type,
            "created_at": item.warehouse.created_at,
        }
    else:
        d["warehouse"] = None
    return d


def get_inventory_page(db: Session, pageNo: int = 1, pageSize: int = 20,
                       sku: Optional[str] = None,
                       warehouse_id: Optional[int] = None,
                       wh_type: Optional[str] = None,
                       platform: Optional[str] = None,
                       country: Optional[str] = None,
                       warehouse_type: Optional[str] = None,
                       allowed_platforms: Optional[List[str]] = None,
                       sort_by: Optional[str] = None,
                       sort_order: Optional[str] = None,
                       is_active: Optional[bool] = True,
                       include_raw_rows: bool = False,
                       ) -> Tuple[List[dict], int, float, int, int]:
    """
    分页查询库存。
    sku: 模糊搜索 SKU 或中英文名称
    warehouse_id: 按仓库筛选
    wh_type: 按仓库类型筛选（domestic/overseas）
    platform: 按平台筛选（eBay/Shopee/Tiktok/亚马逊/金蝶/ERP）
    country: 按国家筛选
    warehouse_type: 按数据来源文件名筛选（如 中邮英国/AU仓库/泰国 等）
    allowed_platforms: 数据权限平台白名单（None=admin不过滤；list=仅这些平台，空list=无权限）
    sort_by: 排序字段，支持 stock_qty（可用库存）/ inbound_at（入库时间）；其他值忽略，退回默认排序
    sort_order: 排序方向 asc / desc
    is_active: True=只看在架（默认）；False=只看已下架；None=两者都看
    include_raw_rows: 是否在 raw_data.rows 里带上全部入库批次行。
        默认 False —— 列表只需要 raw_data.rows[0]（页面字段来源），
        批次明细由详情接口单独提供。导出等需要完整原始数据的场景传 True。
    返回: (数据列表, 总条数, 库存数量总和, 去重仓库数, 去重SKU数)

    注意：排序必须在数据库层做，前端只排当前页会得到错误的全局结果。
    """
    query = db.query(Inventory).options(joinedload(Inventory.warehouse))

    # join 条件（含数据权限白名单在内只 join 一次）
    needs_join = wh_type or platform or country or warehouse_type or (allowed_platforms is not None)
    if needs_join:
        query = query.join(Warehouse)

    # 在架过滤：下架的行默认不展示，但数据保留可查（传 is_active=False / None 查看）
    if is_active is not None:
        query = query.filter(Inventory.is_active.is_(bool(is_active)))

    # 数据权限：平台白名单强制过滤（后端强制，前端传参只能叠加缩小不能扩大）
    if allowed_platforms is not None:
        query = query.filter(Warehouse.platform.in_(allowed_platforms))

    if sku:
        query = query.filter(
            Inventory.sku.ilike(f"%{sku}%") |
            Inventory.name_cn.ilike(f"%{sku}%") |
            Inventory.name_en.ilike(f"%{sku}%")
        )
    if warehouse_id:
        query = query.filter(Inventory.warehouse_id == warehouse_id)
    if wh_type:
        query = query.filter(Warehouse.type == wh_type)
    if platform:
        query = query.filter(Warehouse.platform == platform)
    if country:
        query = query.filter(Warehouse.country == country)
    if warehouse_type:
        query = query.filter(Warehouse.warehouse_type == warehouse_type)

    total = query.count()
    stock_sum = query.with_entities(func.coalesce(func.sum(Inventory.stock_qty), 0)).scalar()
    warehouse_count = query.with_entities(func.count(func.distinct(Inventory.warehouse_id))).scalar() or 0
    sku_count = query.with_entities(func.count(func.distinct(Inventory.sku))).scalar() or 0

    # 排序：默认按 id 倒序（最新导入在前）
    # 加 id 作为次级排序键，保证排序值相同的行在翻页时顺序稳定、不会重复或漏行
    order_clauses = []
    sort_col = None
    if sort_by == "stock_qty":
        sort_col = Inventory.stock_qty
    elif sort_by == "inbound_at":
        # 入库时间：目前字米美国 / 字米前置转运仓美国 / Shopee 印尼 有值，其余仓库为 NULL
        # （MySQL 升序时 NULL 排最前、降序排最后，符合"没有入库时间的不参与排序"的直觉）
        sort_col = Inventory.inbound_at
    if sort_col is not None:
        order_clauses.append(sort_col.asc() if (sort_order or "desc").lower() == "asc" else sort_col.desc())
    order_clauses.append(Inventory.id.desc())

    items = (
        query.order_by(*order_clauses)
        .offset((pageNo - 1) * pageSize)
        .limit(pageSize)
        .all()
    )
    return ([serialize_inventory(i, include_raw_rows=include_raw_rows) for i in items],
            total, float(stock_sum or 0), int(warehouse_count), int(sku_count))


def delete_inventory_by_warehouse(db: Session, warehouse_id: int) -> int:
    """删除指定仓库的所有库存，返回删除条数"""
    count = db.query(Inventory).filter(Inventory.warehouse_id == warehouse_id).count()
    db.query(Inventory).filter(Inventory.warehouse_id == warehouse_id).delete()
    db.commit()
    return count


def count_active_inventory(db: Session, wh_types: Optional[List[str]] = None) -> int:
    """
    统计当前「在架」库存行数；wh_types 可限定 domestic / overseas。
    导入前用它做「行数骤降」保护：新数据行数远少于现有行数时先中止，避免误把库存全部下架。
    """
    q = db.query(func.count(Inventory.id)).filter(Inventory.is_active.is_(True))
    if wh_types:
        q = q.join(Warehouse, Warehouse.id == Inventory.warehouse_id).filter(Warehouse.type.in_(wh_types))
    return int(q.scalar() or 0)


def backup_remarks(db: Session) -> Dict[Tuple[int, str], str]:
    """
    【已废弃】旧「清空重建」流程的备注备份。
    现在 batch_import 走 upsert，命中行不会写 remark，备注天然保留，无需备份/回填。
    保留函数仅为兼容旧调用方，新代码请勿使用。
    """
    rows = db.query(Inventory.warehouse_id, Inventory.sku, Inventory.remark).filter(
        Inventory.remark.isnot(None), Inventory.remark != ""
    ).all()
    return {(wh_id, sku or ""): remark for wh_id, sku, remark in rows}


def restore_remarks(db: Session, backup: Dict[Tuple[int, str], str]) -> int:
    """
    【已废弃】旧流程的备注回填。
    注意：按 (仓库, SKU) 回填会把同 SKU 多行（不同货架/批次）的备注写乱，新流程不再调用。
    """
    if not backup:
        return 0
    updated = 0
    invs = db.query(Inventory).all()
    for inv in invs:
        remark = backup.get((inv.warehouse_id, inv.sku or ""))
        if remark:
            inv.remark = remark
            updated += 1
    if updated:
        db.commit()
    return updated


def update_inventory_remark(db: Session, inventory_id: int, remark: Optional[str]) -> Optional[Inventory]:
    """
    更新单条库存备注（清空传 None 或空串）。返回 None 表示记录不存在。
    长度上限 500 字符与模型列一致。
    """
    inv = db.query(Inventory).filter(Inventory.id == inventory_id).first()
    if not inv:
        return None
    inv.remark = (remark or "").strip()[:500] or None
    db.commit()
    return inv


# ========== 汇总 ==========

def get_inventory_summary(db: Session, allowed_platforms: Optional[List[str]] = None) -> dict:
    """
    库存汇总统计。
    allowed_platforms: 平台白名单（None=不过滤即 admin；list=仅统计这些平台，空list=全部为0）
    """
    platform_filter = Warehouse.platform.in_(allowed_platforms) if allowed_platforms is not None else None

    def q(join_wh: bool = False):
        # 汇总只统计在架库存：已下架的行不该计入总量/总库存
        query = db.query(Inventory).filter(Inventory.is_active.is_(True))
        if platform_filter is not None:
            query = query.join(Warehouse).filter(platform_filter)  # join+权限一次完成
        elif join_wh:
            query = query.join(Warehouse)
        return query

    total_items = q().count()
    total_stock = q().with_entities(func.coalesce(func.sum(Inventory.stock_qty), 0)).scalar()
    # 可见仓库数/商品数（与库存行同口径：平台范围内出现过的仓库/商品）
    if platform_filter is not None:
        total_warehouses = (
            q().with_entities(func.count(func.distinct(Inventory.warehouse_id))).scalar() or 0
        )
        total_goods = (
            q().with_entities(func.count(func.distinct(Inventory.sku_mapping_id))).scalar() or 0
        )
    else:
        total_warehouses = db.query(Warehouse).count()
        total_goods = db.query(Goods).count()
    domestic_count = q(True).filter(Warehouse.type == "domestic").count()
    overseas_count = q(True).filter(Warehouse.type == "overseas").count()
    return {
        "total_items": total_items,
        "total_stock": float(total_stock or 0),
        "total_warehouses": total_warehouses,
        "total_goods": total_goods,
        "domestic_count": domestic_count,
        "overseas_count": overseas_count,
    }


# ========== 批量导入（upsert，不删表） ==========

def _norm_key_part(v) -> str:
    """业务键归一化：None / 'None' / 'nan' 统一成空串，避免同一行因空值形态不同被误判为两行"""
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s in ("None", "nan", "NaN") else s


def inventory_business_key(item: dict) -> tuple:
    """
    库存业务键（决定「是不是同一行库存」）。

    Excel 里有多个合法的业务维度，同一仓库同一 SKU 会因它们拆成多行，
    合并会丢失真实库存，所以必须全部进入业务键：
      - spec      规格型号 / 箱唛号（区分不同规格）
      - 计划跟踪号 金蝶按批次各占一行，数量互不相同
      - 货架       字米前置转运仓按货架位拆行
      - 库存类型   Shopee 泰国仓库按「良品 / 非良品」拆行
      - 入库ID     字米美国按入库批次拆行
      - 中文品名   Shopee 泰国仓同一 SKU 下存在多个品名（源数据问题）
    """
    wh = item.get("warehouse") or {}
    raw = item.get("raw_data") or {}
    rows = raw.get("rows") or []
    first = rows[0] if rows and isinstance(rows[0], dict) else raw
    if not isinstance(first, dict):
        first = {}
    return (
        _norm_key_part(wh.get("name")),
        _norm_key_part(item.get("sku")),
        _norm_key_part(item.get("spec")),
        _norm_key_part(first.get("计划跟踪号")),
        _norm_key_part(first.get("货架")),
        _norm_key_part(first.get("库存类型")),
        _norm_key_part(first.get("入库ID")) or _norm_key_part(raw.get("入库ID列表")),
        _norm_key_part(first.get("中文品名")),
    )


def _existing_inventory_key(inv: Inventory) -> tuple:
    """把库里的库存行还原成同口径业务键（用于与 Excel 行比对）"""
    first = {}
    rows = []
    if inv.raw_data:
        try:
            raw = json.loads(inv.raw_data)
        except (ValueError, TypeError):
            raw = {}
        if isinstance(raw, dict):
            rows = raw.get("rows") or []
            first = rows[0] if rows and isinstance(rows[0], dict) else raw
            if not isinstance(first, dict):
                first = {}
            inbound_ids = raw.get("入库ID列表")
        else:
            inbound_ids = None
    else:
        inbound_ids = None
    wh_name = inv.warehouse.name if inv.warehouse else ""
    return (
        _norm_key_part(wh_name),
        _norm_key_part(inv.sku),
        _norm_key_part(inv.spec),
        _norm_key_part(first.get("计划跟踪号")),
        _norm_key_part(first.get("货架")),
        _norm_key_part(first.get("库存类型")),
        _norm_key_part(first.get("入库ID")) or _norm_key_part(inbound_ids),
        _norm_key_part(first.get("中文品名")),
    )


def batch_import(db: Session, data: Dict[str, list],
                 scope_wh_types: Optional[List[str]] = None,
                 commit: bool = True) -> Dict[str, int]:
    """
    批量导入库存数据（upsert：命中则更新，未命中则新增，不再整表删除）。

    关键保证：
      - 同一业务键的行 **id 不变**（翻页顺序、外部引用都不会漂移）
      - 命中行只更新数量类字段 + imported_at，**绝不写 remark / owner**，
        因此用户维护的备注、映射表回填的责任人都会原样保留
      - 本次 Excel 中消失的行标记 is_active=False（已下架），数据保留可查

    data: {"domestic": [...], "overseas": [...]}
    scope_wh_types: 只比对哪些仓库类型来判定「下架」。
        全量导入传 None（所有仓库都参与）；只导国内仓时传 ["domestic"]，
        否则未参与的海外仓会被误判为「本次消失」而整体下架。
    commit: 是否在本函数内提交（默认 True）。传 False 时只 flush，
        交给调用方控制事务边界（如验证脚本可整体回滚）。
    每个 item 格式:
      {warehouse: {name, code, type, platform, country},
       sku, name_cn, name_en, spec, barcode, product_code,
       stock_qty, available_qty, frozen_qty, outbound_qty, inbound_qty,
       raw_data}
    """
    now = datetime.utcnow()

    # 预加载缓存
    warehouse_cache = {}  # (name, type, warehouse_type) -> Warehouse
    for wh in db.query(Warehouse).all():
        warehouse_cache[(wh.name, wh.type, wh.warehouse_type)] = wh

    goods_cache = {}  # (name, spec or "") -> Goods
    for g in db.query(Goods).all():
        goods_cache[(g.name, g.spec or "")] = g

    sku_cache = {}  # (goods_id, warehouse_id, sku) -> SkuMapping
    for sm in db.query(SkuMapping).all():
        sku_cache[(sm.goods_id, sm.warehouse_id, sm.sku)] = sm

    # 现有库存按业务键建索引（含已下架的，避免同一 SKU 重新上架时又插一行）
    existing_q = db.query(Inventory).options(joinedload(Inventory.warehouse))
    if scope_wh_types:
        existing_q = existing_q.join(Warehouse, Warehouse.id == Inventory.warehouse_id).filter(
            Warehouse.type.in_(scope_wh_types)
        )
    existing_by_key: Dict[tuple, Inventory] = {}
    for inv in existing_q.all():
        existing_by_key.setdefault(_existing_inventory_key(inv), inv)

    goods_counter = db.query(Goods).count()

    inserts = []      # 新行
    updates = []      # 命中行的更新（只含可变字段）
    seen_keys = set()  # 本次 Excel 出现过的业务键

    for wh_type in ["domestic", "overseas"]:
        items = data.get(wh_type, [])
        for item in items:
            wh_info = item.get("warehouse", {})
            wh_name = wh_info.get("name", "")
            cache_key = (wh_name, wh_info.get("type", wh_type), wh_info.get("warehouse_type"))

            # 仓库缓存
            if cache_key not in warehouse_cache:
                wh = Warehouse(
                    name=wh_name,
                    code=wh_info.get("code"),
                    type=wh_info.get("type", wh_type),
                    platform=wh_info.get("platform"),
                    country=wh_info.get("country"),
                    warehouse_type=wh_info.get("warehouse_type"),
                )
                db.add(wh)
                db.flush()
                warehouse_cache[cache_key] = wh
            else:
                wh = warehouse_cache[cache_key]

            # 商品缓存
            goods_name = item.get("name_cn") or item.get("name_en") or item.get("sku") or ""
            goods_spec = item.get("spec") or ""
            g_cache_key = (goods_name, goods_spec)

            if g_cache_key not in goods_cache:
                goods_counter += 1
                internal_code = f"G{goods_counter:04d}"
                goods = Goods(
                    internal_code=internal_code,
                    name=goods_name,
                    spec=goods_spec or None,
                    en_name=item.get("name_en"),
                )
                db.add(goods)
                db.flush()
                goods_cache[g_cache_key] = goods
            else:
                goods = goods_cache[g_cache_key]

            # SKU 映射缓存
            sku_val = item.get("sku", "")
            mapping_id = None
            if sku_val:
                sm_key = (goods.id, wh.id, sku_val)
                if sm_key not in sku_cache:
                    mapping = SkuMapping(
                        goods_id=goods.id,
                        warehouse_id=wh.id,
                        sku=sku_val,
                        barcode=item.get("barcode"),
                        product_code=item.get("product_code"),
                    )
                    db.add(mapping)
                    db.flush()
                    sku_cache[sm_key] = mapping
                mapping_id = sku_cache[sm_key].id

            # 可变字段（每次导入都刷新）
            mutable = {
                "sku_mapping_id": mapping_id,
                "name_cn": item.get("name_cn"),
                "name_en": item.get("name_en"),
                "spec": item.get("spec"),
                "stock_qty": item.get("stock_qty", 0),
                "available_qty": item.get("available_qty", 0),
                "frozen_qty": item.get("frozen_qty", 0),
                "outbound_qty": item.get("outbound_qty", 0),
                "inbound_qty": item.get("inbound_qty", 0),
                "inbound_ids": json.dumps(item.get("inbound_ids"), ensure_ascii=False) if item.get("inbound_ids") else None,
                "raw_data": json.dumps(item.get("raw_data"), ensure_ascii=False) if item.get("raw_data") else None,
                # 入库时间（业务字段）：由读取器从源表解析后带入。
                # 只有提供该字段的源（字米美国 / 字米前置转运仓美国 / Shopee 印尼）才是有效值，
                # 其余源没有这项数据 → 写 None。注意这里显式写入（包括 None），
                # 因为 upsert 的 bulk_update_mappings 只更新给定字段，
                # 若不带上该键，老库里残留的错误值将永远无法被纠正。
                "inbound_at": item.get("inbound_at"),
                "imported_at": now,
                "is_active": True,
            }

            bkey = inventory_business_key(item)
            # 源 Excel 里偶尔存在完全相同的重复行，同批只取第一条
            if bkey in seen_keys:
                continue
            seen_keys.add(bkey)

            hit = existing_by_key.get(bkey)
            if hit is not None:
                # 只更新可变字段；remark / owner 不在 dict 里 → 永不被覆盖
                updates.append({**mutable, "id": hit.id})
            else:
                inserts.append({
                    "warehouse_id": wh.id,
                    "sku": sku_val,
                    **mutable,
                })

    # 本次 Excel 未出现的现有行 → 标记下架（数据保留，可查）
    deactivated = 0
    for bkey, inv in existing_by_key.items():
        if bkey not in seen_keys and inv.is_active:
            inv.is_active = False
            deactivated += 1

    if inserts:
        db.bulk_insert_mappings(Inventory, inserts)
    if updates:
        # bulk_update_mappings 只写给定字段，remark / owner 保持库中原值
        db.bulk_update_mappings(Inventory, updates)
    if commit:
        db.commit()
    else:
        db.flush()

    return {
        "total": len(inserts) + len(updates),
        "inserted": len(inserts),
        "updated": len(updates),
        "deactivated": deactivated,
        "warehouses": len(warehouse_cache),
        "goods": len(goods_cache),
        "sku_mappings": len(sku_cache),
    }
