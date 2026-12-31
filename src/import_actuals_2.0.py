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
            "transaction_amount":abs(Decimal(amount.replace(",","").replace("$",""))).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP),
            "description":description.strip()
        })
    return result

#-------------------------------
# IMPORT LOG
#-------------------------------

# used for fingerprinting files
import hashlib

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
    if source_folder not in ("incoming_debit","incoming_credit"):
        print(f"ERROR: unknown source folder '{source_folder}'.")
        return None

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
        file_sha256=hashlib.sha256(path.read_bytes()).hexdigest()
        cur.execute("""INSERT INTO import_log
                       (file_sha256,source_folder,file_name,rows_imported,imported_at)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (file_sha256,source_folder,file_name,len(rows),datetime.now()))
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

def load_jira_subtasks():
    with requests.Session() as s:
        s.auth=(JIRA_EMAIL,JIRA_API_TOKEN)

        # look up the custom field ids
        response=s.get(JIRA_BASE_URL+"/rest/api/3/field",timeout=60)
        response.raise_for_status()
        ids={x["name"].strip().casefold():x["id"] for x in response.json()}
        keyword_id=ids["csv keyword"]
        debit_id=ids["debit field code"]
        credit_id=ids["credit field code"]

        # read every Sub-task, one page at a time
        payload={"jql":'issuetype = "Sub-task" ORDER BY key ASC',
                 "fields":[keyword_id,debit_id,credit_id],"maxResults":100}
        subtasks=[]
        while True:
            response=s.post(JIRA_BASE_URL+"/rest/api/3/search/jql",json=payload,timeout=60)
            response.raise_for_status()
            page=response.json()
            for issue in page.get("issues",[]):
                f=issue["fields"]
                keywords=[w.strip().casefold() for w in field_text(f.get(keyword_id)).split(",") if w.strip()]
                if keywords:
                    subtasks.append({"key":issue["key"],"keywords":keywords,
                                     "debit_code":field_text(f.get(debit_id)),
                                     "credit_code":field_text(f.get(credit_id))})
            if not page.get("nextPageToken"): return subtasks
            payload["nextPageToken"]=page["nextPageToken"]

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
# RUN
#-------------------------------

if __name__=="__main__":
    subtasks=load_jira_subtasks()
    for folder in INCOMING.values():
        for path in sorted(folder.glob("*.csv")):
            import_id=log_import(path,subtasks)
            if import_id: print(f"Imported {path.name} as import_id {import_id}.")
    link_support(subtasks)
