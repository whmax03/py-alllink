"""
库存 CRUD：warehouse / goods / sku_mapping / inventory 的数据库操作
"""
import json
import logging
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func
from typing import List, Optional, Tuple, Dict, Callable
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

# eBay 专属列：源表（2026-12 起的新版表头）自带这两个字段，其他平台没有。
# 仅在导出 platform=eBay 时追加到 OVERSEAS_EXPORT_COLUMNS 之后，与页面表格一致。
EBAY_EXTRA_EXPORT_COLUMNS: List[Tuple[str, str]] = [
    ("age_bucket", "库龄"),
    ("age_max", "库龄段内最大库龄"),
]

# 派速捷德国专属列：源表有「库龄」（天）。
# 合并成一条库存后，主列取「最大库龄」（最老那批，与页面表格同一口径），
# 另附「库龄分布」保留各批次原值。该仓已并回亚马逊平台（warehouse_type=派速捷德国），
# 亚马逊下其它仓与其它平台都没有这组字段。
EUROPE_SPEEDY_EXTRA_EXPORT_COLUMNS: List[Tuple[str, str]] = [
    ("age_days", "库龄（天）"),
    ("age_days_list", "库龄分布"),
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
                   allowed_platforms: Optional[List[str]] = None,
                   scope: Optional[dict] = None) -> List[Warehouse]:
    """
    获取仓库列表。
    allowed_platforms: 平台白名单（旧口径；scope 提供时优先）
    scope: 两级数据范围（get_visible_scope 产出）：
        platform IN platforms OR warehouse_id IN warehouse_ids
        （下拉只展示用户可见平台的平台级仓库 + 子权限放行的具体仓库）
    """
    from sqlalchemy import or_, false as _sa_false
    if scope is not None:
        _plats = scope.get("platforms") or []
        _wh_ids = scope.get("warehouse_ids") or []
        query = db.query(Warehouse)
        if not _plats and not _wh_ids:
            return []  # 无任何权限 → 下拉为空
        conds = []
        if _plats:
            conds.append(Warehouse.platform.in_(_plats))
        if _wh_ids:
            conds.append(Warehouse.id.in_(_wh_ids))
        query = query.filter(or_(*conds))
    else:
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
                       owner: Optional[str] = None,
                       remark: Optional[str] = None,
                       stock_qty_min: Optional[float] = None,
                       stock_qty_max: Optional[float] = None,
                       warehouse_id: Optional[int] = None,
                       warehouse_ids: Optional[List[int]] = None,
                       wh_type: Optional[str] = None,
                       platform: Optional[List[str]] = None,
                         country: Optional[List[str]] = None,
                         warehouse_type: Optional[List[str]] = None,
                         allowed_platforms: Optional[List[str]] = None,
                         scope: Optional[dict] = None,
                         sort_by: Optional[str] = None,
                         sort_order: Optional[str] = None,
                         is_active: Optional[bool] = True,
                         include_raw_rows: bool = False,
                         ) -> Tuple[List[dict], int, float, int, int]:
    """
    分页查询库存。
    sku: 模糊搜索 SKU 或中英文名称
    owner: 模糊搜索责任人（多人用 + 连接，包含匹配）
    remark: 模糊搜索备注（包含匹配）
    stock_qty_min / stock_qty_max: 可用库存区间（>= min / <= max，可只传一端）
    warehouse_id: 按单仓库筛选（旧参数，保留兼容）
    warehouse_ids: 按仓库 id 多选筛选（仓库 tag 选择器传参，IN 匹配）
    wh_type: 按仓库类型筛选（domestic/overseas）
    platform: 按平台多选筛选（列表，IN 匹配；不传=全部平台）
    country: 按国家多选筛选（列表，IN 匹配）
    warehouse_type: 按数据来源文件名多选筛选（列表，IN 匹配）
    allowed_platforms: 数据权限平台白名单（旧口径，兼容旧调用；scope 提供时优先）
    scope: 两级数据范围（get_visible_scope 产出）：
        {platforms: [..], warehouse_ids: [..]}
        过滤 = platform IN platforms OR warehouse_id IN warehouse_ids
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
    needs_join = wh_type or platform or country or warehouse_type or (allowed_platforms is not None) or warehouse_ids
    if needs_join:
        query = query.join(Warehouse)

    # 在架过滤：下架的行默认不展示，但数据保留可查（传 is_active=False / None 查看）
    if is_active is not None:
        query = query.filter(Inventory.is_active.is_(bool(is_active)))

    # 数据权限（两级范围，get_visible_scope 产出）：
    #   platform IN 平台级白名单 OR warehouse_id IN 子权限仓库集
    # 后端强制，前端传参只能叠加缩小、不能扩大范围。
    if scope is not None:
        from sqlalchemy import or_, false as _sa_false
        _plats = scope.get("platforms") or []
        _wh_ids = scope.get("warehouse_ids") or []
        if not _plats and not _wh_ids:
            query = query.filter(_sa_false())  # 无任何平台/子权限 → 什么都看不到
        else:
            conds = []
            if _plats:
                conds.append(Warehouse.platform.in_(_plats))
            if _wh_ids:
                conds.append(Inventory.warehouse_id.in_(_wh_ids))
            query = query.filter(or_(*conds))
    elif allowed_platforms is not None:
        # 旧口径：纯平台白名单
        query = query.filter(Warehouse.platform.in_(allowed_platforms))

    if sku:
        query = query.filter(
            Inventory.sku.ilike(f"%{sku}%") |
            Inventory.name_cn.ilike(f"%{sku}%") |
            Inventory.name_en.ilike(f"%{sku}%")
        )
    if owner and owner.strip():
        # 责任人模糊匹配：包含即命中（多人用 + 连接，搜其中任意一人也能查到）
        query = query.filter(Inventory.owner.ilike(f"%{owner.strip()}%"))
    if remark and remark.strip():
        # 备注模糊匹配：包含即命中
        query = query.filter(Inventory.remark.ilike(f"%{remark.strip()}%"))
    if stock_qty_min is not None:
        # 可用库存区间下限：stock_qty >= min
        query = query.filter(Inventory.stock_qty >= stock_qty_min)
    if stock_qty_max is not None:
        # 可用库存区间上限：stock_qty <= max
        query = query.filter(Inventory.stock_qty <= stock_qty_max)
    if warehouse_id:
        query = query.filter(Inventory.warehouse_id == warehouse_id)
    if warehouse_ids:
        # 仓库多选（IN 匹配）：仓库 tag 选择器传参
        query = query.filter(Inventory.warehouse_id.in_(warehouse_ids))
    if wh_type:
        query = query.filter(Warehouse.type == wh_type)
    if platform:
        # 平台多选（IN 匹配）；不传不过滤（全部平台）
        query = query.filter(Warehouse.platform.in_(platform))
    if country:
        # 国家多选（IN 匹配）；空列表/None 不生效，代表不筛选
        query = query.filter(Warehouse.country.in_(country))
    if warehouse_type:
        # 仓库类型多选（IN 匹配）
        query = query.filter(Warehouse.warehouse_type.in_(warehouse_type))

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


def update_inventory_owner(db: Session, inventory_id: int, owner: Optional[str]) -> Optional[Inventory]:
    """
    更新单条库存责任人（清空传 None 或空串）。返回 None 表示记录不存在。
    多人用 + 连接（与 Excel 回填口径一致），长度上限 500 字符与模型列一致。
    """
    inv = db.query(Inventory).filter(Inventory.id == inventory_id).first()
    if not inv:
        return None
    # 去掉各段首尾空白，同时清理空段（如 "张三+"、"++张三"）
    parts = [p.strip() for p in (owner or "").replace("、", "+").replace("，", "+").split("+")]
    cleaned = "+".join([p for p in parts if p])[:500] or None
    inv.owner = cleaned
    db.commit()
    return inv


# ========== 汇总 ==========

def get_inventory_summary(db: Session, allowed_platforms: Optional[List[str]] = None,
                          scope: Optional[dict] = None) -> dict:
    """
    库存汇总统计。
    allowed_platforms: 平台白名单（旧口径；scope 提供时优先）
    scope: 两级数据范围（get_visible_scope 产出）：
        {platforms: [..], warehouse_ids: [..]}
        过滤 = platform IN platforms OR warehouse_id IN warehouse_ids
    """
    from sqlalchemy import or_, false as _sa_false

    if scope is not None:
        _plats = scope.get("platforms") or []
        _wh_ids = scope.get("warehouse_ids") or []
        if not _plats and not _wh_ids:
            scope_cond = _sa_false()  # 无任何权限 → 全部为 0
        else:
            conds = []
            if _plats:
                conds.append(Warehouse.platform.in_(_plats))
            if _wh_ids:
                conds.append(Inventory.warehouse_id.in_(_wh_ids))
            scope_cond = or_(*conds)
        platform_filter = scope_cond
    else:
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


def _merge_warehouse_aliases(db: Session, warehouse_cache: Dict[tuple, "Warehouse"]) -> int:
    """
    仓库别名归一（兼容历史遗留的「空代码」仓库名，幂等）。

    背景：读取器曾为 Shopee 产出「Shopee-泰国-」（仓库代码列读到空）这类半截名，
    后续版本修正为「Shopee-泰国-TH-BKK-03」。业务键含仓库名，名字不同 → 同一批
    库存被判定为「旧行消失（下架）+ 新行插入」，两边各挂一套仓、数据翻倍。

    触发条件（全部满足才合并，保守规则）：
      - 同 platform + country + warehouse_type + type 分组内；
      - 旧仓库 code 为空，且名字以「-」结尾（半截名形态）；
      - 新仓库名以旧名字（去尾横杠）为前缀。
    处理：
      1) 旧仓库的库存行 warehouse_id 改指新仓库；
      2) **同仓同业务键去重**：归一后同键两行并存（一行在架一行下架的历史重叠），
         保留在架行/数据较新行，另一行删除——避免 upsert 命中其一、剩下成为死数据；
      3) 删除旧仓库的 SKU 映射与空壳仓库本身；缓存同步更新。
    排除项：eBay-AU-AU 与 eBay-AU-AUME 这类「两个真实仓库」——旧名以字母结尾、
    code 非空，不满足触发条件，天然不会误伤。
    返回合并掉的仓库数（0 = 无需归一，正常路径零开销）。
    """
    from collections import defaultdict
    logger = logging.getLogger(__name__)

    all_whs = list(warehouse_cache.values())
    groups = defaultdict(list)
    for wh in all_whs:
        groups[(wh.platform, wh.country, wh.warehouse_type, wh.type)].append(wh)

    merged = 0
    for _key, ws in groups.items():
        if len(ws) < 2:
            continue
        for old in list(ws):
            # 只处理「半截名」：以 '-' 结尾且 code 为空（读取器拼名字时代码列为空）
            if not (old.name and old.name.endswith("-") and not (old.code or "").strip()):
                continue
            base = old.name[:-1]  # 去掉尾横杠后的前缀
            for new in ws:
                if new.id == old.id or not new.name.startswith(base):
                    continue
                # 1) 旧仓库库存行改挂新仓库（行 id/备注/责任人保留）
                n_rows = db.query(Inventory).filter(Inventory.warehouse_id == old.id).update(
                    {Inventory.warehouse_id: new.id}, synchronize_session=False)
                # 2) 同仓同 SKU 去重：归一后同 (warehouse_id, sku) 两行并存时
                #    保留「在架优先，其次 id 大（数据较新）」的那行，另一行删除。
                #    两行数量不同也可能真实（业务键多维度），仅同 SKU 完全同键时才删。
                from sqlalchemy import text as _text
                dup_del = db.execute(_text("""
                    DELETE i1 FROM inventory i1
                    JOIN inventory i2
                      ON i2.warehouse_id = i1.warehouse_id
                     AND i2.sku = i1.sku
                     AND i2.sku IS NOT NULL AND i2.sku != ''
                     AND (i2.is_active > i1.is_active
                          OR (i2.is_active = i1.is_active AND i2.id > i1.id))
                    WHERE i1.warehouse_id = :wid
                """), {"wid": new.id}).rowcount
                # 3) 旧仓库的 SKU 映射删除（新仓库按需重建），空壳仓库删除
                db.query(SkuMapping).filter(SkuMapping.warehouse_id == old.id).delete(
                    synchronize_session=False)
                db.query(Warehouse).filter(Warehouse.id == old.id).delete(
                    synchronize_session=False)
                # 缓存出栈
                for k in [k for k, v in list(warehouse_cache.items()) if v.id == old.id]:
                    del warehouse_cache[k]
                merged += 1
                logger.info("仓库别名归一: %r(%s行迁入,去重删%s行) → %r",
                            old.name, n_rows, dup_del, new.name)
                break  # 一个旧仓库只归一到第一个匹配的新仓库
    if merged:
        db.flush()
    return merged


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
      - 库龄段     eBay 按库龄段拆行（同一仓库同一编码多段，数量各不相同）
    """
    wh = item.get("warehouse") or {}
    raw = item.get("raw_data") or {}
    rows = raw.get("rows") or []
    first = rows[0] if rows and isinstance(rows[0], dict) else raw
    if not isinstance(first, dict):
        first = {}
    # 「库存类型」槽位：库里已有的历史数据从 raw_data 取（前端落库时存成 _库存类型），
    # 读取器给了 stock_batch 则优先用它，两边口径一致才能命中同一行
    inv_type = item.get("stock_batch") or first.get("库存类型") or first.get("_库存类型")
    # 入库ID 槽位：显式字段优先，再回退到入库ID列表
    inbound = (_norm_key_part(first.get("入库ID"))
               or _norm_key_part(raw.get("入库ID列表"))
               or _norm_key_part(raw.get("入库ID")))
    return (
        _norm_key_part(wh.get("name")),
        _norm_key_part(item.get("sku")),
        _norm_key_part(item.get("spec")),
        _norm_key_part(first.get("计划跟踪号")),
        _norm_key_part(first.get("货架")),
        _norm_key_part(inv_type),
        inbound,
        _norm_key_part(first.get("中文品名")),
    )


