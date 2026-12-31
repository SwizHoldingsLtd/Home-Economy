#-------------------------------
# IMPORT CSV
#-------------------------------

# used for working with csv files
import csv

# used for managing dates
from datetime import datetime

# used for cleaning transaction amounts from csv
from decimal import Decimal, ROUND_HALF_UP

# used for building file paths
from pathlib import Path

# csv dependencies
ROOT=Path(__file__).resolve().parents[1]
INCOMING={"debit":ROOT/"incoming_debit","credit":ROOT/"incoming_credit"}
DATA_START={"debit":6,"credit":3}

def read_csv_rows(path,source_type):
    data=DATA_START[source_type]
    with path.open(encoding="utf-8-sig",newline="") as f: rows=list(csv.reader(f))
    result=[]
    for row in rows[data:]:
        if not any(x.strip() for x in row): continue
        amount,description=row[3:5] if source_type=="debit" else row[4:6]
        result.append({
            "item_number":len(result)+1,
            "source":path.name,
            "transaction_date":datetime.strptime(row[2].strip(),"%Y%m%d").date(),
            "transaction_amount":abs(Decimal(amount.replace(",","").replace("$",""))).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP),
            "description":description.strip()
        })
    return result

