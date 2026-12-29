"""Import actuals and generate the Steering Committee reporting pack. See the BRD for requirements."""
import csv, hashlib, html, json, os, re, shlex, subprocess, sys, time
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path, PurePosixPath
import mysql.connector, requests
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt
from ollama_client import query_ollama

# BR-01 to BR-08: Environment and output configuration.
DB_HOST=os.environ["DB_HOST"]; DB_PORT=int(os.getenv("DB_PORT","3307")); DB_NAME=os.environ["DB_NAME"]
DB_USER=os.environ["DB_USER"]; DB_PASSWORD=os.environ["DB_PASSWORD"]
JIRA_BASE_URL=os.environ["JIRA_BASE_URL"].rstrip("/"); JIRA_EMAIL=os.environ["JIRA_EMAIL"]; JIRA_API_TOKEN=os.environ["JIRA_API_TOKEN"]
SSH_HOST=os.getenv("SSH_HOST","50.6.108.68"); SSH_USER=os.environ["SSH_USER"]
SSH_KEY=Path(os.getenv("SSH_KEY_PATH","~/.ssh/home_economy_key")).expanduser()
SSH_HOSTS=Path(os.getenv("SSH_KNOWN_HOSTS_PATH","~/.ssh/known_hosts")).expanduser()
DOC_ROOT=os.getenv("DOCUMENT_ROOT","/home2/rjicjfmy/home_documents")
ROOT=Path(__file__).resolve().parents[1]
INCOMING={"debit":ROOT/"incoming_debit","credit":ROOT/"incoming_credit"}
PROCESSED=ROOT/"processed"; ARCHIVE=PROCESSED/"archive"
PPT=PROCESSED/"Steering_Committee.pptx"; HTML=PROCESSED/"Steering_Committee.html"
PROMPT=ROOT/"prompts"/"executive_summary_prompt.txt"
NO_SUMMARY="Executive summary unavailable for this run."
OPTIONAL_FIELDS=("life budget","baseline date","revised target date")
LAYOUT={"debit":(3,6,["first bank card","transaction type","date posted","transaction amount","description"]),
        "credit":(2,3,["item #","card #","transaction date","posting date","transaction amount","description"])}
EXPENSE={"Cost of Sales Expense","Operating Expense"}
ASSET={"Current Asset","Long-Term Asset"}; LIABILITY={"Current Liability","Long-Term Liability"}
EQUITY={"Shareholder's Equity","Retained Earnings"}; REVENUE={"Revenue"}
PLUM=RGBColor(104,49,78); TEAL=RGBColor(63,112,108); SLATE=RGBColor(89,89,89); LIGHT=RGBColor(245,242,240); WHITE=RGBColor(255,255,255)

# BR-01: Make Jira requests with bounded rate-limit retries.
def jira_request(session, endpoint, payload=None):
    for attempt in range(4):
        response=session.request("GET" if payload is None else "POST",JIRA_BASE_URL+endpoint,json=payload,timeout=60)
        if response.status_code!=429 or attempt==3: break
        time.sleep(int(response.headers.get("Retry-After","5")))
    response.raise_for_status(); return response.json()

# BR-01: Normalize Jira custom-field names.
def normalize_field_name(value):
    name=(value or "").strip().casefold()
    return name[len("custom field ("):-1].strip() if name.startswith("custom field (") and name.endswith(")") else name

# BR-01/BR-06: Convert Jira field values and ADF descriptions to text.
def field_text(value):
    if value is None: return ""
    if isinstance(value,dict):
        if "content" in value: return " ".join(filter(None,(field_text(x) for x in value["content"])))
        return str(value.get("value") or value.get("name") or value.get("key") or value.get("text") or "").strip()
    if isinstance(value,list): return " ".join(filter(None,(field_text(x) for x in value)))
    return str(value).strip()

# BR-01/BR-08: Load the Epic, Story and Sub-task hierarchy plus custom fields.
def load_jira_data():
    s=requests.Session(); s.auth=(JIRA_EMAIL,JIRA_API_TOKEN); s.headers.update({"Accept":"application/json","Content-Type":"application/json"})
    ids={normalize_field_name(x.get("name")):x["id"] for x in jira_request(s,"/rest/api/3/field") if x.get("id")}
    required=["csv keyword","debit field code","credit field code","annual budget"]
    missing=[x for x in required if x not in ids]
    if missing: raise RuntimeError("Missing Jira fields: "+", ".join(missing))
    fields=["issuetype","summary","description","status","duedate","parent","resolutiondate"]+[ids[x] for x in required]+[ids[x] for x in OPTIONAL_FIELDS if x in ids]
    payload={"jql":'issuetype in (Epic, Story, "Sub-task") ORDER BY key ASC',"fields":fields,"maxResults":100}
    raw=[]
    while True:
        page=jira_request(s,"/rest/api/3/search/jql",payload); raw.extend(page.get("issues",[]))
        token=page.get("nextPageToken")
        if not token: break
        payload={**payload,"nextPageToken":token}
    result=[]
    for x in raw:
        f=x.get("fields",{}); issue_type=(f.get("issuetype") or {}).get("name","")
        words=field_text(f.get(ids["csv keyword"]))
        result.append({"key":x["key"],"kind":issue_type,"summary":field_text(f.get("summary")),
            "description":field_text(f.get("description")),"status":field_text((f.get("status") or {}).get("name")),
            "due_date":f.get("duedate"),"parent":(f.get("parent") or {}).get("key",""),
            "keywords":[w.strip().casefold() for w in words.split(",") if w.strip()],
            "debit_code":field_text(f.get(ids["debit field code"])),"credit_code":field_text(f.get(ids["credit field code"])),
            "budget":f.get(ids["annual budget"]),"completed":(f.get("resolutiondate") or "")[:10],
            "life_budget":f.get(ids.get("life budget")),"baseline_date":field_text(f.get(ids.get("baseline date"))),
            "revised_date":field_text(f.get(ids.get("revised target date")))})
    return result

