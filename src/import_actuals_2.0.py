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
            "source":str(path.resolve()),
            "transaction_date":datetime.strptime(row[2].strip(),"%Y%m%d").date(),
            "transaction_amount":abs(Decimal(amount)).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP),
            "description":description.strip()
        })
    return result

#-------------------------------
# IMPORT LOG
#-------------------------------

# used for reading environment variables
import os

# used for checking that the SSH tunnel is open
import socket
import time

# used for running SSH
import subprocess

# used for opening and closing the database connection
from contextlib import contextmanager

# used for connecting to MySQL
import pymysql

# bluehost dependencies
DB_HOST=os.environ["DB_HOST"]
DB_PORT=int(os.getenv("DB_PORT","3307"))
DB_NAME=os.environ["DB_NAME"]
DB_USER=os.environ["DB_USER"]
DB_PASSWORD=os.environ["DB_PASSWORD"]
SSH_HOST=os.getenv("SSH_HOST","50.6.108.68")
SSH_USER=os.environ["SSH_USER"]
SSH_KEY=Path(os.getenv("SSH_KEY_PATH","~/.ssh/home_economy_key")).expanduser()
SSH_HOSTS=Path(os.getenv("SSH_KNOWN_HOSTS_PATH","~/.ssh/known_hosts")).expanduser()

@contextmanager
def db_connection():
    tunnel=subprocess.Popen([
        "ssh","-N","-i",str(SSH_KEY),
        "-o",f'UserKnownHostsFile="{SSH_HOSTS}"',
        "-o","StrictHostKeyChecking=yes",
        "-o","BatchMode=yes",
        "-o","ExitOnForwardFailure=yes",
        "-L",f"{DB_PORT}:{DB_HOST}:3306",
        f"{SSH_USER}@{SSH_HOST}"])
    try:
        for _ in range(30):
            if tunnel.poll() is not None: raise RuntimeError("SSH tunnel failed.")
            try:
                socket.create_connection(("127.0.0.1",DB_PORT),timeout=1).close()
                break
            except OSError: time.sleep(0.5)
        else: raise RuntimeError("SSH tunnel timed out.")
        conn=pymysql.connect(host="127.0.0.1",port=DB_PORT,user=DB_USER,
                             password=DB_PASSWORD,database=DB_NAME)
        try: yield conn
        finally: conn.close()
    finally:
        tunnel.terminate()
        tunnel.wait()

def log_import(path,subtasks):
    source_folder,file_name=path.parent.name,path.stem
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM import_log WHERE source_folder=%s AND file_name=%s LIMIT 1",
                    (source_folder,file_name))
        if cur.fetchone():
            print(f"ERROR: {source_folder}/{file_name} has already been imported.")
            return None
        rows=read_csv_rows(path,source_folder.removeprefix("incoming_"))
        if not rows:
            print(f"ERROR: no transactions found in {source_folder}/{file_name}.")
            return None

        # add the import log entry
        cur.execute("""INSERT INTO import_log
                       (source_folder,file_name,rows_imported,imported_at)
                       VALUES (%s,%s,%s,%s)""",
                    (source_folder,file_name,len(rows),datetime.now()))
        import_id=cur.lastrowid

        # add the actuals and their journal entries
        for r in rows:
            cur.execute("""INSERT INTO actuals
                           (item_number,source,transaction_date,transaction_amount,description)
                           VALUES (%s,%s,%s,%s,%s)""",
                        (r["item_number"],r["source"],r["transaction_date"],
                         r["transaction_amount"],r["description"]))
            post_journal_entry(cur,cur.lastrowid,r,subtasks)

        # save the log entry, actuals and journal entries together
        conn.commit()
        return import_id

#-------------------------------
# Post Journal entries
#-------------------------------

# used for calling Jira
import requests

# jira dependencies
JIRA_BASE_URL=os.environ["JIRA_BASE_URL"].rstrip("/")
JIRA_EMAIL=os.environ["JIRA_EMAIL"]
JIRA_API_TOKEN=os.environ["JIRA_API_TOKEN"]

