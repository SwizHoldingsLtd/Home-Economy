"""Import Actuals. Comments cite the business requirement (BR) IDs.

BR-01 Categorization rules come from Jira     BR-05 Link supporting documents
BR-02 Import bank and credit card CSVs        BR-06 Report exceptions
BR-03 Never import the same file twice        BR-07 Run automatically and securely
BR-04 Create accounting journal entries
"""
import csv
import hashlib
import os
import shlex
import subprocess
import sys
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path, PurePosixPath

import mysql.connector
import requests

# BR-07: Configuration and credentials come from the environment.
DB_HOST = os.environ["DB_HOST"]
DB_PORT = int(os.getenv("DB_PORT", "3307"))
DB_NAME = os.environ["DB_NAME"]
DB_USER = os.environ["DB_USER"]
DB_PASSWORD = os.environ["DB_PASSWORD"]
JIRA_BASE_URL = os.environ["JIRA_BASE_URL"].rstrip("/")
JIRA_EMAIL = os.environ["JIRA_EMAIL"]
JIRA_API_TOKEN = os.environ["JIRA_API_TOKEN"]
SSH_HOST = os.getenv("SSH_HOST", "50.6.108.68")
SSH_USER = os.environ["SSH_USER"]
SSH_KEY_PATH = Path(os.getenv("SSH_KEY_PATH", "~/.ssh/home_economy_key")).expanduser()
SSH_KNOWN_HOSTS = Path(os.getenv("SSH_KNOWN_HOSTS_PATH", "~/.ssh/known_hosts")).expanduser()

DOCUMENT_ROOT = "/home2/rjicjfmy/home_documents"  # BR-05
ROOT = Path(__file__).resolve().parents[1]
INCOMING_FOLDERS = {"debit": ROOT / "incoming_debit", "credit": ROOT / "incoming_credit"}  # BR-02
# BR-02: For each source: header row index, first data row index, expected headers.
CSV_LAYOUTS = {
    "debit": (3, 6, ["first bank card", "transaction type", "date posted", "transaction amount", "description"]),
    "credit": (2, 3, ["item #", "card #", "transaction date", "posting date", "transaction amount", "description"]),
}

# ---------- BR-01: Categorization rules from Jira ----------

# BR-01: Call the Jira API, retrying when rate limited.
def jira_request(session, endpoint, payload=None):
    method = "GET" if payload is None else "POST"
    for attempt in range(4):
        response = session.request(method, JIRA_BASE_URL + endpoint, json=payload, timeout=60)
        if response.status_code != 429 or attempt == 3:
            break
        time.sleep(int(response.headers.get("Retry-After", "5")))
    response.raise_for_status()
    return response.json()

# BR-01: Reduce "Custom field (X)" to "x" so fields can be found by name.
def normalize_field_name(value):
    name = (value or "").strip().casefold()
    if name.startswith("custom field (") and name.endswith(")"):
        return name[len("custom field ("):-1].strip()
    return name

# BR-01: Convert any Jira field value to plain text.
def field_to_text(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("value") or value.get("name") or value.get("key") or "").strip()
    if isinstance(value, list):
        return ", ".join(filter(None, map(field_to_text, value)))
    return str(value).strip()

# BR-01: Load keywords, debit code and credit code from every Jira Sub-task.
def get_jira_issues():
    session = requests.Session()
    session.auth = (JIRA_EMAIL, JIRA_API_TOKEN)
    session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    ids = {normalize_field_name(f.get("name")): f["id"] for f in jira_request(session, "/rest/api/3/field")}
    wanted = ["csv keyword", "credit field code", "debit field code"]
    missing = [name for name in wanted if not ids.get(name)]
    if missing:
        raise RuntimeError(f"Jira custom fields not found: {', '.join(missing)}")

    payload = {
        "jql": 'issuetype = "Sub-task" ORDER BY key ASC',
        "fields": ["issuetype"] + [ids[name] for name in wanted],
        "maxResults": 100,
    }
    issues = []
    while True:
        result = jira_request(session, "/rest/api/3/search/jql", payload)
        for item in result.get("issues", []):
            values = item.get("fields", {})
            if (values.get("issuetype") or {}).get("name", "").casefold() != "sub-task":
                continue
            text = field_to_text(values.get(ids["csv keyword"]))
            keywords = [word.strip().casefold() for word in text.split(",") if word.strip()]
            if keywords:
                issues.append({
                    "issue_key": item["key"],
                    "csv_keywords": keywords,
                    "debit_code": field_to_text(values.get(ids["debit field code"])),
                    "credit_code": field_to_text(values.get(ids["credit field code"])),
                })
        token = result.get("nextPageToken")
        if not token:
            return issues
        payload = {**payload, "nextPageToken": token}

