"""
一次性迁移：inventory 表新增 unmatched_warehouse_id 列。

背景：Shopee 印尼源表已没有「仓库」列，需求是「SKU 能在库里匹配上就带仓库，
匹配不上则仓库为空」。但 inventory.warehouse_id 是 NOT NULL（列表按平台/国家
筛选全靠 join warehouse），所以用一列「影子仓库」实现展示层置空：
  - warehouse_id            → 始终指向真实仓库（保证筛选/权限/统计口径不变）
  - unmatched_warehouse_id  → 非空表示「这条的仓库在页面上应显示为空」，
                              值即 SKU 匹配上时本该用的那个仓库

用法：
    .venv/Scripts/python.exe scripts/add_unmatched_warehouse_id.py          # 只看
    .venv/Scripts/python.exe scripts/add_unmatched_warehouse_id.py --apply  # 执行
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text, inspect

from app.database import engine

APPLY = "--apply" in sys.argv

DDL = (
    "ALTER TABLE inventory "
    "ADD COLUMN unmatched_warehouse_id INT NULL COMMENT '未匹配SKU的原仓库（仅展示层置空）', "
    "ADD INDEX ix_inventory_unmatched_warehouse_id (unmatched_warehouse_id), "
    "ADD CONSTRAINT fk_inventory_unmatched_warehouse "
    "FOREIGN KEY (unmatched_warehouse_id) REFERENCES warehouse(id) ON DELETE SET NULL"
)


def main():
    insp = inspect(engine)
    cols = [c["name"] for c in insp.get_columns("inventory")]
    print(f"[检查] inventory 现有列数: {len(cols)}")
    if "unmatched_warehouse_id" in cols:
        print("[跳过] 列已存在，无需迁移")
        return
    print(f"[计划] {DDL}")
    if not APPLY:
        print("[dry-run] 加 --apply 执行")
        return
    with engine.begin() as conn:
        conn.execute(text(DDL))
    print("[完成] 已新增 unmatched_warehouse_id 列")


if __name__ == "__main__":
    main()