def field_text(value):
    if isinstance(value,list): return " ".join(field_text(x) for x in value).strip()
    if isinstance(value,dict):
        if "content" in value: return field_text(value["content"])
        return str(value.get("value") or value.get("text") or "").strip()
    return "" if value is None else str(value).strip()

def load_jira():
    with requests.Session() as s:
        s.auth=(JIRA_EMAIL,JIRA_API_TOKEN)

        # look up the custom field ids
        response=s.get(JIRA_BASE_URL+"/rest/api/3/field",timeout=60)
        response.raise_for_status()
        # normalize field names
        ids={re.sub(r"^custom field\s*\(\s*\)\s*","",x["name"],flags=re.IGNORECASE).strip().casefold():x["id"] for x in response.json()}
        keyword_id=ids["csv keyword"]
        debit_id=ids["debit field code"]
        credit_id=ids["credit field code"]
        budget_id=ids["annual budget"]

        # read every Epic, Task and Sub-task, one page at a time
        payload={"jql":'issuetype in (Epic, Task, "Sub-task") ORDER BY key ASC',
                 "fields":["*all"],"maxResults":100}
        issues=[]
        subtasks=[]
        rows=[]
        while True:
            response=s.post(JIRA_BASE_URL+"/rest/api/3/search/jql",json=payload,timeout=60)
            response.raise_for_status()
            page=response.json()
            for issue in page.get("issues",[]):
                f=issue["fields"]
                issue_type=f.get("issuetype",{}).get("name","")
                parent=f.get("parent") or {}
                issues.append({
                    "id":issue["id"],
                    "key":issue["key"],
                    "issue_type":issue_type,
                    "parent_key":parent.get("key"),
                    "fields":f
                })
                if issue_type.casefold()=="sub-task":
                    keywords=[w.strip().casefold() for w in field_text(f.get(keyword_id)).split(",") if w.strip()]
                    if keywords:
                        subtasks.append({
                            "key":issue["key"],
                            "keywords":keywords,
                            "debit_code":field_text(f.get(debit_id)),
                            "credit_code":field_text(f.get(credit_id))
                        })

                # one row for the jira table
                budget=field_text(f.get(budget_id)).replace("$","").replace(",","")
                row={
                    "issue_id":issue["id"],
                    "issue_key":issue["key"],
                    "issue_type":issue_type,
                    "parent_key":parent.get("key"),
                    "issue_rank":field_text(f.get(ids.get("rank"))) or None,
                    "summary":f.get("summary"),
                    "description":field_text(f.get("description")) or None,
                    "status":(f.get("status") or {}).get("name"),
                    "assignee":(f.get("assignee") or {}).get("displayName"),
                    "start_date":f.get(ids.get("start date")),
                    "implementation_date":f.get(ids.get("implementation date")),
                    "due_date":f.get("duedate"),
                    "csv_keyword":field_text(f.get(keyword_id)) or None,
                    "annual_budget":Decimal(budget).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP) if budget else None,
                    "debit_code":field_text(f.get(debit_id)).removesuffix(".0") or None,
                    "credit_code":field_text(f.get(credit_id)).removesuffix(".0") or None
                }
                for column in ("assignee_email","assignee_phone_number","accountable_executive",
                               "mandatory_discretionary","implementation_details","status_update",
                               "next_steps","overall_status","budget_status","schedule_status",
                               "scope_status","resource_status","change_management_status",
                               "vendor_status"):
                    name="mandatory-discretionary" if column=="mandatory_discretionary" else column.replace("_"," ")
                    value=f.get(ids.get(name))
                    # user picker fields hold the name in displayName
                    if isinstance(value,dict) and "displayName" in value: value=value["displayName"]
                    row[column]=field_text(value) or None
                rows.append(row)
            if not page.get("nextPageToken"): break
            payload["nextPageToken"]=page["nextPageToken"]

    # keep the existing rows if Jira returns nothing
    if not rows: raise RuntimeError("Jira returned no issues; jira table not changed.")

    # delete and reload in one transaction
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM jira")
        columns=",".join(rows[0])
        marks=",".join(["%s"]*len(rows[0]))
        cur.executemany(f"INSERT INTO jira ({columns}) VALUES ({marks})",
                        [tuple(r.values()) for r in rows])
        conn.commit()

    return {"issues":issues,"subtasks":subtasks,"ids":ids}