# ---------- BR-02: Read bank and credit card CSVs ----------

# BR-02: Parse a YYYYMMDD date.
def parse_yyyymmdd(value, label):
    try:
        return datetime.strptime(str(value).strip(), "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid {label} date {value!r}; expected YYYYMMDD.") from exc

# BR-02: Parse an amount to two decimal places.
def parse_amount(value):
    try:
        return Decimal(str(value).replace(",", "").strip()).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid transaction amount: {value!r}") from exc

# BR-02: Validate a CSV file and convert it to a common transaction format.
def read_csv_rows(path, source_type):
    header_index, data_index, expected = CSV_LAYOUTS[source_type]
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        rows = list(csv.reader(source))
    if len(rows) <= header_index:
        raise ValueError(f"{path.name}: CSV does not contain the expected header row.")
    headers = [header.strip().casefold() for header in rows[header_index]]
    if headers[:len(expected)] != expected:
        raise ValueError(f"{path.name}: unexpected headers on row {header_index + 1}. Expected {expected}; found {headers}.")

    transactions = []
    for row_number, row in enumerate(rows[data_index:], start=data_index + 1):
        if not any(cell.strip() for cell in row):
            continue
        if len(row) < len(expected):
            raise ValueError(f"{path.name}: row {row_number} has too few columns.")
        if source_type == "debit":
            date_text, amount, description, date_label = row[2], row[3], row[4], "Date Posted"
        else:
            date_text, amount, description, date_label = row[2], row[4], row[5], "Transaction Date"
        transaction_date = parse_yyyymmdd(date_text, date_label)
        amount = abs(parse_amount(amount))
        description = description.strip()
        if not description or len(description) > 255:
            raise ValueError(f"{path.name}: row {row_number} has a blank or overlength description.")
        transactions.append({
            "item_number": len(transactions) + 1, "source": path.name, "transaction_date": transaction_date,
            "transaction_amount": amount, "description": description,
        })
    return transactions

# ---------- BR-04: Accounting journal ----------

# BR-04: Find the Jira Sub-tasks whose keywords appear in a description.
def match_jira_issue(description, jira_issues):
    text = (description or "").casefold()
    matches = {}
    for issue in jira_issues:
        keywords = [word for word in issue["csv_keywords"] if word in text]
        if keywords:
            matches[issue["issue_key"]] = (issue, keywords)
    issue = next(iter(matches.values()))[0] if len(matches) == 1 else None
    return issue, matches

# BR-04, BR-06: Create the journal entry, or return the reason it could not be created.
def create_journal_entry(cursor, transaction_id, transaction, jira_issues):
    issue, matches = match_jira_issue(transaction["description"], jira_issues)
    if not issue:
        detail = "No Jira Sub-task matched."
        if matches:
            detail = "Multiple Jira issues matched: " + "; ".join(
                f"{key}: {', '.join(words)}" for key, (_, words) in sorted(matches.items()))
        return f"ERROR: transaction_id {transaction_id}: {detail} Journal entry not created."
    if not issue["debit_code"] or not issue["credit_code"]:
        return (f"ERROR: Jira issue {issue['issue_key']} matched transaction_id {transaction_id}, "
                "but a debit or credit code is blank. Journal entry not created.")
    value = transaction["transaction_amount"]
    cursor.execute(
        "INSERT INTO accounting_journal (transaction_id, `date`, budget_code, debit_code, debit, credit_code, credit) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (transaction_id, transaction["transaction_date"], issue["issue_key"],
         issue["debit_code"], value, issue["credit_code"], value))
    return None

# ---------- BR-02, BR-03: Import one file ----------

# BR-02, BR-03, BR-06: Import a new file as a single database transaction.
def process_file(connection, path, source_type, jira_issues):
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    cursor = connection.cursor()
    try:
        # BR-03: Skip a file whose content was imported before.
        cursor.execute("SELECT import_id FROM import_log WHERE file_sha256 = %s", (digest,))
        if cursor.fetchone() is not None:
            print(f"SKIP: {path.name} was already imported.")
            connection.rollback()
            return True

        transactions = read_csv_rows(path, source_type)
        errors = []
        for transaction in transactions:
            cursor.execute(
                "INSERT INTO actuals (item_number, source, transaction_date, "
                "transaction_amount, description) VALUES (%s, %s, %s, %s, %s)",
                tuple(transaction.values()))
            error = create_journal_entry(cursor, cursor.lastrowid, transaction, jira_issues)
            if error:
                errors.append(error)

        cursor.execute(
            "INSERT INTO import_log (file_sha256, file_name, source_folder, rows_imported) VALUES (%s, %s, %s, %s)",
            (digest, path.name, source_type, len(transactions)))
        connection.commit()
        print(f"IMPORTED: {path.name}; actuals rows={len(transactions)}; journal errors={len(errors)}.")
        for error in errors:
            print(error)
        return not errors
    finally:
        cursor.close()

