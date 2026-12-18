"""
库存路由：导入 / 查询 / 汇总
所有接口均需 JWT 登录，导入类接口额外需要 data:import 权限。
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session, joinedload
from typing import Dict, List, Optional
from datetime import datetime
from urllib.parse import quote
import json

from app.database import get_db
from app.core.excel_reader import read_all_inventory
from app.core.excel_reader import pick_inbound_time
from app.core.security import get_current_user, require_permission
from app.core.inventory_export import export_inventory_xlsx, write_export_log
from app.crud import inventory as crud_inventory
from app.crud import rbac as crud_rbac
from app.models.inventory import Inventory
from app.schemas.inventory import ImportResult
from app.models.user import User
from app.core.owner_backfill import refresh_owner_map, apply_owner_backfill

router = APIRouter(prefix="/inventory", tags=["库存管理"])

# 导入「行数骤降」保护阈值：本次读取行数低于现有在架行数的该比例时中止导入。
# 场景：数据源文件缺失、Excel 被截断、读取到空 sheet —— 不保护的话会把大量库存误标为已下架。
MIN_IMPORT_RATIO = 0.5


# ========== 导入接口 ==========

@router.post("/import-all", summary="一键导入全部库存")
def import_all(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    一键读取 ERP 数据源目录下所有 Excel 文件并导入。

    导入方式为 **upsert（有则更新、无则新增）**，不再整表清空重建：
      - 同一业务键的库存行 id 保持不变，备注 / 责任人原样保留
      - 数量与导入时间刷新为本次数据
      - 本次 Excel 中消失的行标记为「已下架」，数据保留可查

    安全保护：若本次读到的行数不足现有在架行的一半，直接中止导入（多半是文件缺失或读错），
    避免一次异常导入把大量库存误标为下架。
    """
    try:
        data = read_all_inventory()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取Excel失败: {str(e)}")

    new_rows = len(data.get("domestic", [])) + len(data.get("overseas", []))
    if new_rows == 0:
        raise HTTPException(status_code=400, detail="未读取到任何库存数据，已中止导入")

    before = crud_inventory.count_active_inventory(db)
    if before > 0 and new_rows < before * MIN_IMPORT_RATIO:
        raise HTTPException(
            status_code=400,
            detail=(
                f"本次仅读取到 {new_rows} 行，远少于当前在架的 {before} 行，已中止导入。"
                f"请检查数据源文件是否缺失；确认无误后可调整阈值或改用分仓导入。"
            ),
        )

    # 清理旧的海外仓金蝶仓库记录（金蝶已迁移到国内仓；平台名后改为 澳霖金蝶云，两个名字都清）
    from app.models.inventory import Warehouse
    jindie_overseas_whs = db.query(Warehouse).filter(
        Warehouse.type == "overseas", Warehouse.platform.in_(["金蝶", "澳霖金蝶云"])
    ).all()
    jindie_wh_count = len(jindie_overseas_whs)
    for wh in jindie_overseas_whs:
        db.delete(wh)
    if jindie_wh_count:
        db.flush()

    # upsert 导入（保留 id / 备注 / 责任人；消失的行标记下架）
    stats = crud_inventory.batch_import(db, data)

    # 责任人回填：按映射表统一重算（手工改过的责任人会被映射表覆盖，属预期）
    owner_stats = apply_owner_backfill(db)

    return {
        "deleted_jindie_warehouses": jindie_wh_count,
        "imported": stats["total"],
        "inserted": stats["inserted"],
        "updated": stats["updated"],
        "deactivated": stats["deactivated"],
        "warehouses": stats["warehouses"],
        "goods": stats["goods"],
        "sku_mappings": stats["sku_mappings"],
        "owner_backfilled": owner_stats["updated"],
        "message": (
            f"成功导入 {stats['total']} 条库存（新增 {stats['inserted']} 条、更新 {stats['updated']} 条，"
            f"新下架 {stats['deactivated']} 条；仓库 {stats['warehouses']} 个，商品 {stats['goods']} 个，"
            f"清理旧金蝶海外仓 {jindie_wh_count} 个，责任人回填 {owner_stats['updated']} 行）"
        ),
    }


