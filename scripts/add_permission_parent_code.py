"""
增量迁移：permissions 表加 parent_code 列（平台 → 子权限两级树）。

幂等：列已存在则跳过。默认 dry-run，需要实际执行加 --apply。

用法：
    python -m scripts.add_permission_parent_code            # 只检查
    python -m scripts.add_permission_parent_code --apply    # 执行
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text
from app.database import engine


def column_exists(conn, table: str, column: str) -> bool:
    sql = text(
        """
        SELECT COUNT(*) FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c
        """
    )
    return conn.execute(sql, {"t": table, "c": column}).scalar() > 0


def index_exists(conn, table: str, index: str) -> bool:
    sql = text(
        """
        SELECT COUNT(*) FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND INDEX_NAME = :i
        """
    )
    return conn.execute(sql, {"t": table, "i": index}).scalar() > 0


def main(apply: bool) -> None:
    with engine.begin() as conn:
        has_col = column_exists(conn, "permissions", "parent_code")
        has_idx = index_exists(conn, "permissions", "ix_permissions_parent_code")
        print(f"parent_code 列存在: {has_col} / 索引存在: {has_idx}")

        if not apply:
            print("dry-run，未做任何改动（加 --apply 执行）")
            return

        if not has_col:
            conn.execute(text(
                "ALTER TABLE permissions ADD COLUMN parent_code VARCHAR(100) NULL "
                "COMMENT '父节点权限码'"
            ))
            print("已添加列 parent_code")
        if not has_idx:
            conn.execute(text(
                "CREATE INDEX ix_permissions_parent_code ON permissions (parent_code)"
            ))
            print("已添加索引 ix_permissions_parent_code")
        if has_col and has_idx:
            print("无需迁移")


if __name__ == "__main__":
    main("--apply" in sys.argv)
