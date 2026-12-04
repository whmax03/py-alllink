import zipfile
import re

p = r"C:\Users\Administrator\Desktop\ERP数据源\海外仓\Tiktok\马来库存.xlsx"
z = zipfile.ZipFile(p)
xml = z.read("xl/worksheets/sheet1.xml").decode("utf-8", "ignore")
z.close()

m = re.search(r'<autoFilter.*?</autoFilter>', xml, re.S)
blk = m.group(0)
print("== autoFilter 区块全文 ==")
print(blk)
print("\n== 筛选了多少个值 ==")
print(len(re.findall(r'<filter val="([^"]*)"', blk)))
print("值列表:")
print([v for v in re.findall(r'<filter val="([^"]*)"', blk)])
