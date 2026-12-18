"""把姓名为 admin 的账号 id 改成 1，原 id=1 等其余账号顺延。

规则：
- 找到 name == 'admin' 的用户（当前 id=4），目标 id=1
- 为避免主键冲突：先把所有用户 id 挪到一个临时区间（仅改 id），再按最终目标 id 写回
- 最终顺序：admin → id=1；原 id 升序的其余用户 → 从 2 开始依次顺延
- 同步更新引用 users.id 的列：
  - user_roles.user_id（有外键约束，需先关 foreign_key_checks）
  - user_name_change_logs.user_id / operator_id
  - inventory_export_logs.user_id

默认 dry-run，--apply 才执行；执行前写 backup_rename_admin_id1.json。

用法：
    .venv/Scripts/python.exe scripts/make_admin_id_1.py
    .venv/Scripts/python.exe scripts/make_admin_id_1.py --apply
"""
import argparse
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv

load_dotenv()

from sqlalchemy import text

from app.database import SessionLocal

BACKUP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup_rename_admin_id1.json")


def load_state(db):
    users = db.execute(text("SELECT id, name, email FROM users ORDER BY id")).fetchall()
    roles = db.execute(text("SELECT id, user_id, role_id FROM user_roles ORDER BY id")).fetchall()
    name_logs = db.execute(text("SELECT id, user_id, operator_id, old_name, new_name FROM user_name_change_logs ORDER BY id")).fetchall()
    export_logs = db.execute(text("SELECT id, user_id, user_name, user_email FROM inventory_export_logs ORDER BY id")).fetchall()
    return users, roles, name_logs, export_logs


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正执行（默认只打印计划）")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        users, roles, name_logs, export_logs = load_state(db)

        admin = next((u for u in users if u.name == "admin"), None)
        if not admin:
            print("[中止] 未找到 name == 'admin' 的用户")
            return

        # 计算目标 id 映射：admin → 1，其余按原 id 升序 → 2,3,4...
        old_ids = [u.id for u in users]
        new_ids = sorted(i for i in range(1, len(users) + 1) if i not in set(old_ids) or True)
        # 目标 id 就是 1..N 的连续整数（1 给 admin）
        old_sorted = sorted(old_ids)
        mapping = {}
        mapping[admin.id] = 1
        nxt = 2
        for oid in old_sorted:
            if oid == admin.id:
                continue
            mapping[oid] = nxt
            nxt += 1

        print("用户 id 变更计划：")
        for oid, nid in mapping.items():
            u = next(x for x in users if x.id == oid)
            print(f"  id {oid} ({u.name}, {u.email}) -> {nid}")
        if not args.apply:
            print("(dry-run) 传 --apply 才会执行")
            return

        # 备份
        backup = {
            "created_at": datetime.now().isoformat(),
            "users": [{"id": u.id, "name": u.name, "email": u.email} for u in users],
            "user_roles": [{"id": r.id, "user_id": r.user_id, "role_id": r.role_id} for r in roles],
            "user_name_change_logs": [
                {"id": x.id, "user_id": x.user_id, "operator_id": x.operator_id, "old_name": x.old_name, "new_name": x.new_name}
                for x in name_logs
            ],
            "inventory_export_logs": [
                {"id": x.id, "user_id": x.user_id, "user_name": x.user_name, "user_email": x.user_email}
                for x in export_logs
            ],
            "mapping": {str(k): v for k, v in mapping.items()},
        }
        with open(BACKUP_PATH, "w", encoding="utf-8") as f:
            json.dump(backup, f, ensure_ascii=False, indent=2)
        print(f"备份已写入 {BACKUP_PATH}")

        # 临时区间起点：确保不与任何现有 id 冲突（负值）
        # 1) 关闭外键检查（会话级）
        db.execute(text("SET FOREIGN_KEY_CHECKS = 0"))

        # 2) 所有用户 id 挪到临时负值
        for oid, _ in mapping.items():
            db.execute(text("UPDATE users SET id = :tmp WHERE id = :old"), {"tmp": -oid, "old": oid})

        # 3) 写回最终 id
        for oid, nid in mapping.items():
            db.execute(text("UPDATE users SET id = :new WHERE id = :old"), {"new": nid, "old": -oid})

        # 4) 同步引用列（用 mapping 把旧 id 映射到新 id）
        def mig_col(table, col):
            for oid, nid in mapping.items():
                db.execute(text(f"UPDATE {table} SET {col} = :n WHERE {col} = :o"), {"n": nid, "o": oid})

        for col in ("user_id",):
            mig_col("user_roles", col)
        mig_col("user_name_change_logs", "user_id")
        mig_col("user_name_change_logs", "operator_id")
        mig_col("inventory_export_logs", "user_id")

        # 5) 恢复外键检查
        db.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
        db.commit()

        # 校验
        print("校验：")
        print("  users:", db.execute(text("SELECT id, name, email FROM users ORDER BY id")).fetchall())
        print("  user_roles:", db.execute(text("SELECT id, user_id, role_id FROM user_roles ORDER BY user_id")).fetchall())
        print("  name logs:", db.execute(text("SELECT id, user_id, operator_id FROM user_name_change_logs")).fetchall())
        print("  export logs by user_id:", db.execute(text("SELECT user_id, COUNT(*) FROM inventory_export_logs GROUP BY user_id")).fetchall())
        # 外键孤儿检查
        orphan = db.execute(text("SELECT COUNT(*) FROM user_roles ur LEFT JOIN users u ON u.id = ur.user_id WHERE u.id IS NULL")).scalar()
        print("  user_roles orphan:", orphan)
    finally:
        db.close()


if __name__ == "__main__":
    main()
