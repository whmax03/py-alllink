import zipfile
import re

p = r"C:\Users\Administrator\Desktop\ERP数据源\海外仓\Tiktok\马来库存.xlsx"
z = zipfile.ZipFile(p)
xml = z.read("xl/worksheets/sheet1.xml").decode("utf-8", "ignore")
print("sheet1.xml 长度:", len(xml))

# 1) 是否存在隐藏行
hrows = re.findall(r'<row[^>]*hidden="1"[^>]*>', xml)
print("\n== 隐藏行 <row hidden=1> 数量:", len(hrows))
for h in hrows[:40]:
    m = re.search(r'\br="(\d+)"', h)
    print("   隐藏行:", m.group(1) if m else h[:80])

# 2) 所有 row 标签，看 r 属性
rs = re.findall(r'<row[^>]*\br="(\d+)"[^>]*>', xml)
print("\n== 出现的行号(前80):", rs[:80])
missing = [r for r in range(2, 61) if str(r) not in rs]
print("== 数据区中未出现的行号:", missing)

# 3) 是否有筛选/自动筛选
if "autoFilter" in xml:
    m = re.search(r'<autoFilter[^>]*>', xml)
    print("\n== autoFilter:", m.group(0)[:300] if m else "yes")
    fm = re.search(r'<autoFilter[^>]*>.*?</autoFilter>', xml, re.S)
    if fm:
        print("   定义:", fm.group(0)[:600])

# 4) 是否有隐藏列
cols = re.search(r'<cols>.*?</cols>', xml, re.S)
if cols:
    print("\n== cols 定义:")
    for c in re.findall(r'<col [^>]*/>', cols.group(0)):
        if 'hidden="1"' in c or 'hidden="true"' in c:
            print("   隐藏列:", c)
    print("   原始:", cols.group(0)[:800])
else:
    print("\n无 <cols> 定义")

# 5) 检查第27行的单元格
m = re.search(r'<row[^>]*\br="27"[^>]*>(.*?)</row>', xml, re.S)
print("\n== 第27行 XML:")
print(m.group(1)[:800] if m else "未找到")
z.close()