def _existing_inventory_key(inv: Inventory) -> tuple:
    """
    把库里的库存行还原成同口径业务键（用于与 Excel 行比对）。

    直接复用 inventory_business_key，保证「读库」和「读 Excel」用完全同一套规则 ——
    两个函数各写一遍曾经踩过坑（一边加了新维度另一边没跟着改，
    导致库里已存在的行永远匹配不上，重复导入变成整批新增）。
    """
    try:
        raw = json.loads(inv.raw_data) if inv.raw_data else {}
    except (ValueError, TypeError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    return inventory_business_key({
        "warehouse": {"name": inv.warehouse.name if inv.warehouse else ""},
        "sku": inv.sku,
        "spec": inv.spec,
        "raw_data": raw,
        "stock_batch": raw.get("库存类型"),
    })


def migrate_legacy_tiktok_skus(db: Session, items: List[dict]) -> int:
    """
    Tiktok「商家内部SKU」被规整之后，库里历史行还存着原始脏值
    （如 `GLGBP-245814请问请问企鹅`），按业务键对不上新行 →
    batch_import 会把它当「已下架」+「新增一条」，id / 备注 / 责任人全部丢。

    这里在导入前先按 (主商品ID, 仓库名) 找到这些历史行，把 sku 直接改成规整后的值。
    raw_data 里的「商家内部SKU」保持原值（追溯用），只动 inventory.sku 这一列。

    返回改写的行数。
    """
    from app.models.inventory import Inventory as InvModel

    targets: Dict[Tuple[str, str], str] = {}
    for it in items:
        raw = it.get("raw_data") or {}
        raw_sku = _norm_key_part(raw.get("商家内部SKU"))
        new_sku = _norm_key_part(it.get("sku"))
        if not raw_sku or not new_sku or raw_sku == new_sku:
            continue
        wh_name = (it.get("warehouse") or {}).get("name") or ""
        targets[(raw_sku, wh_name)] = new_sku

    if not targets:
        return 0

    fixed = 0
    for (raw_sku, wh_name), new_sku in targets.items():
        q = (
            db.query(InvModel)
            .filter(InvModel.sku == raw_sku, InvModel.warehouse.has(name=wh_name))
        )
        for inv in q.all():
            inv.sku = new_sku
            fixed += 1
    if fixed:
        db.flush()
    return fixed


def batch_import(db: Session, data: Dict[str, list],
                 scope_wh_types: Optional[List[str]] = None,
                 deactivate_scope_platforms: Optional[List[str]] = None,
                 deactivate_scope_wh_type_names: Optional[List[str]] = None,
                 keep_missing: bool = False,
                 regroup_by: Optional[Callable[[dict], tuple]] = None,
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
    deactivate_scope_platforms: 进一步把「下架比对」限定到这些平台。
        只导某个平台（如 Shopee / 亚马逊）时传它，
        否则同仓库类型下其它平台的现有行会被误标下架。
    deactivate_scope_wh_type_names: 再进一步限定到 warehouse_type（数据来源文件名）。
        只导亚马逊的某一个仓（如 中邮英国）时传 ["中邮英国"]，
        否则同平台下其它仓（中邮德国/字米美国…）会被误标下架。
    keep_missing: True 时本次 Excel 里没出现的现有行**保持原样**（不下架、不改数量）。
        适用于源表本身是「有统计的商品才列出」的快照（如 eBay 只列近期有动销的 SKU），
        缺失不代表清仓，不能据此下架。
    regroup_by: 归组匹配函数 item -> 分组键。给了它就不再按业务键精确匹配，而是
        让**同一组内的新旧行按顺序逐条配对**：旧行按 id 升序、新行按源表顺序，
        实际配对时按库存数量从大到小（大行配大行，尽量让历史备注/责任人落在主业那一行）。
        用途：源表换了表头 → 业务键多出的维度（如 eBay 新增的库龄段）在旧数据里根本
        不存在，精确匹配必然全部落空、被当成新行，导致库存翻倍。
        归组后旧的「一行一 SKU」会被原地改写成新的明细行，id / 备注 / 责任人全部保留；
        组内多出来的新行才插入，剩下的旧行按 keep_missing 决定是否下架。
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

    # ---------- 仓库别名归一（兼容历史遗留的「空代码」仓库名） ----------
    # 背景：读取器曾为 Shopee 产出「Shopee-泰国-」（仓库代码列读到空）这类名字，
    # 后续版本修正为「Shopee-泰国-TH-BKK-03」。业务键含仓库名，名字不同 → 同一批
    # 库存被判定为「旧行消失（下架）+ 新行插入」，数据翻倍且全部下架。
    # 兼容规则（保守，只处理明确的别名形态）：
    #   同 platform+country+warehouse_type 下，旧名 A 是新名 B 的前缀、且 A 的 code 为空、
    #   A 名字本身不以仓库代码字符结尾（排除 eBay-AU-AU / eBay-AU-AUME 这类两个真实仓库），
    #   → 把 A 视为 B 的别名：A 的库存行改挂 B，行 id/备注/责任人保留，然后删除空壳 A。
    # 幂等：归一后的下次导入，A 已不存在，规则自然不再触发。
    _merge_warehouse_aliases(db, warehouse_cache)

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
    if deactivate_scope_platforms:
        if not scope_wh_types:
            existing_q = existing_q.join(Warehouse, Warehouse.id == Inventory.warehouse_id)
        existing_q = existing_q.filter(Warehouse.platform.in_(deactivate_scope_platforms))
    if deactivate_scope_wh_type_names:
        if not scope_wh_types and not deactivate_scope_platforms:
            existing_q = existing_q.join(Warehouse, Warehouse.id == Inventory.warehouse_id)
        existing_q = existing_q.filter(Warehouse.warehouse_type.in_(deactivate_scope_wh_type_names))
    existing_by_key: Dict[tuple, Inventory] = {}
    existing_all = existing_q.all()
    for inv in existing_all:
        existing_by_key.setdefault(_existing_inventory_key(inv), inv)

    # 归组模式的配对池：组键 -> 按 id 升序的现有行队列
    regroup_pool: Dict[tuple, list] = {}
    if regroup_by:
        def _gkey(inv: Inventory) -> tuple:
            return regroup_by({
                "warehouse": {"name": inv.warehouse.name if inv.warehouse else ""},
                "sku": inv.sku,
            })
        # 只拿在架行参与配对；已下架的历史行不抢位置。
        # 旧行也按数量降序，与新行同口径配对（大配大）
        for inv in sorted([r for r in existing_all if r.is_active],
                          key=lambda r: (-(r.stock_qty or 0), r.id)):
            regroup_pool.setdefault(_gkey(inv), []).append(inv)

    def regroup_key(item: dict, wh_name: str) -> tuple:
        # 与 _gkey 同口径：用 item 的仓库名和 sku 构造
        return regroup_by({"warehouse": {"name": wh_name}, "sku": item.get("sku", "")})

    # 归组模式下的配对顺序：按库存数量从大到小。
    # 旧数据是一 SKU 一行（数量=该 SKU 全部库存），新数据按库龄段拆细，
    # 让旧的大行优先配给新表里最大的那段，备注/责任人才会落在真正的主批次上。
    def _sort_items(seq: list) -> list:
        return sorted(seq, key=lambda it: -(it.get("stock_qty") or 0))

    goods_counter = db.query(Goods).count()

    inserts = []      # 新行
    updates = []      # 命中行的更新（只含可变字段）
    seen_keys = set()  # 本次 Excel 出现过的业务键

    for wh_type in ["domestic", "overseas"]:
        items = data.get(wh_type, [])
        if regroup_by:
            # 大行优先配对（见 _sort_items 说明）；seen_keys 去重仍在下面按原逻辑做
            items = _sort_items(items)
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

            hit = None
            if regroup_by:
                # 归组重对：同一组（仓库+SKU）内按顺序逐条配对，见下方说明
                bucket = regroup_pool.get(regroup_key(item, wh_name))
                if bucket:
                    hit = bucket.pop(0)
            else:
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
    if regroup_by:
        # 归组模式下：组内配对剩下的旧行 = 源表里该 SKU 的明细行变少（如库龄段合并）
        rest = [inv for bucket in regroup_pool.values() for inv in bucket]
    else:
        rest = [inv for bkey, inv in existing_by_key.items() if bkey not in seen_keys]
    if not keep_missing:
        for inv in rest:
            if inv.is_active:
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