# BR-02: Parse a YYYYMMDD date.
def parse_date(value,label):
    try: return datetime.strptime(str(value).strip(),"%Y%m%d").date()
    except ValueError as exc: raise ValueError(f"Invalid {label} date {value!r}; expected YYYYMMDD.") from exc

# BR-02: Normalize currency to two decimal places.
def parse_amount(value):
    try: return Decimal(str(value).replace(",","").replace("$","").strip()).quantize(Decimal("0.01"),rounding=ROUND_HALF_UP)
    except (InvalidOperation,ValueError) as exc: raise ValueError(f"Invalid amount {value!r}.") from exc

# BR-02: Validate CSV headers and normalize each row.
def read_csv_rows(path,source_type):
    header,data,expected=LAYOUT[source_type]
    with path.open(encoding="utf-8-sig",newline="") as f: rows=list(csv.reader(f))
    if len(rows)<=header: raise ValueError(f"{path.name}: missing header row {header+1}.")
    found=[x.strip().casefold() for x in rows[header]]
    if found[:len(expected)]!=expected: raise ValueError(f"{path.name}: unexpected headers {found}.")
    result=[]
    for n,row in enumerate(rows[data:],data+1):
        if not any(x.strip() for x in row): continue
        if len(row)<len(expected): raise ValueError(f"{path.name}: row {n} has too few columns.")
        amount,description=row[3:5] if source_type=="debit" else row[4:6]
        description=description.strip()
        if not description or len(description)>255: raise ValueError(f"{path.name}: invalid description on row {n}.")
        result.append({"item_number":len(result)+1,"source":path.name,"transaction_date":parse_date(row[2],"transaction"),
                       "transaction_amount":abs(parse_amount(amount)),"description":description})
    return result

# BR-04: Match description keywords to Jira Sub-tasks.
def match_jira_issue(description,jira_rows):
    text=(description or "").casefold()
    return [x for x in jira_rows if x["kind"].casefold()=="sub-task" and any(w in text for w in x["keywords"])]