@router.post("/import/domestic", summary="仅导入国内仓库存")
def import_domestic(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    仅导入国内仓数据（澳霖金蝶云+澳霖）。

    走与 import-all 相同的 upsert 流程，因此：
      - 国内仓已有行的 id / 备注 / 责任人保留，数量与导入时间刷新
      - 国内仓本次缺失的行标记为已下架
      - **不会影响海外仓数据**（只比对 domestic 范围内的现有行）
    """
    from app.core.excel_reader import read_domestic_inventory
    try:
        items = read_domestic_inventory()
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取Excel失败: {str(e)}")

    if not items:
        raise HTTPException(status_code=400, detail="未读取到任何国内仓数据，已中止导入")

    before = crud_inventory.count_active_inventory(db, wh_types=["domestic"])
    if before > 0 and len(items) < before * MIN_IMPORT_RATIO:
        raise HTTPException(
            status_code=400,
            detail=f"本次仅读取到 {len(items)} 行，远少于当前在架的 {before} 行，已中止导入，请检查数据源文件。",
        )

    data = {"domestic": items, "overseas": []}
    # 只比对国内仓现有行：海外仓不参与，避免被误判为「本次消失」而标成下架
    stats = crud_inventory.batch_import(db, data, scope_wh_types=["domestic"])
    owner_stats = apply_owner_backfill(db)
    return ImportResult(
        warehouse_type="国内仓", total_rows=len(items),
        imported_rows=stats["total"], skipped_rows=0,
        message=(
            f"成功导入 {stats['total']} 条（新增 {stats['inserted']}、更新 {stats['updated']}、"
            f"新下架 {stats['deactivated']}；责任人回填 {owner_stats['updated']} 行）"
        ),
    )


@router.post("/import/europe-speedy", summary="仅导入派速捷德国库存（亚马逊平台）")
def import_europe_speedy(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    仅导入「海外仓/亚马逊/派速捷德国.xls」，归属 亚马逊 / 派速捷德国。

    与 import-all 相同的 upsert 语义：
      - 命中行 id / 备注 / 责任人保留，数量与入库时间刷新
      - 本次 Excel 中消失的行标记为已下架
      - **不影响其他仓**：下架比对限定在 海外仓 + 亚马逊 + warehouse_type=派速捷德国，
        亚马逊下其它仓（中邮德国/字米美国…）不会被误标下架
    """
    from app.core.excel_reader import read_europe_speedy_inventory
    try:
        items = read_europe_speedy_inventory()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取Excel失败: {str(e)}")

    if not items:
        raise HTTPException(status_code=400, detail="未读取到派速捷德国数据，请检查 海外仓/亚马逊/派速捷德国.xls")

    data = {"domestic": [], "overseas": items}
    stats = crud_inventory.batch_import(
        db, data,
        scope_wh_types=["overseas"],
        deactivate_scope_platforms=["亚马逊"],
        deactivate_scope_wh_type_names=["派速捷德国"],
    )
    return {
        "total_rows": len(items),
        "totalStock": sum(i.get("stock_qty") or 0 for i in items),
        "inserted": stats["inserted"],
        "updated": stats["updated"],
        "deactivated": stats["deactivated"],
        "warehouses": sorted({i["warehouse"]["name"] for i in items}),
        "message": (
            f"派速捷德国导入 {stats['total']} 条（新增 {stats['inserted']}、更新 {stats['updated']}、"
            f"下架 {stats['deactivated']}），库存合计 {sum(i.get('stock_qty') or 0 for i in items):g}"
        ),
    }


@router.post("/import/amazon/zhongyou-uk", summary="仅导入亚马逊-中邮英国")
def import_zhongyou_uk(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    仅导入「海外仓/亚马逊/中邮英国.xlsx」（新版报表）。

    新版表头：库龄分段 / 产品代码 / 产品名称 / 品类 / 仓库 / 入库单单号 / 可用数量 / 库龄 / 上架时间。
      - 产品代码带门店前缀（11529-YMJD-SZ-03）→ 去掉前缀匹配库里既有 SKU
      - 同一 (代码, 入库单, 库龄分段) 会因反复上架产生几十行快照，
        按用户口径**每行都计入库存**（上架时间进业务键）
      - 下架比对只限定在 亚马逊 / 中邮英国，不影响中邮德国、字米美国等其它仓
    """
    from app.core.excel_reader import read_amazon_inventory
    try:
        items = [i for i in read_amazon_inventory()
                 if i["warehouse"].get("warehouse_type") == "中邮英国"]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取Excel失败: {str(e)}")

    if not items:
        raise HTTPException(status_code=400, detail="未读取到中邮英国数据，请检查文件是否存在")

    stats = crud_inventory.batch_import(
        db, {"domestic": [], "overseas": items},
        scope_wh_types=["overseas"],
        deactivate_scope_platforms=["亚马逊"],
        deactivate_scope_wh_type_names=["中邮英国"],
    )
    total_stock = sum(i.get("stock_qty") or 0 for i in items)
    return {
        "total_rows": len(items),
        "totalStock": total_stock,
        "skuCount": len({i["sku"] for i in items}),
        "inserted": stats["inserted"],
        "updated": stats["updated"],
        "deactivated": stats["deactivated"],
        "warehouses": sorted({i["warehouse"]["name"] for i in items}),
        "message": (
            f"中邮英国导入 {stats['total']} 条（新增 {stats['inserted']}、更新 {stats['updated']}、"
            f"下架 {stats['deactivated']}），{len({i['sku'] for i in items})} 个 SKU，库存合计 {total_stock:g}"
        ),
    }


@router.post("/import/ebay", summary="仅导入 eBay AU/UK 库存")
def import_ebay(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    仅导入「海外仓/eBay」下的 AU仓库 / UK仓库。

    源表（新版）只提供「在库数量」这一个数量口径，并按**库龄段**把同一
    仓库+商品编码拆成多行（365天以上 7 件 / 61-90天 120 件 …），
    因此一行的库存明细 = 一条库存记录，库龄段进入业务键。

    旧库是「一 SKU 一行」且没有库龄字段，业务键对不上，所以这里用
    regroup_by 按「仓库 + 商品编码」归组重对：
      - 旧行原地改写成新明细行（id / 备注 / 责任人保留）
      - 组内新多出来的明细才插入
      - 源表里整个 SKU 都没出现的旧行 → 标记下架（数据保留可查）

    EWD 仓库在新表里已不存在 → 按规则整体标记下架。
    """
    from app.core.excel_reader import read_ebay_inventory
    try:
        items = read_ebay_inventory()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取Excel失败: {str(e)}")

    if not items:
        raise HTTPException(status_code=400, detail="未读取到 eBay 数据，请检查 海外仓/eBay 目录")

    def _group(item: dict) -> tuple:
        """归组键：仓库名 + 商品编码（仓库名称模糊匹配已在读取阶段归一）"""
        wh = (item.get("warehouse") or {}).get("name") or ""
        return (wh.strip().upper(), (item.get("sku") or "").strip().upper())

    stats = crud_inventory.batch_import(
        db, {"domestic": [], "overseas": items},
        scope_wh_types=["overseas"],
        deactivate_scope_platforms=["eBay"],
        keep_missing=False,
        regroup_by=_group,
    )
    return {
        "total_rows": len(items),
        "totalStock": sum(i.get("stock_qty") or 0 for i in items),
        "inserted": stats["inserted"],
        "updated": stats["updated"],
        "deactivated": stats["deactivated"],
        "warehouses": sorted({i["warehouse"]["name"] for i in items}),
        "message": (
            f"eBay 导入 {stats['total']} 条（写入/更新 {stats['updated']}、新增 {stats['inserted']}、"
            f"下架 {stats['deactivated']}），库存合计 {sum(i.get('stock_qty') or 0 for i in items):g}"
        ),
    }


@router.post("/import/tiktok", summary="仅导入 Tiktok 泰国/马来库存")
def import_tiktok(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    仅导入「海外仓/Tiktok」下的 泰国库存.xlsx / 马来库存.xlsx。

    新版表头（2026-12 起）：
      统计时间 / 主商品ID / 商家内部SKU / 主商品名称 / 主商品规格 / Barcode
      / 仓库代码 / 库存类型 / 仓内总库存 / 平均库龄 / 总体积 / 0-30天 … 360天以上
      - 数量口径从旧版的「总库存/可用库存」改为「仓内总库存」
      - 新增 8 个库龄档位，前端详情弹窗自动切成「库龄分档」视图
      - 仓库列改名：仓库名称/编码 → 仓库代码
    旧版表头仍兼容（读取器内部判断）。

    下架比对只限定在 Tiktok 平台，不影响其它平台；其他仓库仍保留备注/责任人。
    """
    from app.core.excel_reader import read_tiktok_inventory
    try:
        items = read_tiktok_inventory()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取Excel失败: {str(e)}")

    if not items:
        raise HTTPException(status_code=400, detail="未读取到 Tiktok 数据，请检查 海外仓/Tiktok 目录")

    # 商家内部SKU 被运营填成「主商品ID + 备注文字」时，会被规整成主商品ID（原始值留 raw_data）。
    # 库里旧行存的还是那串脏 SKU，按业务键对不上 → 会整批新增 + 旧行下架。
    # 这里先把脏 SKU 的历史行改写成规整后的 SKU，让业务键命中、原地更新（id/备注/责任人保留）。
    fixed = crud_inventory.migrate_legacy_tiktok_skus(db, items)

    stats = crud_inventory.batch_import(
        db, {"domestic": [], "overseas": items},
        scope_wh_types=["overseas"],
        deactivate_scope_platforms=["Tiktok"],
    )
    total_stock = sum(i.get("stock_qty") or 0 for i in items)
    return {
        "total_rows": len(items),
        "totalStock": total_stock,
        "skuCount": len({i["sku"] for i in items}),
        "inserted": stats["inserted"],
        "updated": stats["updated"],
        "deactivated": stats["deactivated"],
        "skuFixed": fixed,
        "warehouses": sorted({i["warehouse"]["name"] for i in items}),
        "message": (
            f"Tiktok 导入 {stats['total']} 条（新增 {stats['inserted']}、更新 {stats['updated']}、"
            f"下架 {stats['deactivated']}），{len({i['sku'] for i in items})} 个 SKU，库存合计 {total_stock:g}"
        ),
    }


@router.post("/owner-map/refresh", summary="刷新责任人映射并回填（读Excel）")
def owner_map_refresh(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    读取 责任人对应关系/亚马逊SKU明细.xlsx → upsert sku_owner_map（SKU与ASIN都入表）
    → 立即按映射回填 inventory.owner。
    Excel 更新后调用一次即可；一键导入后由 import-all 自动回填，无需手动调用。
    """
    try:
        map_stats = refresh_owner_map(db)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"读取责任人Excel失败: {str(e)}")

    apply_stats = apply_owner_backfill(db)
    return {
        "map_rows": map_stats["map_rows"],
        "backfilled": apply_stats["updated"],
        "by_path": apply_stats["by_path"],
        "message": (
            f"映射表已刷新 {map_stats['map_rows']} 条，回填库存 {apply_stats['updated']} 行"
            f"（{apply_stats['by_path']}）"
        ),
    }


# ========== 备注接口 ==========

@router.put("/remark", summary="更新库存备注")
def update_remark(
    data: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    更新单条库存备注：{inventory_id: int, remark: str}（清空传空串或 null）。
    备注手工维护，import-all 重新导入时按 仓库+SKU 相同自动保留。
    """
    inventory_id = data.get("inventory_id")
    if not isinstance(inventory_id, int):
        raise HTTPException(status_code=400, detail="inventory_id 必填且为整数")
    remark = data.get("remark")
    if remark is not None and not isinstance(remark, str):
        raise HTTPException(status_code=400, detail="remark 必须为字符串")
    if remark is not None and len(remark) > 100:
        raise HTTPException(status_code=400, detail="备注最长 100 字符")
    inv = crud_inventory.update_inventory_remark(db, inventory_id, remark)
    if not inv:
        raise HTTPException(status_code=404, detail="库存记录不存在")
    return {"inventory_id": inv.id, "remark": inv.remark}


@router.put("/owner", summary="更新库存责任人")
def update_owner(
    data: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("data:import")),
):
    """
    更新单条库存责任人：{inventory_id: int, owner: str}（清空传空串或 null）。
    多人用 + 连接，前端弹窗支持新增/删除/修改；重新导入时按 仓库+SKU 相同自动保留，
    但 Excel 责任人映射刷新（/owner-map/refresh）会按映射覆盖。
    """
    inventory_id = data.get("inventory_id")
    if not isinstance(inventory_id, int):
        raise HTTPException(status_code=400, detail="inventory_id 必填且为整数")
    owner = data.get("owner")
    if owner is not None and not isinstance(owner, str):
        raise HTTPException(status_code=400, detail="owner 必须为字符串")
    if owner is not None and len(owner) > 500:
        raise HTTPException(status_code=400, detail="责任人最长 500 字符")
    inv = crud_inventory.update_inventory_owner(db, inventory_id, owner)
    if not inv:
        raise HTTPException(status_code=404, detail="库存记录不存在")
    return {"inventory_id": inv.id, "owner": inv.owner}


# ========== 查询接口 ==========

@router.get("/list", summary="分页查询库存")
def list_inventory(
    pageNo: int = Query(1, ge=1, description="页码，从1开始"),
    pageSize: int = Query(20, ge=1, le=500, description="每页条数"),
    sku: Optional[str] = Query(None, description="模糊搜索SKU或名称"),
    warehouse_id: Optional[int] = Query(None, description="按仓库ID筛选"),
    wh_type: Optional[str] = Query(None, description="按仓库类型筛选: domestic/overseas"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """分页查询库存，返回 list + total + totalStock + warehouseCount + totalSkuNum（按角色平台+子权限两级过滤）"""
    scope = crud_rbac.get_visible_scope(db, current_user.id)
    items, total, stock_sum, wh_count, sku_num = crud_inventory.get_inventory_page(
        db, pageNo=pageNo, pageSize=pageSize, sku=sku,
        warehouse_id=warehouse_id, wh_type=wh_type,
        scope=scope,
    )
    return {
        "list": items,
        "total": total,
        "totalStock": stock_sum,
        "warehouseCount": wh_count,
        "totalSkuNum": sku_num,
        "pageNo": pageNo,
        "pageSize": pageSize,
    }


@router.get("/domestic", summary="分页查询国内仓库存")
def list_domestic(
    pageNo: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=500),
    sku: Optional[str] = Query(None, description="模糊搜索SKU或名称"),
    remark: Optional[str] = Query(None, description="模糊搜索备注"),
    stock_qty_min: Optional[float] = Query(None, description="可用库存区间下限（>= min，数字）"),
    stock_qty_max: Optional[float] = Query(None, description="可用库存区间上限（<= max，数字）"),
    platform: Optional[List[str]] = Query(None, description="按平台多选筛选（可重复传参）"),
    country: Optional[List[str]] = Query(None, description="按国家多选筛选（可重复传参）"),
    warehouse_type: Optional[List[str]] = Query(None, description="按数据来源文件名多选筛选（可重复传参）"),
    warehouse_ids: Optional[List[int]] = Query(None, description="按仓库 id 多选筛选（可重复传参）"),
    sort_by: Optional[str] = Query(None, description="排序字段，支持 stock_qty / inbound_at"),
    sort_order: Optional[str] = Query(None, description="排序方向: asc/desc"),
    include_inactive: bool = Query(False, description="是否包含已下架库存（默认只看在架）"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    分页查询国内仓库存，支持以下筛选方式（可组合）：
    - platform: 按平台多选筛选（platform=澳霖金蝶云&platform=捷顺金蝶云，IN 匹配；不传=全部平台）
    - country: 按国家多选筛选（country=泰国&country=马来西亚，IN 匹配）
    - warehouse_type: 按数据来源文件名多选筛选
    - warehouse_ids: 按仓库 id 多选筛选（仓库 tag 选择器传参）
    - sku: 模糊搜索SKU或名称
    - remark: 模糊搜索备注（包含匹配）
    - stock_qty_min / stock_qty_max: 可用库存区间（>= min / <= max，仅数字）
    - sort_by + sort_order: 排序（如 stock_qty + asc 按可用库存升序）
    - include_inactive: 是否把「已下架」的行也查出来（默认不含）
    返回数据按当前用户角色平台+子权限两级强制过滤。
    """
    scope = crud_rbac.get_visible_scope(db, current_user.id)
    items, total, stock_sum, wh_count, sku_num = crud_inventory.get_inventory_page(
        db, pageNo=pageNo, pageSize=pageSize, sku=sku, remark=remark,
        stock_qty_min=stock_qty_min, stock_qty_max=stock_qty_max,
        wh_type="domestic", platform=platform, country=country,
        warehouse_type=warehouse_type, warehouse_ids=warehouse_ids, scope=scope,
        sort_by=sort_by, sort_order=sort_order,
        is_active=None if include_inactive else True,
    )
    return {"list": items, "total": total, "totalStock": stock_sum,
            "warehouseCount": wh_count, "totalSkuNum": sku_num,
            "pageNo": pageNo, "pageSize": pageSize}


@router.get("/overseas", summary="分页查询海外仓库存")
def list_overseas(
    pageNo: int = Query(1, ge=1),
    pageSize: int = Query(20, ge=1, le=500),
    sku: Optional[str] = Query(None, description="模糊搜索SKU或名称"),
    owner: Optional[str] = Query(None, description="模糊搜索责任人"),
    remark: Optional[str] = Query(None, description="模糊搜索备注"),
    stock_qty_min: Optional[float] = Query(None, description="可用库存区间下限（>= min，数字）"),
    stock_qty_max: Optional[float] = Query(None, description="可用库存区间上限（<= max，数字）"),
    platform: Optional[List[str]] = Query(None, description="按平台多选筛选（可重复传参）"),
    country: Optional[List[str]] = Query(None, description="按国家多选筛选（可重复传参）"),
    warehouse_type: Optional[List[str]] = Query(None, description="按数据来源文件名多选筛选（可重复传参）"),
    warehouse_ids: Optional[List[int]] = Query(None, description="按仓库 id 多选筛选（可重复传参）"),
    sort_by: Optional[str] = Query(None, description="排序字段，支持 stock_qty / inbound_at"),
    sort_order: Optional[str] = Query(None, description="排序方向: asc/desc"),
    include_inactive: bool = Query(False, description="是否包含已下架库存（默认只看在架）"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    分页查询海外仓库存，支持以下筛选方式（可组合）：
    - platform: 按平台多选筛选（不传=全部平台；与 country 组合为 IN 匹配）
    - country: 按国家多选筛选（country=泰国&country=马来西亚）
    - warehouse_type: 按数据来源文件名多选筛选（如 "中邮英国" 对应 海外仓/亚马逊/中邮英国.xlsx）
    - warehouse_ids: 按仓库 id 多选筛选（仓库 tag 选择器传参）
    - sku: 模糊搜索SKU或名称
    - owner: 模糊搜索责任人（包含匹配，多人用 + 连接）
    - remark: 模糊搜索备注（包含匹配）
    - stock_qty_min / stock_qty_max: 可用库存区间（>= min / <= max，仅数字）
    - sort_by + sort_order: 排序（如 stock_qty + desc 按可用库存降序）
    - include_inactive: 是否把「已下架」的行也查出来（默认不含）
    返回数据按当前用户角色平台+子权限两级强制过滤。
    """
    scope = crud_rbac.get_visible_scope(db, current_user.id)
    items, total, stock_sum, wh_count, sku_num = crud_inventory.get_inventory_page(
        db, pageNo=pageNo, pageSize=pageSize, sku=sku, owner=owner, remark=remark,
        stock_qty_min=stock_qty_min, stock_qty_max=stock_qty_max,
        wh_type="overseas", platform=platform, country=country,
        warehouse_type=warehouse_type, warehouse_ids=warehouse_ids, scope=scope,
        sort_by=sort_by, sort_order=sort_order,
        is_active=None if include_inactive else True,
    )
    return {"list": items, "total": total, "totalStock": stock_sum,
            "warehouseCount": wh_count, "totalSkuNum": sku_num,
            "pageNo": pageNo, "pageSize": pageSize}


# ========== 库存详情（按入库批次展开） ==========

def _to_num(val) -> float:
    """批次数量转数字参与求和；'-' / 空 / 非数字一律按 0，不让脏数据把接口打挂"""
    try:
        return float(val)
    except (TypeError, ValueError):
        return 0.0


@router.get("/detail/{inventory_id}", summary="查询单条库存的入库批次明细")
def inventory_detail(
    inventory_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    返回某条库存的入库批次列表，供前端「库存详情」弹窗使用。

    列表接口为了减小返回体，raw_data.rows 只带第一行（业务字段），
    批次明细集中在这里返回。

    兼容两种数据来源：
      - 字米前置转运仓美国：raw_data.rows[1:] 每行是一个批次（入库ID/产品数量/入库时间/存放天数）
      - 字米美国：raw_data.rows 每行是一个批次（入库ID/库存/入库时间/存放天数）
    统一输出 {inbound_id, qty, inbound_time, days}，前端不必区分来源。
    """
    inv = db.query(Inventory).options(joinedload(Inventory.warehouse)).filter(Inventory.id == inventory_id).first()
    if not inv:
        raise HTTPException(status_code=404, detail="库存记录不存在")

    # 数据权限：与列表同源校验（平台+子权限两级），防止靠猜 id 越权查看其他平台数据
    scope = crud_rbac.get_visible_scope(db, current_user.id)
    if scope is not None:
        plats = scope.get("platforms") or []
        wh_ids = set(scope.get("warehouse_ids") or [])
        platform = inv.warehouse.platform if inv.warehouse else None
        if platform not in plats and inv.warehouse_id not in wh_ids:
            raise HTTPException(status_code=403, detail="无权查看该库存")

    raw = {}
    if inv.raw_data:
        try:
            raw = json.loads(inv.raw_data) or {}
        except (ValueError, TypeError):
            raw = {}
    rows = raw.get("rows") if isinstance(raw.get("rows"), list) else []
    # 汇总行的货架：字米前置转运仓的批次行自带「货架」，字米美国的源表没有货架列
    # （只有「国家(仓库)」），此时退回汇总行/raw_data 顶层的 货架，拿不到就显示 '-'。
    fallback_shelf = raw.get("货架")

    batches = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        inbound_id = r.get("入库ID")
        inbound_time = r.get("入库时间")
        # 批次判定必须有「入库ID」或「入库时间」其中之一。
        # 不能只看数量：字米前置转运仓的 rows[0] 是库存汇总行（带「库存」总数但没有入库ID/时间），
        # 只按数量判断会把它当成一个批次，弹窗里凭空多出一行「- / 100 / -」。
        if not inbound_id and not inbound_time:
            continue
        qty = r.get("库存") if r.get("库存") not in (None, "") else r.get("产品数量")
        batches.append({
            "inbound_id": inbound_id or "-",
            "shelf": r.get("货架") or fallback_shelf or "-",
            "qty": qty if qty not in (None, "") else "-",
            "inbound_time": inbound_time or "-",
            "days": r.get("存放天数"),
        })

    # ---- 展示层折叠 ----
    # 数据库里 raw_data.rows 严格保留源表全部行（业务要求，方便追溯原始 Excel）。
    # 但源表存在大量完全相同的行为（单个批次最多重复 820 行），原样返回会让弹窗表格
    # 拉出 800 多行一模一样的数据。这里只在**返回给前端时**按整行内容折叠，并给出 count，
    # 库里数据不动。
    folded = []
    index: Dict[tuple, dict] = {}
    for b in batches:
        k = (b["inbound_id"], b["shelf"], b["qty"], b["inbound_time"], b["days"])
        if k in index:
            index[k]["count"] += 1
            continue
        item = {**b, "count": 1}
        index[k] = item
        folded.append(item)

    # 代表入库时间：与导入时同一算法（有货批次里最早的那批），保证列表和弹窗口径一致
    inbound_at = inv.inbound_at
    if inbound_at is None and batches:
        inbound_at = pick_inbound_time(rows, qty_fields=("库存", "产品数量"))

    return {
        "id": inv.id,
        "sku": inv.sku,
        "name_cn": inv.name_cn,
        "warehouse": {
            "name": inv.warehouse.name,
            "warehouse_type": inv.warehouse.warehouse_type,
            "platform": inv.warehouse.platform,
        } if inv.warehouse else None,
        "inbound_at": inbound_at,
        "shelf": fallback_shelf or (folded[0]["shelf"] if folded else None),
        "rows": folded,
        # rawRows：源表原始行数（未折叠）；batchCount：折叠后的批次数
        "rawRows": len(batches),
        "batchCount": len(folded),
        "totalQty": sum(_to_num(b["qty"]) for b in batches),
    }


# ========== 导出接口 ==========

def _export_filename(scope: str, mode: str) -> str:
    """导出文件名：库存_国内仓_全量_20261127_134900.xlsx"""
    label = "国内仓" if scope == "domestic" else "海外仓"
    mode_label = "全量" if mode == "all" else "筛选"
    return f"库存_{label}_{mode_label}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"


def _build_export(scope: str, params: dict, db: Session, current_user: User):
    """
    导出的公共流程：权限校验 → 生成 xlsx → 写审计日志 → 返回文件流。
    平台数据权限与页面查询同源（get_visible_scope），无法通过前端传参越权。
    """
    mode = params.get("mode") or "filtered"
    if mode not in ("all", "filtered"):
        raise HTTPException(status_code=400, detail="mode 仅支持 all（全量）或 filtered（按筛选）")

    scope_filter = crud_rbac.get_visible_scope(db, current_user.id)

    # 先探一次是否有数据：空结果直接拒绝，避免用户只下到一个空表头文件
    _, total, _, _, _ = crud_inventory.get_inventory_page(
        db, pageNo=1, pageSize=1,
        sku=params.get("sku") if mode != "all" else None,
        owner=params.get("owner") if mode != "all" else None,
        remark=params.get("remark") if mode != "all" else None,
        stock_qty_min=params.get("stock_qty_min") if mode != "all" else None,
        stock_qty_max=params.get("stock_qty_max") if mode != "all" else None,
        wh_type=scope,
        platform=params.get("platform") if mode != "all" else None,
        country=params.get("country") if mode != "all" else None,
        warehouse_type=params.get("warehouse_type") if mode != "all" else None,
        warehouse_ids=params.get("warehouse_ids") if mode != "all" else None,
        scope=scope_filter,
    )
    if total == 0:
        raise HTTPException(status_code=400, detail="当前条件下没有可导出的数据")

    # 记录本次导出的实际筛选口径，供审计追溯
    filters_desc = {
        k: v for k, v in {
            "sku": params.get("sku"),
            "owner": params.get("owner"),
            "remark": params.get("remark"),
            "stock_qty_min": params.get("stock_qty_min"),
            "stock_qty_max": params.get("stock_qty_max"),
            "platform": params.get("platform"),
            "country": params.get("country"),
            "warehouse_type": params.get("warehouse_type"),
            "warehouse_ids": params.get("warehouse_ids"),
        }.items() if v
    }

    columns = crud_inventory.DOMESTIC_EXPORT_COLUMNS if scope == "domestic" \
        else crud_inventory.OVERSEAS_EXPORT_COLUMNS
    # 平台筛选现在是多选列表；不传 = 全部平台
    _platforms = params.get("platform") or []
    # eBay 专属列（库龄 / 库龄段内最大库龄）：只在筛选含 eBay 平台时追加，
    # 非 eBay 行没有对应源表字段，留空即可；与页面表格口径一致
    if scope == "overseas" and "eBay" in _platforms:
        columns = list(columns) + list(crud_inventory.EBAY_EXTRA_EXPORT_COLUMNS)
    # 派速捷德国专属列（库龄天数 / 库龄分布）：派速捷德国已并回亚马逊平台，
    # 所以判定条件是「筛选含亚马逊 + warehouse_type 含派速捷德国」而不是平台名
    if scope == "overseas" and "亚马逊" in _platforms \
            and "派速捷德国" in (params.get("warehouse_type") or []):
        columns = list(columns) + list(crud_inventory.EUROPE_SPEEDY_EXTRA_EXPORT_COLUMNS)

    try:
        buf, row_count = export_inventory_xlsx(
            db,
            scope=scope,
            columns=columns,
            sheet_title="国内仓" if scope == "domestic" else "海外仓",
            allowed_platforms=scope_filter,
            sku=params.get("sku"),
            owner=params.get("owner"),
            remark=params.get("remark"),
            stock_qty_min=params.get("stock_qty_min"),
            stock_qty_max=params.get("stock_qty_max"),
            platform=params.get("platform"),
            country=params.get("country"),
            warehouse_type=params.get("warehouse_type"),
            warehouse_ids=params.get("warehouse_ids"),
            mode=mode,
            filters_desc=filters_desc,
            sort_by=params.get("sort_by"),
            sort_order=params.get("sort_order"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    write_export_log(
        db, user=current_user, scope=scope, mode=mode,
        filters_desc=filters_desc, row_count=row_count,
    )

    filename = _export_filename(scope, mode)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            # 中文文件名必须走 filename*（URL 编码），否则浏览器下载后是乱码
            "Content-Disposition": (
                f"attachment; filename=\"{quote(filename)}\"; "
                f"filename*=UTF-8''{quote(filename)}"
            ),
            # 前端可读取导出行数用于提示（跨域下需显式暴露）
            "Access-Control-Expose-Headers": "Content-Disposition, X-Export-Rows",
            "X-Export-Rows": str(row_count),
        },
    )


@router.get("/export/domestic", summary="导出国内仓库存（xlsx）")
def export_domestic(
    mode: str = Query("filtered", description="all=全量 / filtered=按筛选"),
    sku: Optional[str] = Query(None, description="模糊搜索SKU或名称"),
    remark: Optional[str] = Query(None, description="模糊搜索备注"),
    stock_qty_min: Optional[float] = Query(None, description="可用库存区间下限（>= min，数字）"),
    stock_qty_max: Optional[float] = Query(None, description="可用库存区间上限（<= max，数字）"),
    platform: Optional[List[str]] = Query(None, description="按平台多选筛选（可重复传参）"),
    country: Optional[List[str]] = Query(None, description="按国家多选筛选（可重复传参）"),
    warehouse_type: Optional[List[str]] = Query(None, description="按数据来源文件名多选筛选（可重复传参）"),
    warehouse_ids: Optional[List[int]] = Query(None, description="按仓库 id 多选筛选（可重复传参）"),
    sort_by: Optional[str] = Query(None, description="排序字段，目前支持 stock_qty"),
    sort_order: Optional[str] = Query(None, description="排序方向: asc/desc"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("export:domestic")),
):
    """
    导出国内仓库存为 Excel。需要 export:domestic 权限（与海外仓导出分开控制）。
    - mode=all 时忽略全部筛选条件，导出该用户数据权限内的全部国内仓库存
    - mode=filtered 时按传入的筛选条件导出（与页面查询参数一致，platform 多选）
    - sort_by/sort_order 与页面当前排序保持一致
    """
    return _build_export("domestic", {
        "mode": mode, "sku": sku, "remark": remark, "stock_qty_min": stock_qty_min, "stock_qty_max": stock_qty_max, "platform": platform,
        "country": country, "warehouse_type": warehouse_type,
        "warehouse_ids": warehouse_ids,
        "sort_by": sort_by, "sort_order": sort_order,
    }, db, current_user)


@router.get("/export/overseas", summary="导出海外仓库存（xlsx）")
def export_overseas(
    mode: str = Query("filtered", description="all=全量 / filtered=按筛选"),
    sku: Optional[str] = Query(None, description="模糊搜索SKU或名称"),
    owner: Optional[str] = Query(None, description="模糊搜索责任人"),
    remark: Optional[str] = Query(None, description="模糊搜索备注"),
    stock_qty_min: Optional[float] = Query(None, description="可用库存区间下限（>= min，数字）"),
    stock_qty_max: Optional[float] = Query(None, description="可用库存区间上限（<= max，数字）"),
    platform: Optional[List[str]] = Query(None, description="按平台多选筛选（可重复传参）"),
    country: Optional[List[str]] = Query(None, description="按国家多选筛选（可重复传参）"),
    warehouse_type: Optional[List[str]] = Query(None, description="按数据来源文件名多选筛选（可重复传参）"),
    warehouse_ids: Optional[List[int]] = Query(None, description="按仓库 id 多选筛选（可重复传参）"),
    sort_by: Optional[str] = Query(None, description="排序字段，目前支持 stock_qty"),
    sort_order: Optional[str] = Query(None, description="排序方向: asc/desc"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("export:overseas")),
):
    """
    导出海外仓库存为 Excel。需要 export:overseas 权限（与国内仓导出分开控制）。
    参数口径与 /inventory/overseas 查询完全一致，含 platform 多选与 warehouse_ids。
    """
    return _build_export("overseas", {
        "mode": mode, "sku": sku, "owner": owner, "remark": remark, "stock_qty_min": stock_qty_min, "stock_qty_max": stock_qty_max,
        "platform": platform,
        "country": country, "warehouse_type": warehouse_type,
        "warehouse_ids": warehouse_ids,
        "sort_by": sort_by, "sort_order": sort_order,
    }, db, current_user)


# ========== 仓库列表 ==========

@router.get("/warehouses", summary="获取仓库列表")
def list_warehouses(
    wh_type: Optional[str] = Query(None, description="按类型筛选: domestic/overseas"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    获取仓库列表（按当前用户平台+子权限两级过滤，仅返回可见平台与被放行的仓库）。
    返回白名单字段 dict（id/name/code/platform/country/warehouse_type），避免 ORM 对象
    经信封中间件序列化成不可控结构。
    """
    scope = crud_rbac.get_visible_scope(db, current_user.id)
    whs = crud_inventory.get_warehouses(db, wh_type=wh_type, scope=scope)
    return [
        {
            "id": w.id,
            "name": w.name,
            "code": w.code,
            "type": w.type,
            "platform": w.platform,
            "country": w.country,
            "warehouse_type": w.warehouse_type,
        }
        for w in whs
    ]


# ========== 商品列表 ==========

@router.get("/goods", summary="获取商品列表")
def list_goods(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """获取商品列表"""
    return crud_inventory.get_goods_list(db, skip=skip, limit=limit)


# ========== 汇总 ==========

@router.get("/summary", summary="库存汇总统计")
def inventory_summary(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """库存汇总：总条数、总库存、仓库数、商品数、国内/海外分别多少（按角色平台+子权限两级过滤）"""
    scope = crud_rbac.get_visible_scope(db, current_user.id)
    return crud_inventory.get_inventory_summary(db, scope=scope)
