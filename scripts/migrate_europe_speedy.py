"""
一次性迁移：把「欧洲速派捷」从亚马逊平台拆成独立平台。

做三件事（全程可回滚，dry_run=True 时不提交）：
  1. 权限：新增 platform:欧洲速派捷，并授予所有「原持有 platform:亚马逊」的角色
     （不动 amazon / 亚马逊 角色原有权限，只增不减，避免有人突然看不到数据）
  2. 仓库：warehouse.platform 亚马逊 → 欧洲速派捷，且 warehouse_type='派速捷德国'
     仓库名同步从「亚马逊-派速捷德国-DE06」改为「欧洲速派捷-派速捷德国-DE06」
  3. 库存：由 batch_import 重新 upsert（新仓 + 新业务键 → 新行），
     再把亚马逊平台下仓库类型为「派速捷德国」的旧行标记下架

用法：
    .venv/Scripts/python.exe scripts/migrate_europe_speedy.py          # 只看计划
    .venv/Scripts/python.exe scripts/migrate_europe_speedy.py --apply  # 真正执行
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal
from app.models.inventory import Inventory, Warehouse
from app.models.rbac import Permission, Role
from app.core.excel_reader import read_europe_speedy_inventory
from app.crud import inventory as crud_inventory

PLATFORM = "欧洲速派捷"
OLD_PLATFORM = "亚马逊"
WAREHOUSE_TYPE = "派速捷德国"
PERM_CODE = f"platform:{PLATFORM}"

APPLY = "--apply" in sys.argv


def main():
    db = SessionLocal()
    try:
        # ---------- 1. 权限 ----------
        perm = db.query(Permission).filter(Permission.code == PERM_CODE).first()
        print(f"[权限] {PERM_CODE} 已存在: {bool(perm)}")

        holder_roles = [
            r for r in db.query(Role).all()
            if any(p.code == f"platform:{OLD_PLATFORM}" for p in r.permissions)
        ]
        print(f"[权限] 现有 platform:{OLD_PLATFORM} 的角色: {[r.code for r in holder_roles]}")

        if not perm:
            perm = Permission(name=f"{PLATFORM}平台", code=PERM_CODE, type="platform")
            if APPLY:
                db.add(perm)
                db.flush()
        # admin 是超管（get_visible_platforms 直接返回 None），不需要显式授权
        for r in holder_roles:
            if r.code == "admin":
                continue
            if perm in r.permissions:
                continue
            print(f"[权限] 授予角色 {r.code}({r.name}) → {PERM_CODE}")
            if APPLY:
                r.permissions.append(perm)

        # ---------- 2. 仓库 ----------
        whs = (
            db.query(Warehouse)
            .filter(Warehouse.platform == OLD_PLATFORM,
                    Warehouse.warehouse_type == WAREHOUSE_TYPE)
            .all()
        )
        print(f"[仓库] 需迁移的仓库: {[(w.id, w.name) for w in whs]}")
        for w in whs:
            new_name = w.name.replace(f"{OLD_PLATFORM}-", f"{PLATFORM}-", 1)
            print(f"[仓库] id={w.id} {w.name} → {new_name} (platform={PLATFORM})")
            if APPLY:
                w.platform = PLATFORM
                w.name = new_name
        if APPLY:
            db.flush()

        # ---------- 3. 库存 ----------
        items = read_europe_speedy_inventory()
        print(f"[库存] 源文件读取 {len(items)} 行，仓库名: {sorted({i['warehouse']['name'] for i in items})}")

        # 先导入新平台的库存（新仓库名 → 新 warehouse 行 → 新库存行）。
        # scope 只限定到新平台，避免重新导入时把亚马逊其他仓库误判成「本次消失」而下架。
        if APPLY:
            stats = crud_inventory.batch_import(
                db, {"domestic": [], "overseas": items},
                scope_wh_types=["overseas"],
                deactivate_scope_platforms=[PLATFORM],
                commit=False,
            )
            print(f"[库存] 导入完成: 新增 {stats['inserted']} / 更新 {stats['updated']} / 下架 {stats['deactivated']}")
        else:
            print("[库存] dry-run，未写入。加 --apply 执行")

        # 旧行（迁移后仍是亚马逊平台 + 派速捷德国）标记下架，数据保留可查
        stale = (
            db.query(Inventory)
            .join(Warehouse, Warehouse.id == Inventory.warehouse_id)
            .filter(Warehouse.platform == OLD_PLATFORM,
                    Warehouse.warehouse_type == WAREHOUSE_TYPE)
            .all()
        )
        print(f"[库存] 待下架的旧亚马逊行: {len(stale)}")
        if APPLY:
            for inv in stale:
                inv.is_active = False
            db.commit()

        # ---------- 汇总 ----------
        rows = (
            db.query(Inventory)
            .join(Warehouse, Warehouse.id == Inventory.warehouse_id)
            .filter(Warehouse.platform == PLATFORM)
            .all()
        )
        active = [r for r in rows if r.is_active]
        print(f"[结果] {PLATFORM} 平台库存行: 总 {len(rows)}，在架 {len(active)}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
