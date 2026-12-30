"""Write demo/sales-2026.xlsx, the sample workbook the spreadsheet demo uses."""

from datetime import date
from pathlib import Path

import openpyxl

orders = [
    (1001, "Acme Corp", 250.50, "paid", date(2026, 11, 2)),
    (1002, "Globex", 99.00, "open", date(2026, 11, 5)),
    (1003, "Initech", 1200.00, "paid", date(2026, 11, 9)),
    (1004, "Umbrella", 45.90, "refunded", date(2026, 11, 14)),
    (1005, "Acme Corp", 880.00, "open", date(2026, 11, 21)),
    (1006, "Hooli", 3150.00, "paid", date(2026, 11, 28)),
    (1007, "Globex", 410.25, "paid", date(2026, 12, 3)),
    (1008, "Stark Ind.", 129.99, "open", date(2026, 12, 9)),
    (1009, "Wayne Ent.", 2400.00, "paid", date(2026, 12, 15)),
    (1010, "Initech", 75.00, "refunded", date(2026, 12, 20)),
]
customers = [
    ("Acme Corp", "US", 2019), ("Globex", "DE", 2021), ("Initech", "US", 2020),
    ("Umbrella", "UK", 2022), ("Hooli", "US", 2023), ("Stark Ind.", "US", 2018), ("Wayne Ent.", "US", 2017),
]

wb = openpyxl.Workbook()
ws = wb.active
ws.title = "Orders"
ws.append(["Order ID", "Customer", "Amount", "Status", "Ordered"])
for row in orders:
    ws.append(list(row))
cs = wb.create_sheet("Customers")
cs.append(["Name", "Country", "Customer since"])
for row in customers:
    cs.append(list(row))
out = Path(__file__).with_name("sales-2026.xlsx")
wb.save(out)
print(f"wrote {out}")
