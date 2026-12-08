"""
一次性迁移：按业务口径重命名国内仓仓库。

规则（与 app/core/excel_reader.py 的 DOMESTIC_WAREHOUSE_NAME_RULES 同源）：
    澳霖金蝶云  成品库        → 澳霖成品仓
    捷顺金蝶云  洁具成品仓库   → 捷顺成品仓

为什么必须先改库再导入：
    batch_import 用 (name, type, warehouse_type) 找仓库。只改读取器不改库的话，
    新名字找不到对应仓库 → 新建一个仓 → 旧仓的库存行因为「本次没出现」被整体下架，
    而新仓又没有历史备注/责任人，看起来就像数据丢了一批。

做法：
    只改 warehouse.name 与 warehouse.code，id 不变 → 库存行、备注、责任人、批次明细全部原地保留；
    改成同一个名字（前端「仓库」列展示的就是 code，必须与 name 一致）；
    源表原仓名仍保留在每行库存的 raw_data["仓库名称"] 里，需要回溯时查得到。

幂等：已经是新名字的仓库会被跳过，可以重复执行。

用法：
    .venv/Scripts/python.exe scripts/rename_domestic_warehouses.py          # 只看计划
    .venv/Scripts/python.exe scripts/rename_domestic_warehouses.py --apply  # 真正执行
"""
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal
from app.models.inventory import Inventory, Warehouse
from app.core.excel_reader import DOMESTIC_WAREHOUSE_NAME_RULES

BACKUP_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "backups",
    "backup_domestic_warehouse_rename.json",
)

APPLY = "--apply" in sys.argv


def _target_name(platform: str, source_name: str) -> str:
    """按规则表取目标名；未命中规则返回空串（不动）"""
    return (DOMESTIC_WAREHOUSE_NAME_RULES.get(platform) or {}).get(source_name, "")


def _all_target_names() -> set:
    """规则表里出现过的全部目标名（用于识别「已经改过了」）"""
    names = set()
    for rules in DOMESTIC_WAREHOUSE_NAME_RULES.values():
        names.update(rules.values())
    return names


def main():
    db = SessionLocal()
    try:
        warehouses = (
            db.query(Warehouse)
            .filter(Warehouse.type == "domestic")
            .order_by(Warehouse.id)
            .all()
        )

        plan = []
        for w in warehouses:
            # 源表原仓名可能在 name（未迁移过）或 code（已迁移过一次）里，
            # 两处都试一遍，脚本才能重复执行
            target = _target_name(w.platform, w.code or "") or _target_name(w.platform, w.name or "")
            rows = db.query(Inventory).filter(Inventory.warehouse_id == w.id).count()
            active = (
                db.query(Inventory)
                .filter(Inventory.warehouse_id == w.id, Inventory.is_active == True)  # noqa: E712
                .count()
            )
            if not target:
                # 已经是规则表里的目标名（跑过一次后再跑）也算「无需改」
                already = w.name in _all_target_names()
                if already:
                    print(f"[无需改] id={w.id} {w.name} 已是目标名（库存 {active}/{rows}）")
                else:
                    print(f"[跳过] id={w.id} {w.name}（平台 {w.platform} / code {w.code} 不在规则表里，保持原样）")
                continue
            if w.name == target and w.code == target:
                print(f"[无需改] id={w.id} {w.name} 已是目标名（库存 {active}/{rows}）")
                continue
            print(f"[改名] id={w.id} name {w.name} → {target} / code {w.code} → {target}（库存 {active}/{rows}）")
            plan.append((w, target, rows))

        # 目标名是否已被别的仓库占用（同名 + 同 type + 同 warehouse_type 会冲突）
        for w, target, _ in plan:
            clash = (
                db.query(Warehouse)
                .filter(Warehouse.name == target,
                        Warehouse.type == w.type,
                        Warehouse.warehouse_type == w.warehouse_type,
                        Warehouse.id != w.id)
                .first()
            )
            if clash:
                print(f"[冲突] {target} 已存在于 id={clash.id}，请先人工合并，本次中止")
                return

        if not plan:
            print("[结果] 没有需要改名的仓库")
            return

        if not APPLY:
            print(f"[备份] dry-run：将写入 {BACKUP_PATH}")
            print("[执行] dry-run，未写入。加 --apply 执行")
            return

        backup = {
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "warehouses": [
                {"id": w.id, "name": w.name, "new_name": target, "code": w.code,
                 "platform": w.platform, "type": w.type,
                 "warehouse_type": w.warehouse_type, "inventory_rows": rows}
                for w, target, rows in plan
            ],
        }
        with open(BACKUP_PATH, "w", encoding="utf-8") as f:
            json.dump(backup, f, ensure_ascii=False, indent=2)
        print(f"[备份] 已写入 {BACKUP_PATH}")

        for w, target, _ in plan:
            w.name = target
            w.code = target
        db.commit()
        print(f"[完成] 已重命名 {len(plan)} 个仓库（name 与 code 同步）")

        print("[校验] 国内仓仓库现状:")
        for w in db.query(Warehouse).filter(Warehouse.type == "domestic").order_by(Warehouse.id).all():
            active = (
                db.query(Inventory)
                .filter(Inventory.warehouse_id == w.id, Inventory.is_active == True)  # noqa: E712
                .count()
            )
            total = db.query(Inventory).filter(Inventory.warehouse_id == w.id).count()
            print(f"    id={w.id} {w.name} code={w.code} 在架/总 = {active}/{total}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
