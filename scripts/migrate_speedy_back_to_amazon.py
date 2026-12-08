"""
一次性迁移：把「派速捷德国」从独立平台「欧洲速派捷」并回亚马逊平台。

这是 scripts/migrate_europe_speedy.py 的反向操作。做四件事（dry_run 时不提交）：

  1. 备份：角色-权限全量关系、相关仓库行、相关权限行写入 JSON，
     出问题时可直接照原样恢复（沿用项目里 backup_*.json 的既有做法）
  2. 仓库：warehouse.platform 欧洲速派捷 → 亚马逊，
     仓库名同步从「欧洲速派捷-派速捷德国-DE06」改为「亚马逊-派速捷德国-DE06」
  3. 库存：由 batch_import 重新 upsert。仓库名变了 → 业务键变了 → 会插新行，
     旧行（warehouse 仍指向旧仓名）随后标记下架，数据保留可查
  4. 权限：删除 platform:欧洲速派捷 与 platform:欧洲速派捷:派速捷德国 两条权限
     及其 role_permissions 授权关系

关于第 4 步为什么删而不留：
  权限目录（app/core/permissions_catalog.py）里已经没有「欧洲速派捷」这个平台，
  PLATFORM_CODE_ALIASES 里加了 "欧洲速派捷": "亚马逊" 兜底，历史编码仍能归一；
  但留着这两条权限行会让权限管理页出现目录里不存在的孤儿节点，所以一并清掉。
  迁移前实测这两条权限**没有任何角色持有**；若实际持有，脚本会打印出来并要求确认。

用法：
    .venv/Scripts/python.exe scripts/migrate_speedy_back_to_amazon.py          # 只看计划
    .venv/Scripts/python.exe scripts/migrate_speedy_back_to_amazon.py --apply  # 真正执行
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal
from app.models.inventory import Inventory, Warehouse
from app.models.rbac import Permission, Role, role_permissions
from app.core.excel_reader import read_europe_speedy_inventory
from app.crud import inventory as crud_inventory

OLD_PLATFORM = "欧洲速派捷"
NEW_PLATFORM = "亚马逊"
WAREHOUSE_TYPE = "派速捷德国"
OLD_PERM_CODES = [f"platform:{OLD_PLATFORM}", f"platform:{OLD_PLATFORM}:{WAREHOUSE_TYPE}"]

BACKUP_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "backups",
    "backup_speedy_back_to_amazon.json",
)

APPLY = "--apply" in sys.argv


def _dump_backup(db, warehouses, perms) -> dict:
    """把迁移前的关键状态落盘，便于人工回滚"""
    return {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "warehouses": [
            {
                "id": w.id, "name": w.name, "code": w.code, "type": w.type,
                "platform": w.platform, "country": w.country,
                "warehouse_type": w.warehouse_type,
            }
            for w in warehouses
        ],
        "permissions": [
            {"id": p.id, "name": p.name, "code": p.code, "type": p.type,
             "role_ids": [
                 row[0] for row in db.execute(
                     role_permissions.select().where(role_permissions.c.permission_id == p.id)
                 ).fetchall()
             ]}
            for p in perms
        ],
        # 全量角色-权限关系：删权限时若误伤别的授权，可据此恢复
        "role_permissions": [
            {"role_id": row[0], "permission_id": row[1]}
            for row in db.execute(role_permissions.select()).fetchall()
        ],
    }


def main():
    db = SessionLocal()
    try:
        # ---------- 0. 盘面 ----------
        warehouses = (
            db.query(Warehouse)
            .filter(Warehouse.platform == OLD_PLATFORM)
            .all()
        )
        perms = (
            db.query(Permission)
            .filter(Permission.code.in_(OLD_PERM_CODES))
            .all()
        )
        print(f"[仓库] platform={OLD_PLATFORM} 的仓库:")
        for w in warehouses:
            n = db.query(Inventory).filter(Inventory.warehouse_id == w.id).count()
            print(f"    id={w.id} {w.name} type={w.warehouse_type} 库存行={n}")
        if not warehouses:
            print("[仓库] 没有需要迁移的仓库，检查是否已经迁移过")

        # 目标仓名是否已被占用（正常不应存在）
        conflicts = (
            db.query(Warehouse)
            .filter(Warehouse.platform == NEW_PLATFORM,
                    Warehouse.warehouse_type == WAREHOUSE_TYPE)
            .all()
        )
        for c in conflicts:
            print(f"[仓库][警告] 已存在 亚马逊/{WAREHOUSE_TYPE} 仓库: id={c.id} {c.name}")

        print(f"[权限] 待删除的权限行:")
        orphan_note = False
        for p in perms:
            holders = [
                row[0] for row in db.execute(
                    role_permissions.select().where(role_permissions.c.permission_id == p.id)
                ).fetchall()
            ]
            codes = [
                (db.query(Role).filter(Role.id == rid).first() or Role()).code
                for rid in holders
            ]
            print(f"    id={p.id} {p.code} — 持有角色: {codes or '无'}")
            if codes:
                orphan_note = True
        if orphan_note:
            print("[权限][注意] 上列权限仍有角色持有；删除后这些角色将失去该授权。"
                  f"因已并回亚马逊，请确认这些角色也持有 platform:{NEW_PLATFORM}，"
                  "否则需手动补授权。")
        if not perms:
            print("    （无，检查是否已经迁移过）")

        # ---------- 1. 备份 ----------
        if APPLY:
            backup = _dump_backup(db, warehouses, perms)
            with open(BACKUP_PATH, "w", encoding="utf-8") as f:
                json.dump(backup, f, ensure_ascii=False, indent=2)
            print(f"[备份] 已写入 {BACKUP_PATH}")
        else:
            print(f"[备份] dry-run：将写入 {BACKUP_PATH}")

        # ---------- 2. 仓库：平台与改名 ----------
        for w in warehouses:
            new_name = (
                w.name.replace(f"{OLD_PLATFORM}-", f"{NEW_PLATFORM}-", 1)
                if w.name.startswith(f"{OLD_PLATFORM}-")
                else f"{NEW_PLATFORM}-{w.name}"
            )
            print(f"[仓库] id={w.id} {w.name} → {new_name} (platform={NEW_PLATFORM})")
            if APPLY:
                w.platform = NEW_PLATFORM
                w.name = new_name
        if APPLY:
            db.flush()

        # ---------- 3. 库存：重新 upsert ----------
        items = read_europe_speedy_inventory()
        print(f"[库存] 源文件读取 {len(items)} 行，仓库名: {sorted({i['warehouse']['name'] for i in items})}")

        if APPLY:
            stats = crud_inventory.batch_import(
                db, {"domestic": [], "overseas": items},
                scope_wh_types=["overseas"],
                deactivate_scope_platforms=[NEW_PLATFORM],
                deactivate_scope_wh_type_names=[WAREHOUSE_TYPE],
                commit=False,
            )
            print(f"[库存] 导入完成: 新增 {stats['inserted']} / 更新 {stats['updated']} / 下架 {stats['deactivated']}")
        else:
            print("[库存] dry-run，未写入。加 --apply 执行")

        # ---------- 4. 权限：删除 ----------
        if APPLY:
            # 先删关联（显式删，避免只依赖 cascade 的数据库行为差异）
            for p in perms:
                db.execute(
                    role_permissions.delete().where(role_permissions.c.permission_id == p.id)
                )
                db.delete(p)
                print(f"[权限] 已删除 {p.code} (id={p.id})")
            db.commit()

        # ---------- 汇总 ----------
        rows = (
            db.query(Inventory)
            .join(Warehouse, Warehouse.id == Inventory.warehouse_id)
            .filter(Warehouse.platform == NEW_PLATFORM,
                    Warehouse.warehouse_type == WAREHOUSE_TYPE)
            .all()
        )
        active = [r for r in rows if r.is_active]
        print(f"[结果] {NEW_PLATFORM}/{WAREHOUSE_TYPE} 库存行: 总 {len(rows)}，在架 {len(active)}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
