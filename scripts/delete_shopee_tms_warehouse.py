"""删除空壳仓库「Shopee-印度尼西亚-印尼仓-tms」（id=134）。

背景：2026-11-26 Shopee 换新源表后，旧仓库 134 整体下架（is_active=0），
其 135 行库存（SKU 与 135 三宝垄仓库完全重叠）源表中已不存在，属于历史残留。

默认 dry-run，--apply 才执行；执行前备份 backup_delete_shopee_tms_warehouse.json。

用法：
    .venv/Scripts/python.exe scripts/delete_shopee_tms_warehouse.py
    .venv/Scripts/python.exe scripts/delete_shopee_tms_warehouse.py --apply
"""
import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv()

from app.database import SessionLocal
from app.models.inventory import Inventory, Warehouse

TARGET_NAME = "Shopee-印度尼西亚-印尼仓-tms"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正执行删除（默认只打印计划）")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        whs = db.query(Warehouse).filter(Warehouse.name == TARGET_NAME).all()
        if not whs:
            print(f"[跳过] 未找到仓库：{TARGET_NAME}")
            return
        if len(whs) > 1:
            print(f"[中止] 匹配到多个同名仓库：{[(w.id, w.name) for w in whs]}")
            return
        w = whs[0]

        invs = db.query(Inventory).filter(Inventory.warehouse_id == w.id).all()
        active = [i for i in invs if getattr(i, "is_active", False)]
        owners = [i for i in invs if (i.owner or "").strip()]

        print(f"仓库 id={w.id} name={w.name} platform={w.platform} type={w.type} warehouse_type={w.warehouse_type}")
        print(f"库存行：共 {len(invs)}，在架 {len(active)}，带责任人 {len(owners)}")

        if active:
            print("[中止] 该仓库仍有在架库存，拒绝删除（需先确认是否还有源表数据）")
            return

        # 备份
        backup = {
            "warehouse": {
                "id": w.id, "name": w.name, "code": w.code, "platform": w.platform,
                "type": w.type, "country": w.country, "warehouse_type": w.warehouse_type,
            },
            "inventory": [
                {
                    "id": i.id, "sku": i.sku, "stock_qty": i.stock_qty,
                    "available_qty": i.available_qty, "frozen_qty": i.frozen_qty,
                    "is_active": i.is_active, "owner": i.owner, "remark": i.remark,
                }
                for i in invs
            ],
        }
        backup_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "backup_delete_shopee_tms_warehouse.json",
        )
        with open(backup_path, "w", encoding="utf-8") as f:
            json.dump(backup, f, ensure_ascii=False, indent=2)
        print(f"[备份] {backup_path}")

        if not args.apply:
            print("[dry-run] 未执行删除；加 --apply 才真正删除")
            return

        # 删除
        for i in invs:
            db.delete(i)
        db.delete(w)
        db.commit()
        print(f"[完成] 已删除仓库 {w.id} {TARGET_NAME} 及其 {len(invs)} 行库存")
    finally:
        db.close()


if __name__ == "__main__":
    main()
