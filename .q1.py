from dotenv import load_dotenv
load_dotenv(".env")
from app.database import SessionLocal
from sqlalchemy import text
import json

db = SessionLocal()
try:
    rows = db.execute(text("""
        SELECT i.id, i.sku, i.name_cn, i.name_en, i.spec, i.stock_qty, i.is_active,
               i.owner, i.remark, i.inbound_ids, i.barcode, i.raw_data,
               w.id, w.name, w.platform, w.type, w.warehouse_type, i.imported_at
        FROM inventory i JOIN warehouse w ON w.id=i.warehouse_id
        WHERE i.sku LIKE 'GLGBP-2458%'
        ORDER BY i.sku
    """)).fetchall()
    for r in rows:
        raw = r[11] if isinstance(r[11], dict) else json.loads(r[11] or '{}')
        print("="*80)
        print("id", r[0], "sku", repr(r[1]))
        print("name_cn", repr(r[2]), "name_en", repr(r[3]), "spec", repr(r[4]))
        print("qty", r[5], "active", r[6], "owner", r[7], "remark", r[8])
        print("inbound_ids", r[9], "barcode", r[10])
        print("wh", r[12], "|", r[13], "|", r[14], "|", r[15], "| imported", r[17])
        print("raw keys", list(raw.keys()))
        print("raw sample", json.dumps({k: raw[k] for k in list(raw.keys())[:14]}, ensure_ascii=False)[:800])
finally:
    db.close()