# ---------- BR-05: Supporting documents ----------

# BR-05, BR-07: List the document files on the server over SSH.
def list_remote_documents():
    if not SSH_KEY_PATH.is_file() or not SSH_KNOWN_HOSTS.is_file():
        raise FileNotFoundError("SSH private key or known_hosts file is missing; check the workflow SSH setup.")
    command = [
        "ssh", "-i", str(SSH_KEY_PATH),
        "-o", f"UserKnownHostsFile={SSH_KNOWN_HOSTS}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=20",
        f"{SSH_USER}@{SSH_HOST}",
        f"find {shlex.quote(DOCUMENT_ROOT)} -type f -print",
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=180)
    return sorted(line.strip() for line in result.stdout.splitlines() if line.strip())

# BR-05: Read keyword and date from a file named keyword_YYYYMMDD.ext.
def parse_document_filename(file_path):
    keyword, _, date_text = PurePosixPath(file_path).stem.rpartition("_")
    if not keyword:
        return None
    try:
        return keyword.casefold(), parse_yyyymmdd(date_text, "document filename")
    except ValueError:
        return None

# BR-05, BR-06: Link each document to the one journal entry it matches.
def link_supporting_documents(connection, jira_issues):
    issue_keywords = {issue["issue_key"]: set(issue["csv_keywords"]) for issue in jira_issues}
    paths = list_remote_documents()
    cursor = connection.cursor()
    linked = existing = unmatched = ambiguous = 0
    try:
        for file_path in paths:
            parsed = parse_document_filename(file_path)
            if not parsed:
                continue
            keyword, document_date = parsed
            cursor.execute(
                "SELECT aj.journal_id, aj.budget_code FROM accounting_journal aj "
                "JOIN actuals a ON a.transaction_id = aj.transaction_id "
                "WHERE DATE(aj.`date`) = %s AND a.transaction_date = %s",
                (document_date, document_date))
            journal_ids = [journal_id for journal_id, budget_code in cursor.fetchall()
                           if keyword in issue_keywords.get(str(budget_code), set())]
            if not journal_ids:
                unmatched += 1
                print(f"UNMATCHED DOCUMENT: {file_path}")
            elif len(journal_ids) > 1:
                ambiguous += 1
                print(f"AMBIGUOUS DOCUMENT: {file_path}; matching journal_ids={journal_ids}; no support row created.")
            elif len(file_path) > 500:
                print(f"ERROR: file path exceeds support.file_path limit of 500 characters: {file_path}")
            else:
                link = (journal_ids[0], file_path)
                cursor.execute("SELECT document_id FROM support WHERE journal_id = %s AND file_path = %s LIMIT 1", link)
                if cursor.fetchone():
                    existing += 1
                else:
                    cursor.execute("INSERT INTO support (journal_id, file_path) VALUES (%s, %s)", link)
                    linked += 1
        connection.commit()
    finally:
        cursor.close()
    print(f"SUPPORT SCAN: files={len(paths)}; linked={linked}; already linked={existing}; "
          f"unmatched={unmatched}; ambiguous={ambiguous}.")
    return unmatched == 0 and ambiguous == 0

# ---------- BR-07: Run the process ----------

# BR-07, BR-06: Run all steps and fail the run if anything needs attention.
def main():
    jira_issues = get_jira_issues()
    print(f"Loaded {len(jira_issues)} Jira Sub-task keyword rules.")
    connection = mysql.connector.connect(
        host=DB_HOST, port=DB_PORT, database=DB_NAME, user=DB_USER, password=DB_PASSWORD, autocommit=False)
    success = True
    try:
        for source_type, folder in INCOMING_FOLDERS.items():
            if not folder.exists():
                print(f"WARNING: Incoming folder does not exist: {folder}")
                continue
            for path in sorted(folder.glob("*.csv")):
                try:
                    success = process_file(connection, path, source_type, jira_issues) and success
                except Exception as exc:
                    connection.rollback()
                    success = False
                    print(f"ERROR processing {path.name}: {exc}", file=sys.stderr)
        try:
            success = link_supporting_documents(connection, jira_issues) and success
        except Exception as exc:
            connection.rollback()
            success = False
            print(f"ERROR scanning Bluehost supporting documents: {exc}", file=sys.stderr)
    finally:
        connection.close()
    if not success:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