def post_journal_entry(cur,transaction_id,row,subtasks):
    text=row["description"].casefold()
    match=next((t for t in subtasks if any(w in text for w in t["keywords"])),None)
    if not match or not match["debit_code"] or not match["credit_code"]:
        print(f"JOURNAL EXCEPTION: transaction_id {transaction_id} ({row['description']}): no match or missing code.")
        return
    cur.execute("""INSERT INTO accounting_journal
                   (transaction_id,`date`,budget_code,debit_code,debit,credit_code,credit)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (transaction_id,row["transaction_date"],match["key"],
                 match["debit_code"],row["transaction_amount"],
                 match["credit_code"],row["transaction_amount"]))

#-------------------------------
# Support documents
#-------------------------------

# used for reading dates from file names
import re

# used for safely quoting the remote folder
import shlex

# receipts dependencies
DOC_ROOT=os.getenv("DOCUMENT_ROOT","/home2/rjicjfmy/home_documents")

def list_receipts():
    result=subprocess.run([
        "ssh","-i",str(SSH_KEY),
        "-o",f'UserKnownHostsFile="{SSH_HOSTS}"',
        "-o","StrictHostKeyChecking=yes",
        "-o","BatchMode=yes",
        f"{SSH_USER}@{SSH_HOST}",
        f"find {shlex.quote(DOC_ROOT)} -type f"],
        capture_output=True,text=True,check=True,timeout=180)
    return sorted(result.stdout.splitlines())

def link_support(subtasks):
    keywords={t["key"]:t["keywords"] for t in subtasks}
    receipts=list_receipts()

    with db_connection() as conn, conn.cursor() as cur:
        for file_path in receipts:
            name=file_path.rsplit("/",1)[-1].casefold()

            # skip receipts that are already linked
            cur.execute("SELECT 1 FROM support WHERE file_path=%s LIMIT 1",(file_path,))
            if cur.fetchone(): continue

            # read the YYYYMMDD date from the file name
            found=re.search(r"(?<!\d)\d{8}(?!\d)",name)
            try: receipt_date=datetime.strptime(found.group(),"%Y%m%d").date() if found else None
            except ValueError: receipt_date=None
            if not receipt_date:
                print(f"SUPPORT EXCEPTION: no valid date in {file_path}")
                continue

            # match on date and keyword
            cur.execute("SELECT journal_id,budget_code FROM accounting_journal WHERE DATE(`date`)=%s",
                        (receipt_date,))
            matches=[journal_id for journal_id,budget_code in cur.fetchall()
                     if any(w in name for w in keywords.get(budget_code,[]))]
            if len(matches)!=1:
                print(f"SUPPORT EXCEPTION: {len(matches)} journal matches for {file_path}")
                continue

            cur.execute("INSERT INTO support (journal_id,file_path) VALUES (%s,%s)",
                        (matches[0],file_path))
        conn.commit()

#-------------------------------
# Initiative Summary
#-------------------------------

def create_initiative_summary():
    money=["budget_expenses","budget_revenue","budget_profit","actuals_expenses","actuals_revenue",
           "actuals_profit","profit_variance","expense_variance","revenue_variance"]
    epic=["summary","description","mandatory_discretionary","status","assignee","assignee_email",
          "assignee_phone_number","accountable_executive","start_date","implementation_date",
          "implementation_details","due_date","status_update","next_steps","overall_status",
          "budget_status","schedule_status","scope_status","resource_status",
          "change_management_status","vendor_status"]

    # totals by task, then by epic
    totals=[]
    for key,source in (("f.parent_key","subs f"),
                       ("t.parent_key","tasks t JOIN subs f ON f.parent_key=t.issue_key")):
        be,br,ae,ar=(f"CAST(COALESCE(SUM(f.{c}),0) AS DECIMAL(15,2))" for c in ("be","br","ae","ar"))
        values=[be,br,f"{br}-{be}",ae,ar,f"{ar}-{ae}",
                f"({ar}-{ae})-({br}-{be})",f"{be}-{ae}",f"{ar}-{br}"]
        columns=",".join(f"{v} AS {n}" for v,n in zip(values,money))
        totals.append(f"SELECT {key} AS issue_key,{columns} FROM {source} GROUP BY {key}")

    # one set of columns for each task and sub-task slot
    task_columns,sub_columns,task_names,sub_names=[],[],[],[]
    for t in range(1,9):
        for c in ["issue_key","summary","description","status",*money]:
            value=f"COALESCE(m.{c},0.00)" if c in money else f"t.{c}"
            task_columns.append(f"MAX(CASE WHEN t.n={t} THEN {value} END) AS task_{t}_{c}")
            task_names.append(f"tp.task_{t}_{c}")
        for n in range(1,9):
            for c in ["issue_key","parent_key","summary","description","status","keyword",
                      "budget","debit_code","debit_description","credit_code","credit_description"]:
                source={"keyword":"csv_keyword","budget":"annual_budget"}.get(c,c)
                sub_columns.append(f"MAX(CASE WHEN t.n={t} AND s.n={n} THEN s.{source} END) "
                                   f"AS subtask_{t}_{n}_{c}")
                sub_names.append(f"sp.subtask_{t}_{n}_{c}")

    final=["e.issue_id AS initiative_id","e.issue_key"]
    final+=["e.mandatory_discretionary AS `mandatory-discretionary`"
            if c=="mandatory_discretionary" else f"e.{c}" for c in epic]
    final+=[f"COALESCE(m.{c},0.00) AS {c}" for c in money]
    final+=task_names+sub_names

    sql=f"""CREATE OR REPLACE VIEW initiative_summary AS
    WITH
    accounts AS (
        SELECT CONVERT(field_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci AS code,
               account_description,
               LOWER(account_type) LIKE '%expense%' AS is_expense,
               LOWER(account_type) LIKE '%income%'
                   OR LOWER(account_type) LIKE '%revenue%' AS is_revenue
        FROM chart_of_accounts
    ),
    ranked AS (
        SELECT j.*,
               ROW_NUMBER() OVER (
                   PARTITION BY issue_type,parent_key
                   ORDER BY issue_rank IS NULL,
                            CONVERT(issue_rank USING utf8mb4) COLLATE utf8mb4_bin,
                            CAST(SUBSTRING_INDEX(issue_key,'-',-1) AS UNSIGNED)) AS n
        FROM jira j
    ),
    journal AS (
        SELECT CONVERT(a.budget_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci AS budget_code,
               SUM(CASE WHEN d.is_expense THEN a.debit ELSE 0 END) AS ae,
               SUM(CASE WHEN c.is_revenue THEN a.credit ELSE 0 END) AS ar
        FROM accounting_journal a
        LEFT JOIN accounts d ON d.code=CONVERT(a.debit_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
        LEFT JOIN accounts c ON c.code=CONVERT(a.credit_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
        GROUP BY 1
    ),
    subs AS (
        SELECT s.*,
               d.account_description AS debit_description,
               c.account_description AS credit_description,
               CASE WHEN d.is_expense THEN s.annual_budget ELSE 0 END AS be,
               CASE WHEN c.is_revenue THEN s.annual_budget ELSE 0 END AS br,
               a.ae,a.ar
        FROM ranked s
        LEFT JOIN accounts d ON d.code=CONVERT(s.debit_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
        LEFT JOIN accounts c ON c.code=CONVERT(s.credit_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
        LEFT JOIN journal a ON a.budget_code=CONVERT(s.issue_key USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
        WHERE s.issue_type='Sub-task'
    ),
    tasks AS (SELECT * FROM ranked WHERE issue_type='Task'),
    task_money AS ({totals[0]}),
    epic_money AS ({totals[1]}),
    task_pivot AS (
        SELECT t.parent_key,{",".join(task_columns)}
        FROM tasks t
        LEFT JOIN task_money m ON m.issue_key=t.issue_key
        GROUP BY t.parent_key
    ),
    sub_pivot AS (
        SELECT t.parent_key,{",".join(sub_columns)}
        FROM tasks t
        JOIN subs s ON s.parent_key=t.issue_key
        GROUP BY t.parent_key
    )
    SELECT {",".join(final)}
    FROM ranked e
    LEFT JOIN epic_money m ON m.issue_key=e.issue_key
    LEFT JOIN task_pivot tp ON tp.parent_key=e.issue_key
    LEFT JOIN sub_pivot sp ON sp.parent_key=e.issue_key
    WHERE e.issue_type='Epic'"""

    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(sql)

#-------------------------------
# Balance Sheet
#-------------------------------

def create_balance_sheet():
    sql="""CREATE OR REPLACE VIEW balance_sheet AS
    WITH RECURSIVE
    accounts AS (
        SELECT CONVERT(field_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci AS code,
               LOWER(account_type) AS kind
        FROM chart_of_accounts
    ),
    -- one line for each side of a journal entry: debits positive, credits negative
    legs AS (
        SELECT `date` AS entry_date,budget_code,debit_code AS code,debit AS amount
        FROM accounting_journal
        UNION ALL
        SELECT `date`,budget_code,credit_code,-credit
        FROM accounting_journal
    ),
    -- every month end from the first entry to today
    months AS (
        SELECT LAST_DAY(MIN(`date`)) AS period_end,
               LAST_DAY(GREATEST(MAX(`date`),CURDATE())) AS last_end
        FROM accounting_journal
        UNION ALL
        SELECT LAST_DAY(period_end + INTERVAL 1 MONTH),last_end
        FROM months WHERE period_end < last_end
    ),
    codes AS (
        SELECT budget_code,LAST_DAY(MIN(`date`)) AS first_end
        FROM accounting_journal GROUP BY budget_code
    ),
    activity AS (
        SELECT LAST_DAY(l.entry_date) AS period_end,l.budget_code,
               SUM(CASE WHEN a.kind LIKE '%asset%' THEN l.amount ELSE 0 END) AS assets,
               SUM(CASE WHEN a.kind LIKE '%liabilit%' THEN -l.amount ELSE 0 END) AS liabilities,
               SUM(CASE WHEN a.kind LIKE '%equity%' OR a.kind LIKE '%expense%' OR (a.kind LIKE '%income%' OR a.kind LIKE '%revenue%') THEN -l.amount ELSE 0 END) AS equity
        FROM legs l
        LEFT JOIN accounts a
               ON a.code=CONVERT(l.code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
        GROUP BY 1,2
    ),
    totals AS (
        SELECT m.period_end,c.budget_code,
               SUM(COALESCE(v.assets,0)) OVER (PARTITION BY c.budget_code ORDER BY m.period_end) AS assets,
               SUM(COALESCE(v.liabilities,0)) OVER (PARTITION BY c.budget_code ORDER BY m.period_end) AS liabilities,
               SUM(COALESCE(v.equity,0)) OVER (PARTITION BY c.budget_code ORDER BY m.period_end) AS equity
        FROM codes c
        JOIN months m ON m.period_end>=c.first_end
        LEFT JOIN activity v ON v.period_end=m.period_end AND v.budget_code<=>c.budget_code
    )
    SELECT x.period_end,
           e.issue_key AS epic_key,e.summary AS epic_summary,
           t.issue_key AS task_key,t.summary AS task_summary,
           x.budget_code AS subtask_key,s.summary AS subtask_summary,
           x.assets,x.liabilities,x.equity
    FROM totals x
    LEFT JOIN jira s ON CONVERT(s.issue_key USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
                      = CONVERT(x.budget_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
    LEFT JOIN jira t ON t.issue_key=s.parent_key
    LEFT JOIN jira e ON e.issue_key=t.parent_key"""

    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(sql)

#-------------------------------
# Income Statement
#-------------------------------

def create_income_statement():
    sql="""CREATE OR REPLACE VIEW income_statement AS
    WITH RECURSIVE
    accounts AS (
        SELECT CONVERT(field_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci AS code,
               LOWER(account_type) AS kind
        FROM chart_of_accounts
    ),
    -- one line for each side of a journal entry: debits positive, credits negative
    legs AS (
        SELECT `date` AS entry_date,budget_code,debit_code AS code,debit AS amount
        FROM accounting_journal
        UNION ALL
        SELECT `date`,budget_code,credit_code,-credit
        FROM accounting_journal
    ),
    -- every month end from the first entry to today
    months AS (
        SELECT LAST_DAY(MIN(`date`)) AS period_end,
               LAST_DAY(GREATEST(MAX(`date`),CURDATE())) AS last_end
        FROM accounting_journal
        UNION ALL
        SELECT LAST_DAY(period_end + INTERVAL 1 MONTH),last_end
        FROM months WHERE period_end < last_end
    ),
    codes AS (
        SELECT budget_code,LAST_DAY(MIN(`date`)) AS first_end
        FROM accounting_journal GROUP BY budget_code
    ),
    activity AS (
        SELECT LAST_DAY(l.entry_date) AS period_end,l.budget_code,
               SUM(CASE WHEN (a.kind LIKE '%income%' OR a.kind LIKE '%revenue%') THEN -l.amount ELSE 0 END) AS revenue,
               SUM(CASE WHEN a.kind LIKE '%expense%' THEN l.amount ELSE 0 END) AS expenses
        FROM legs l
        LEFT JOIN accounts a
               ON a.code=CONVERT(l.code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
        GROUP BY 1,2
    ),
    totals AS (
        SELECT m.period_end,c.budget_code,
               COALESCE(v.revenue,0) AS revenue,
               COALESCE(v.expenses,0) AS expenses,
               SUM(COALESCE(v.revenue,0)) OVER (PARTITION BY c.budget_code,YEAR(m.period_end)
                                              ORDER BY m.period_end) AS ytd_revenue,
               SUM(COALESCE(v.expenses,0)) OVER (PARTITION BY c.budget_code,YEAR(m.period_end)
                                              ORDER BY m.period_end) AS ytd_expenses
        FROM codes c
        JOIN months m ON m.period_end>=c.first_end
        LEFT JOIN activity v ON v.period_end=m.period_end AND v.budget_code<=>c.budget_code
    )
    SELECT x.period_end,YEAR(x.period_end) AS fiscal_year,
           e.issue_key AS epic_key,e.summary AS epic_summary,
           t.issue_key AS task_key,t.summary AS task_summary,
           x.budget_code AS subtask_key,s.summary AS subtask_summary,
           x.revenue,x.expenses,x.revenue-x.expenses AS profit,
           x.ytd_revenue,x.ytd_expenses,x.ytd_revenue-x.ytd_expenses AS ytd_profit
    FROM totals x
    LEFT JOIN jira s ON CONVERT(s.issue_key USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
                      = CONVERT(x.budget_code USING utf8mb4) COLLATE utf8mb4_0900_ai_ci
    LEFT JOIN jira t ON t.issue_key=s.parent_key
    LEFT JOIN jira e ON e.issue_key=t.parent_key"""

    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(sql)

#-------------------------------
# RUN
#-------------------------------

if __name__=="__main__":
    jira=load_jira()
    subtasks=jira["subtasks"]
    for folder in INCOMING.values():
        for path in sorted(folder.glob("*.csv")):
            import_id=log_import(path,subtasks)
            if import_id: print(f"Imported {path.name} as import_id {import_id}.")
    link_support(subtasks)
    create_initiative_summary()
    create_balance_sheet()
    create_income_statement()