# BR-04/BR-06: Create one balanced journal entry or return a reportable exception.
def create_journal_entry(cursor,transaction_id,transaction,jira_rows):
    matches=match_jira_issue(transaction["description"],jira_rows)
    if len(matches)!=1: return f"transaction_id {transaction_id}: "+("no Jira Sub-task matched" if not matches else "multiple Jira Sub-tasks matched: "+", ".join(x["key"] for x in matches))
    issue=matches[0]
    if not issue["debit_code"] or not issue["credit_code"]: return f"transaction_id {transaction_id}: {issue['key']} has a blank accounting code"
    amount=transaction["transaction_amount"]
    cursor.execute("INSERT INTO accounting_journal (transaction_id,`date`,budget_code,debit_code,debit,credit_code,credit) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (transaction_id,transaction["transaction_date"],issue["key"],issue["debit_code"],amount,issue["credit_code"],amount))
    return None

# BR-02/BR-03: Reject an already-imported filename and import the new file atomically.
def process_file(connection,path,source_type,jira_rows):
    cursor=connection.cursor(); digest=hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        cursor.execute("SELECT import_id FROM import_log WHERE file_name=%s LIMIT 1",(path.name,))
        if cursor.fetchone(): raise RuntimeError(f"Duplicate import blocked: {path.name} already exists in import_log.")
        cursor.execute("INSERT INTO import_log (file_sha256,file_name,source_folder,rows_imported) VALUES (%s,%s,%s,%s)",(digest,path.name,source_type,0))
        rows=read_csv_rows(path,source_type); errors=[]
        for row in rows:
            cursor.execute("INSERT INTO actuals (item_number,source,transaction_date,transaction_amount,description) VALUES (%s,%s,%s,%s,%s)",
                (row["item_number"],row["source"],row["transaction_date"],row["transaction_amount"],row["description"]))
            error=create_journal_entry(cursor,cursor.lastrowid,row,jira_rows)
            if error: errors.append(error)
        cursor.execute("UPDATE import_log SET rows_imported=%s WHERE file_name=%s",(len(rows),path.name))
        connection.commit()
        for error in errors: print("JOURNAL EXCEPTION:",error,file=sys.stderr)
        return not errors
    except Exception: connection.rollback(); raise
    finally: cursor.close()

# BR-05: List documents from the Bluehost document directory over verified SSH.
def list_remote_documents():
    if not SSH_KEY.is_file() or not SSH_HOSTS.is_file(): raise FileNotFoundError("SSH key or known_hosts file is missing.")
    cmd=["ssh","-i",str(SSH_KEY),"-o",f"UserKnownHostsFile={SSH_HOSTS}","-o","StrictHostKeyChecking=yes",
         "-o","BatchMode=yes","-o","ConnectTimeout=20",f"{SSH_USER}@{SSH_HOST}",f"find {shlex.quote(DOC_ROOT)} -type f -print"]
    r=subprocess.run(cmd,capture_output=True,text=True,check=True,timeout=180)
    return sorted(x.strip() for x in r.stdout.splitlines() if x.strip())

# BR-05: Parse a supporting document named keyword_YYYYMMDD.ext.
def parse_document_name(path):
    keyword,_,stamp=PurePosixPath(path).stem.rpartition("_")
    if not keyword: return None
    try: return keyword.casefold(),parse_date(stamp,"support filename")
    except ValueError: return None

# BR-05/BR-06: Link uniquely matching documents; multiple documents may share one journal ID.
def link_supporting_documents(connection,jira_rows):
    keywords={x["key"]:set(x["keywords"]) for x in jira_rows if x["kind"].casefold()=="sub-task"}
    paths=list_remote_documents(); cursor=connection.cursor(); linked=unmatched=ambiguous=0
    try:
        for path in paths:
            parsed=parse_document_name(path)
            if not parsed: continue
            word,doc_date=parsed
            cursor.execute("SELECT aj.journal_id,aj.budget_code FROM accounting_journal aj JOIN actuals a ON a.transaction_id=aj.transaction_id WHERE DATE(aj.`date`)=%s AND a.transaction_date=%s",(doc_date,doc_date))
            matches=[jid for jid,key in cursor.fetchall() if word in keywords.get(str(key),set())]
            if not matches: unmatched+=1; print("UNMATCHED SUPPORT:",path)
            elif len(matches)>1: ambiguous+=1; print("AMBIGUOUS SUPPORT:",path,matches)
            elif len(path)>500: print("SUPPORT PATH TOO LONG:",path)
            else:
                cursor.execute("SELECT document_id FROM support WHERE journal_id=%s AND file_path=%s LIMIT 1",(matches[0],path))
                if not cursor.fetchone(): cursor.execute("INSERT INTO support (journal_id,file_path) VALUES (%s,%s)",(matches[0],path)); linked+=1
        connection.commit()
    except Exception: connection.rollback(); raise
    finally: cursor.close()
    print(f"Support scan: {len(paths)} files; {linked} linked; {unmatched} unmatched; {ambiguous} ambiguous.")
    return unmatched==0 and ambiguous==0

# BR-08: Create reporting tables if absent.
def ensure_reporting_tables(connection):
    ddl=[
    """CREATE TABLE IF NOT EXISTS reporting_projects (epic_key VARCHAR(32) PRIMARY KEY,epic_name VARCHAR(255) NOT NULL,description TEXT,status VARCHAR(100),budget DECIMAL(15,2) NOT NULL DEFAULT 0,actuals DECIMAL(15,2) NOT NULL DEFAULT 0,revenue DECIMAL(15,2) NOT NULL DEFAULT 0,updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS reporting_tasks (issue_key VARCHAR(32) PRIMARY KEY,epic_key VARCHAR(32) NOT NULL,story_key VARCHAR(32),story_name VARCHAR(255),task_name VARCHAR(255),status VARCHAR(100),due_date DATE,annual_budget DECIMAL(15,2) NOT NULL DEFAULT 0,actuals DECIMAL(15,2) NOT NULL DEFAULT 0,revenue DECIMAL(15,2) NOT NULL DEFAULT 0,updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,INDEX idx_reporting_tasks_epic(epic_key))""",
    """CREATE TABLE IF NOT EXISTS reporting_financials (statement_type VARCHAR(30) NOT NULL,account_category VARCHAR(100) NOT NULL,account_code VARCHAR(50) NOT NULL,account_description VARCHAR(255),amount DECIMAL(15,2) NOT NULL,as_of_date DATE NOT NULL,PRIMARY KEY(statement_type,account_code,as_of_date))"""]
    c=connection.cursor()
    try:
        for sql in ddl: c.execute(sql)
        connection.commit()
    finally: c.close()

# BR-08: Apply natural debit/credit sign conventions.
def account_balance(category,debit,credit):
    return debit-credit if category in ASSET|EXPENSE else credit-debit

# BR-08: Produce cumulative Balance Sheet and current-year Income Statement account lines.
def build_financial_statements(connection,as_of):
    c=connection.cursor(dictionary=True)
    try:
        c.execute("SELECT field_code,category,account_description FROM chart_of_accounts")
        accounts={str(x["field_code"]):x for x in c.fetchall()}
        c.execute("SELECT `date`,debit_code,debit,credit_code,credit FROM accounting_journal WHERE DATE(`date`)<=%s",(as_of,))
        journal=c.fetchall()
    finally: c.close()
    totals=defaultdict(lambda:[Decimal(0),Decimal(0)])
    for r in journal:
        for code_col,amount_col,side in (("debit_code","debit","debit"),("credit_code","credit","credit")):
            code=str(r[code_col] or "").strip()
            if not code or code.casefold()=="n/a": continue
            if code not in accounts: raise RuntimeError(f"Journal account {code} missing from chart_of_accounts.")
            totals[code][0 if side=="debit" else 1]+=Decimal(str(r[amount_col] or 0))
    start=date(as_of.year,1,1); output={"balance_sheet":[],"income_statement":[]}
    for code,a in accounts.items():
        category=a["category"]; debit,credit=totals[code]
        if category in ASSET|LIABILITY|EQUITY:
            value=account_balance(category,debit,credit)
            if value: output["balance_sheet"].append({"category":category,"code":code,"description":a["account_description"],"amount":float(value)})
        elif category in REVENUE|EXPENSE:
            d=c_credit=Decimal(0)
            for r in journal:
                rd=r["date"].date() if isinstance(r["date"],datetime) else r["date"]
                if rd<start or rd>as_of: continue
                if str(r["debit_code"] or "").strip()==code: d+=Decimal(str(r["debit"] or 0))
                if str(r["credit_code"] or "").strip()==code: c_credit+=Decimal(str(r["credit"] or 0))
            value=account_balance(category,d,c_credit)
            if value: output["income_statement"].append({"category":category,"code":code,"description":a["account_description"],"amount":float(value)})
    for lines in output.values(): lines.sort(key=lambda x:(x["category"],x["code"]))
    return output

# BR-08: Roll journal expenses and revenue up from exact Sub-task budget codes.
def build_reporting_data(connection,jira_rows,as_of):
    c=connection.cursor(dictionary=True)
    try:
        c.execute("SELECT `date`,budget_code,debit_code,debit,credit_code,credit FROM accounting_journal WHERE DATE(`date`)<=%s",(as_of,)); journal=c.fetchall()
        c.execute("SELECT field_code,category FROM chart_of_accounts"); categories={str(x["field_code"]):x["category"] for x in c.fetchall()}
    finally: c.close()
    financial=defaultdict(lambda:{"actuals":Decimal(0),"revenue":Decimal(0),"life_actuals":Decimal(0),"life_revenue":Decimal(0)})
    for r in journal:
        key=str(r["budget_code"] or "")
        for code_col,amount_col,side in (("debit_code","debit","debit"),("credit_code","credit","credit")):
            cat=categories.get(str(r[code_col] or "").strip()); is_exp=cat in EXPENSE; is_rev=cat in REVENUE
            if not (is_exp or is_rev): continue
            amount=Decimal(str(r[amount_col] or 0)); sign=1 if side==("debit" if is_exp else "credit") else -1
            name="actuals" if is_exp else "revenue"
            financial[key]["life_"+name]+=amount*sign
            if r["date"].year==as_of.year: financial[key][name]+=amount*sign
    stories=[x for x in jira_rows if x["kind"].casefold()=="story"]; epics=[x for x in jira_rows if x["kind"].casefold()=="epic"]
    projects=[]; task_rows=[]
    for epic in epics:
        epic_stories=[s for s in stories if s["parent"]==epic["key"]]; tasks=[]; story_rows=[]
        for story in epic_stories:
            children=[x for x in jira_rows if x["kind"].casefold()=="sub-task" and x["parent"]==story["key"]]
            story_tasks=[]
            for t in children:
                item={"issue_key":t["key"],"story_key":story["key"],"story_name":story["summary"],"task_name":t["summary"],
                    "status":t["status"],"due_date":t["due_date"],"annual_budget":float(Decimal(str(t["budget"] or 0))),
                    "actuals":float(financial[t["key"]]["actuals"]),"revenue":float(financial[t["key"]]["revenue"]),
                    "life_actuals":float(financial[t["key"]]["life_actuals"]),"life_revenue":float(financial[t["key"]]["life_revenue"]),
                    "completed":t["completed"]}
                tasks.append(item); story_tasks.append(item); task_rows.append({"epic_key":epic["key"],**item})
            story_rows.append({"key":story["key"],"name":story["summary"],"status":story["status"],"tasks":story_tasks,**{k:story[k] for k in ("due_date","completed","baseline_date","revised_date")},
                "budget":sum(x["annual_budget"] for x in story_tasks),"actuals":sum(x["actuals"] for x in story_tasks)})
        projects.append({"key":epic["key"],"name":epic["summary"],"description":epic["description"],"status":epic["status"],
            "stories":story_rows,"tasks":tasks,"budget":sum(x["annual_budget"] for x in tasks),
            "actuals":sum(x["actuals"] for x in tasks),"revenue":sum(x["revenue"] for x in tasks),
            "life_actuals":sum(x["life_actuals"] for x in tasks),"life_revenue":sum(x["life_revenue"] for x in tasks),
            **{k:epic[k] for k in ("life_budget","due_date","baseline_date","revised_date")}})
    return sorted(projects,key=lambda x:x["name"].casefold()),task_rows

# BR-08: Replace the current reporting snapshot in MySQL.
def save_reporting_data(connection,projects,tasks,statements,as_of):
    ensure_reporting_tables(connection); c=connection.cursor()
    try:
        for table in ("reporting_projects","reporting_tasks","reporting_financials"): c.execute(f"DELETE FROM {table}")
        for p in projects:
            c.execute("INSERT INTO reporting_projects(epic_key,epic_name,description,status,budget,actuals,revenue) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                (p["key"],p["name"],p["description"],p["status"],p["budget"],p["actuals"],p["revenue"]))
        for t in tasks:
            c.execute("INSERT INTO reporting_tasks(issue_key,epic_key,story_key,story_name,task_name,status,due_date,annual_budget,actuals,revenue) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (t["issue_key"],t["epic_key"],t["story_key"],t["story_name"],t["task_name"],t["status"],t["due_date"] or None,t["annual_budget"],t["actuals"],t["revenue"]))
        for kind,lines in statements.items():
            for x in lines:
                c.execute("INSERT INTO reporting_financials(statement_type,account_category,account_code,account_description,amount,as_of_date) VALUES(%s,%s,%s,%s,%s,%s)",
                    (kind,x["category"],x["code"],x["description"],x["amount"],as_of))
        connection.commit()
    except Exception: connection.rollback(); raise
    finally: c.close()

# BR-09: Describe one initiative using the terms of the executive summary prompt.
def initiative_data(p,as_of):
    done=sum(x["status"].casefold()=="done" for x in p["stories"])
    def dates(x):
        labels=[("Due date","due_date"),("Baseline date","baseline_date"),("Revised target date","revised_date"),("Completed on","completed")]
        return "".join(f"; {label}: {x[key]}" for label,key in labels if x.get(key))
    milestones=[]
    for s in p["stories"]:
        milestones.append(f'\n- Milestone: {s["name"]}; Status: {s["status"]}{dates(s)}')
        milestones+=[f'\n  - Task: {t["task_name"]}; Status: {t["status"]}{dates(t)}' for t in s["tasks"]]
    return {"Report date":as_of.isoformat(),"Initiative":p["name"],"Description":p["description"] or None,
        "Overall status":p["status"],"Initiative dates":dates(p).lstrip("; ") or None,
        "Milestone progress":f'{done} of {len(p["stories"])} milestones Done',"Milestones and tasks":"".join(milestones) or None,
        "Budget (current year)":money(p["budget"]),"Actuals (current year to date)":money(p["actuals"]),
        "Budget less Actuals":money(p["budget"]-p["actuals"]),"Revenue (current year to date)":money(p["revenue"]),
        "Life Budget":money(p["life_budget"]) if p["life_budget"] not in (None,"") else None,
        "Life Actuals":money(p["life_actuals"]),"Life Revenue":money(p["life_revenue"])}

# BR-09: Generate a three-paragraph summary per initiative with the local model (one retry).
def add_summaries(projects,as_of):
    for p in projects: p["summary"]=NO_SUMMARY
    try: prompt=PROMPT.read_text(encoding="utf-8")
    except OSError as exc: print(f"SUMMARY ERROR: {exc}",file=sys.stderr); return False
    success=True
    for p in projects:
        try:
            for _ in range(2):
                text=query_ollama(initiative_data(p,as_of),prompt)
                parts=[x.strip() for x in re.split(r"\n\s*\n",text) if x.strip()]
                if len(parts)==3: p["summary"]="\n\n".join(parts); break
            else: raise RuntimeError("model did not return exactly three paragraphs")
        except Exception as exc: success=False; print(f'SUMMARY ERROR {p["key"]}: {exc}',file=sys.stderr)
    return success

# BR-09: Add the executive summary slide for one initiative.
def summary_slide(prs,p):
    s=prs.slides.add_slide(prs.slide_layouts[6]); slide_title(s,"Executive Summary",f'{p["key"]} | {p["name"]}')
    tf=s.shapes.add_textbox(Inches(.65),Inches(1.4),Inches(12),Inches(5.7)).text_frame; tf.word_wrap=True
    size=Pt(10 if len(p["summary"])>2500 else 13)
    for i,text in enumerate(p["summary"].split("\n\n")):
        para=tf.paragraphs[0] if i==0 else tf.add_paragraph()
        para.text=text; para.font.size=size; para.font.color.rgb=SLATE; para.space_after=Pt(12)

# BR-08: Format currency for both outputs.
def money(value): return "${:,.2f}".format(float(value or 0))

# BR-08: Add a slide title.
def slide_title(slide,title,subtitle):
    box=slide.shapes.add_textbox(Inches(.55),Inches(.25),Inches(12.2),Inches(.8)); p=box.text_frame.paragraphs[0]
    p.text=title; p.font.name="Georgia"; p.font.size=Pt(25); p.font.bold=True; p.font.color.rgb=PLUM
    box=slide.shapes.add_textbox(Inches(.58),Inches(.92),Inches(12),Inches(.3)); p=box.text_frame.paragraphs[0]
    p.text=subtitle; p.font.size=Pt(9); p.font.color.rgb=SLATE

# BR-08: Add a KPI tile.
def kpi(slide,x,y,label,value):
    shape=slide.shapes.add_shape(1,Inches(x),Inches(y),Inches(2.9),Inches(.82)); shape.fill.solid(); shape.fill.fore_color.rgb=LIGHT; shape.line.color.rgb=LIGHT
    tf=shape.text_frame; tf.clear(); p=tf.paragraphs[0]; p.text=label.upper(); p.font.size=Pt(8); p.font.color.rgb=SLATE
    p=tf.add_paragraph(); p.text=value; p.font.size=Pt(17); p.font.bold=True; p.font.color.rgb=PLUM

# BR-08: Add a formatted table.
def ppt_table(slide,x,y,w,h,headers,rows,size=8):
    table=slide.shapes.add_table(len(rows)+1,len(headers),Inches(x),Inches(y),Inches(w),Inches(h)).table
    for j,v in enumerate(headers):
        cell=table.cell(0,j); cell.text=str(v); cell.fill.solid(); cell.fill.fore_color.rgb=PLUM
        for p in cell.text_frame.paragraphs: p.font.size=Pt(size); p.font.bold=True; p.font.color.rgb=WHITE
    for i,row in enumerate(rows,1):
        for j,v in enumerate(row):
            cell=table.cell(i,j); cell.text=str(v); cell.fill.solid(); cell.fill.fore_color.rgb=WHITE if i%2 else LIGHT
            for p in cell.text_frame.paragraphs: p.font.size=Pt(size); p.font.color.rgb=SLATE
    return table

# BR-08: Generate the portfolio dashboard, one report per Epic and two statement pages.
def build_presentation(projects,statements,as_of):
    prs=Presentation(); prs.slide_width=Inches(13.333); prs.slide_height=Inches(7.5)
    budget=sum(x["budget"] for x in projects); actuals=sum(x["actuals"] for x in projects); revenue=sum(x["revenue"] for x in projects)
    active=sum(x["status"].casefold() not in {"done","closed","complete","completed"} for x in projects)
    s=prs.slides.add_slide(prs.slide_layouts[6]); slide_title(s,"Steering Committee | Portfolio Overview",f"Reporting date: {as_of:%B %d, %Y}")
    for x,(label,value) in zip([.6,3.7,6.8,9.9],[("Initiatives",str(len(projects))),("Active initiatives",str(active)),("Annual budget",money(budget)),("Actuals YTD",money(actuals))]): kpi(s,x,1.35,* (label,value))
    for x,(label,value) in zip([.6,3.7,6.8,9.9],[("Budget remaining",money(budget-actuals)),("Utilization",f"{actuals/budget*100:.1f}%" if budget else "N/A"),("Revenue",money(revenue)),("Revenue less actuals",money(revenue-actuals))]): kpi(s,x,2.3,label,value)
    rows=[[p["key"],p["name"],p["status"],money(p["budget"]),money(p["actuals"])] for p in projects[:12]] or [["—","No Epic initiatives","—",money(0),money(0)]]
    ppt_table(s,.6,3.3,12.1,3.6,["Epic","Initiative","Status","Budget","Actuals"],rows,8)
    for p in projects:
        s=prs.slides.add_slide(prs.slide_layouts[6]); slide_title(s,p["name"],f'{p["key"]} | Status: {p["status"]}')
        for x,label,value in zip([.6,3.7,6.8,9.9],["Budget","Actuals","Remaining","Revenue"],[money(p["budget"]),money(p["actuals"]),money(p["budget"]-p["actuals"]),money(p["revenue"])]): kpi(s,x,1.2,label,value)
        box=s.shapes.add_textbox(Inches(.65),Inches(2.15),Inches(12),Inches(.55)); para=box.text_frame.paragraphs[0]
        para.text=(p["description"] or "No Epic description supplied in Jira.")[:350]; para.font.size=Pt(9); para.font.color.rgb=SLATE
        sr=[[z["key"],z["name"],z["status"],str(len(z["tasks"])),money(z["budget"]),money(z["actuals"])] for z in p["stories"][:8]] or [["—","No Story milestones","—","0",money(0),money(0)]]
        ppt_table(s,.65,2.85,12,2.0,["Story","Milestone","Status","Tasks","Budget","Actuals"],sr,8)
        tr=[[t["issue_key"],t["task_name"],t["status"],money(t["annual_budget"]),money(t["actuals"])] for t in p["tasks"][:8]] or [["—","No Sub-tasks","—",money(0),money(0)]]
        ppt_table(s,.65,5.05,12,1.75,["Sub-task","Task","Status","Budget","Actuals"],tr,7)
        summary_slide(prs,p)
    for kind,title in [("balance_sheet","Balance Sheet"),("income_statement",f"Income Statement | {as_of.year} YTD")]:
        s=prs.slides.add_slide(prs.slide_layouts[6]); slide_title(s,title,f"As at {as_of:%B %d, %Y}" if kind=="balance_sheet" else f"January 1 to {as_of:%B %d, %Y}")
        rows=[[x["category"],x["code"],x["description"],money(x["amount"])] for x in statements[kind][:24]] or [["—","—","No balances",money(0)]]
        ppt_table(s,.65,1.35,12,5.7,["Category","Account","Account Description","Balance"],rows,8)
    return prs

# BR-08: Generate a drill-through HTML report with the same portfolio, project and statement content.
def build_html(projects,statements,as_of):
    budget=sum(x["budget"] for x in projects); actuals=sum(x["actuals"] for x in projects); revenue=sum(x["revenue"] for x in projects)
    utilization=f"{actuals/budget*100:.1f}%" if budget else "N/A"
    data=json.dumps({"projects":projects,"statements":statements},default=str).replace("</","<\\/")
    table="".join(f'<tr><td>{html.escape(p["key"])}</td><td><button onclick="project({html.escape(json.dumps(p["key"]))})">{html.escape(p["name"])}</button></td><td>{html.escape(p["status"])}</td><td>{money(p["budget"])}</td><td>{money(p["actuals"])}</td></tr>' for p in projects) or '<tr><td colspan="5">No Epic initiatives.</td></tr>'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Steering Committee</title>
<style>:root{{--p:#68314e;--t:#3f706c;--s:#595959;--bg:#f7f5f3}}*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--s);font:15px Arial}}header{{background:var(--p);color:white;padding:24px 4vw}}h1{{font:26px Georgia;margin:0 0 6px}}main{{max-width:1400px;margin:28px auto;padding:0 24px}}.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px;margin:20px 0}}section,.kpi{{background:white;padding:18px;border-radius:8px;box-shadow:0 2px 8px #0001}}.kpi span{{display:block;font-size:11px;text-transform:uppercase}}.kpi strong{{display:block;color:var(--p);font-size:23px;margin-top:8px}}table{{width:100%;border-collapse:collapse}}th{{background:var(--p);color:white;text-align:left}}td,th{{padding:10px;border-bottom:1px solid #eee;font-size:13px}}button{{border:0;background:none;color:var(--t);text-decoration:underline;font-weight:bold;cursor:pointer}}.back{{background:var(--t);color:white;padding:9px 14px;border-radius:5px;text-decoration:none;margin-bottom:16px}}.hidden{{display:none}}h2,h3{{color:var(--p);font-family:Georgia}}.story{{background:white;border-left:4px solid #ba7b6c;padding:12px 16px;margin:10px 0}}.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}}@media(max-width:650px){{td,th{{padding:6px;font-size:11px}}}}</style></head>
<body><header><h1>Steering Committee | Portfolio Overview</h1>Reporting date: {as_of:%B %d, %Y}</header><main>
<div id="home"><div class="kpis"><div class="kpi"><span>Initiatives</span><strong>{len(projects)}</strong></div><div class="kpi"><span>Annual budget</span><strong>{money(budget)}</strong></div><div class="kpi"><span>Actuals YTD</span><strong>{money(actuals)}</strong></div><div class="kpi"><span>Budget remaining</span><strong>{money(budget-actuals)}</strong></div><div class="kpi"><span>Utilization</span><strong>{utilization}</strong></div><div class="kpi"><span>Revenue</span><strong>{money(revenue)}</strong></div></div>
<section><h2>Portfolio initiatives</h2><table><thead><tr><th>Epic</th><th>Initiative</th><th>Status</th><th>Budget</th><th>Actuals</th></tr></thead><tbody>{table}</tbody></table></section>
<section style="margin-top:16px"><h2>Financial statements</h2><button onclick="statement('balance_sheet')">Balance Sheet</button> · <button onclick="statement('income_statement')">Current-year Income Statement</button></section></div>
<div id="projectView" class="hidden"><button class="back" onclick="home()">← Portfolio overview</button><div id="projectBody"></div></div>
<div id="statementView" class="hidden"><button class="back" onclick="home()">← Portfolio overview</button><section><h2 id="statementTitle"></h2><div id="statementBody"></div></section></div></main>
<script>const D={data};function cash(n){{return new Intl.NumberFormat('en-CA',{{style:'currency',currency:'CAD'}}).format(Number(n||0))}}
function esc(v){{const d=document.createElement('div');d.textContent=v;return d.innerHTML}}
function home(){{['home','projectView','statementView'].forEach(x=>document.getElementById(x).classList.toggle('hidden',x!=='home'))}}
function project(key){{const p=D.projects.find(x=>x.key===key);if(!p)return;document.getElementById('home').classList.add('hidden');document.getElementById('statementView').classList.add('hidden');document.getElementById('projectView').classList.remove('hidden');
const stories=p.stories.map(s=>`<div class="story"><h3>${{s.key}} · ${{s.name}}</h3><p>${{s.status}} · Budget ${{cash(s.budget)}} · Actuals ${{cash(s.actuals)}}</p><table><thead><tr><th>Sub-task</th><th>Task</th><th>Status</th><th>Budget</th><th>Actuals</th></tr></thead><tbody>${{s.tasks.map(t=>`<tr><td>${{t.issue_key}}</td><td>${{t.task_name}}</td><td>${{t.status}}</td><td>${{cash(t.annual_budget)}}</td><td>${{cash(t.actuals)}}</td></tr>`).join('')}}</tbody></table></div>`).join('')||'<p>No Stories found.</p>';
document.getElementById('projectBody').innerHTML=`<section><h2>${{p.name}}</h2><p>${{p.key}} · ${{p.status}}</p><div class="grid"><div class="kpi"><span>Budget</span><strong>${{cash(p.budget)}}</strong></div><div class="kpi"><span>Actuals</span><strong>${{cash(p.actuals)}}</strong></div><div class="kpi"><span>Remaining</span><strong>${{cash(p.budget-p.actuals)}}</strong></div><div class="kpi"><span>Revenue</span><strong>${{cash(p.revenue)}}</strong></div></div><p>${{p.description||'No Epic description supplied in Jira.'}}</p></section><section style="margin-top:16px"><h2>Executive summary</h2>${{(p.summary||'').split('\\n\\n').map(x=>`<p>${{esc(x)}}</p>`).join('')}}</section><h2>Milestones and tasks</h2>${{stories}}`}}
function statement(type){{document.getElementById('home').classList.add('hidden');document.getElementById('projectView').classList.add('hidden');document.getElementById('statementView').classList.remove('hidden');const lines=D.statements[type]||[];document.getElementById('statementTitle').textContent=type==='balance_sheet'?'Balance Sheet':'Income Statement | {as_of.year} YTD';document.getElementById('statementBody').innerHTML='<table><thead><tr><th>Category</th><th>Account</th><th>Description</th><th>Balance</th></tr></thead><tbody>'+lines.map(x=>`<tr><td>${{x.category}}</td><td>${{x.code}}</td><td>${{x.description||''}}</td><td>${{cash(x.amount)}}</td></tr>`).join('')+'</tbody></table>'}}</script></body></html>"""

# BR-08: Archive previous outputs; replace an archive copy from the same date.
def archive_outputs(run_date):
    PROCESSED.mkdir(parents=True,exist_ok=True); ARCHIVE.mkdir(parents=True,exist_ok=True)
    for path in (PPT,HTML):
        if path.exists():
            target=ARCHIVE/f"Steering_Committee_{run_date:%Y%m%d}{path.suffix}"
            if target.exists(): target.unlink()
            os.replace(path,target)

# BR-08: Refresh reporting data, archive old files and generate PPTX and HTML.
def generate_reports(connection,jira_rows):
    run_date=date.today(); projects,tasks=build_reporting_data(connection,jira_rows,run_date)
    statements=build_financial_statements(connection,run_date)
    summaries_ok=add_summaries(projects,run_date)
    save_reporting_data(connection,projects,tasks,statements,run_date)
    archive_outputs(run_date); PROCESSED.mkdir(parents=True,exist_ok=True)
    build_presentation(projects,statements,run_date).save(PPT)
    HTML.write_text(build_html(projects,statements,run_date),encoding="utf-8")
    print(f"Created {PPT} and {HTML}")
    return summaries_ok

# BR-06/BR-08: Run import, document matching, MySQL reporting and output generation.
def main():
    jira_rows=load_jira_data(); connection=mysql.connector.connect(host=DB_HOST,port=DB_PORT,database=DB_NAME,user=DB_USER,password=DB_PASSWORD,autocommit=False)
    success=True
    try:
        for source,folder in INCOMING.items():
            if not folder.exists(): print(f"WARNING: missing incoming folder {folder}"); continue
            for path in sorted(folder.glob("*.csv")):
                try: success=process_file(connection,path,source,jira_rows) and success
                except Exception as exc: connection.rollback(); success=False; print(f"IMPORT ERROR {path.name}: {exc}",file=sys.stderr)
        try: success=link_supporting_documents(connection,jira_rows) and success
        except Exception as exc: connection.rollback(); success=False; print(f"SUPPORT ERROR: {exc}",file=sys.stderr)
        try: success=generate_reports(connection,jira_rows) and success
        except Exception as exc: connection.rollback(); success=False; print(f"REPORTING ERROR: {exc}",file=sys.stderr)
    finally: connection.close()
    if not success: raise SystemExit(1)

if __name__=="__main__": main()
