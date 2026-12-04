import openpyxl

p = r"C:\Users\Administrator\Desktop\ERP数据源\海外仓\Tiktok\马来库存.xlsx"
wb = openpyxl.load_workbook(p, data_only=True)
ws = wb.worksheets[0]
print("sheet:", ws.title, "dims:", ws.dimensions, "max_row:", ws.max_row)
rows = list(ws.iter_rows(values_only=True))
wb.close()
hdr = list(rows[0])
i_pid, i_sku, i_bc, i_name, i_qty = 1, 2, 6, 3, 15
print("\n== 第 26~36 行原文（A/B/C/D/G/P 列）==")
for n, r in enumerate(rows, 1):
    if 26 <= n <= 36:
        print(f"行{n:>2}: B={r[i_pid]!r:20} C={r[i_sku]!r:28} D={r[i_name]!r:12} G={r[i_bc]!r:26} P={r[i_qty]}")
print("\n总行数(含表头):", len(rows))
