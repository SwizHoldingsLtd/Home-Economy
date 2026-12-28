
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
from requests.auth import HTTPBasicAuth

# Configuration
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
DOCUMENT_ROOT = "/home2/rjicjfmy/home_documents"
ROOT = Path(__file__).resolve().parents[1]
INCOMING_FOLDERS = {"debit": ROOT / "incoming_debit", "credit": ROOT / "incoming_credit"}
JIRA_PAGE_SIZE = 100
MONEY_QUANTUM = Decimal("0.01")


def get_db_connection():
    return mysql.connector.connect(host=DB_HOST, port=DB_PORT, database=DB_NAME, user=DB_USER, password=DB_PASSWORD, autocommit=False)


def jira_request(session, endpoint, payload=None):
    url = f"{JIRA_BASE_URL}{endpoint}"
    for attempt in range(4):
        response = session.post(url, json=payload, timeout=60) if payload is not None else session.get(url, timeout=60)
        if response.status_code == 429 and attempt < 3:
            time.sleep(int(response.headers.get("Retry-After", "5")))
            continue
        response.raise_for_status()
        return response.json()
    raise RuntimeError("Jira API request failed after repeated rate limits.")


def normalize_field_name(value):
    value = (value or "").strip().casefold()
    return value[len("custom field ("):-1].strip() if value.startswith("custom field (") and value.endswith(")") else value


def field_to_text(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("value") or value.get("name") or value.get("key") or "").strip()
    if isinstance(value, list):
        return ", ".join(filter(None, (field_to_text(item) for item in value)))
    return str(value).strip()


def parse_csv_keywords(value):
    return [part.strip().casefold() for part in str(value or "").split(",") if part.strip()]


def get_jira_issues():
    session = requests.Session()
    session.auth = HTTPBasicAuth(JIRA_EMAIL, JIRA_API_TOKEN)
    session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
    fields = jira_request(session, "/rest/api/3/field")
    wanted = {"csv keyword": None, "credit field code": None, "debit field code": None}
    for field in fields:
        name = normalize_field_name(field.get("name"))
        if name in wanted:
            wanted[name] = field["id"]
    missing = [name for name, field_id in wanted.items() if not field_id]
    if missing:
        raise RuntimeError(f"Jira custom fields not found: {', '.join(missing)}")
    requested = ["issuetype", wanted["csv keyword"], wanted["credit field code"], wanted["debit field code"]]
    issues, token = [], None
    while True:
        payload = {"jql": 'issuetype = "Sub-task" ORDER BY key ASC', "fields": requested, "maxResults": JIRA_PAGE_SIZE}
        if token:
            payload["nextPageToken"] = token
        result = jira_request(session, "/rest/api/3/search/jql", payload)
        for item in result.get("issues", []):
            values = item.get("fields", {})
            if (values.get("issuetype") or {}).get("name", "").casefold() != "sub-task":
                continue
            issue = {
                "issue_key": item["key"],
                "csv_keywords": parse_csv_keywords(field_to_text(values.get(wanted["csv keyword"]))),
                "debit_code": field_to_text(values.get(wanted["debit field code"])),
                "credit_code": field_to_text(values.get(wanted["credit field code"])),
            }
            if issue["csv_keywords"]:
                issues.append(issue)
        token = result.get("nextPageToken")
        if not token:
            break
    return issues


def match_jira_issue(description, jira_issues):
    matches = {}
    for issue in jira_issues:
        keywords = [word for word in issue["csv_keywords"] if word in (description or "").casefold()]
        if keywords:
            matches[issue["issue_key"]] = {"issue": issue, "keywords": keywords}
    return (next(iter(matches.values()))["issue"] if len(matches) == 1 else None), matches


def parse_yyyymmdd(value, label):
    try:
        return datetime.strptime(str(value).strip(), "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid {label} date {value!r}; expected YYYYMMDD.") from exc


def parse_amount(value):
    try:
        return Decimal(str(value).replace(",", "").strip()).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid transaction amount: {value!r}") from exc


def normalize_card_number(value):
    digits = "".join(character for character in str(value) if character.isdigit())
    if not digits:
        raise ValueError("Card number is blank or invalid.")
    return digits[-4:]


def read_csv_rows(path, source_type):
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        rows = list(csv.reader(source))
    if source_type == "debit":
        header_index, data_index = 3, 6
        expected = ["first bank card", "transaction type", "date posted", "transaction amount", "description"]
    else:
        header_index, data_index = 2, 3
        expected = ["item #", "card #", "transaction date", "posting date", "transaction amount", "description"]
    if len(rows) <= header_index:
        raise ValueError(f"{path.name}: CSV does not contain the expected header row.")
    headers = [header.strip().casefold() for header in rows[header_index]]
    if headers[:len(expected)] != expected:
        raise ValueError(f"{path.name}: unexpected headers on row {header_index + 1}. Expected {expected}; found {headers}.")
    normalized = []
    for row_number, row in enumerate(rows[data_index:], start=data_index + 1):
        if not row or not any(cell.strip() for cell in row):
            continue
        if len(row) < len(expected):
            raise ValueError(f"{path.name}: row {row_number} has too few columns.")
        if source_type == "debit":
            transaction_type = row[1].strip().upper()
            if transaction_type not in {"CREDIT", "DEBIT"}:
                raise ValueError(f"{path.name}: row {row_number} has invalid transaction type {transaction_type!r}.")
            posting_date = parse_yyyymmdd(row[2], "Date Posted")
            transaction = {"item_number": len(normalized) + 1, "card_number": normalize_card_number(row[0]), "transaction_date": posting_date, "posting_date": posting_date, "transaction_amount": parse_amount(row[3]), "description": row[4].strip()}
        else:
            transaction = {"item_number": int(row[0].strip()), "card_number": normalize_card_number(row[1]), "transaction_date": parse_yyyymmdd(row[2], "Transaction Date"), "posting_date": parse_yyyymmdd(row[3], "Posting Date"), "transaction_amount": parse_amount(row[4]), "description": row[5].strip()}
        if not transaction["description"] or len(transaction["description"]) > 255:
            raise ValueError(f"{path.name}: row {row_number} has a blank or overlength description.")
        normalized.append(transaction)
    return normalized


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_already_imported(cursor, digest):
    cursor.execute("SELECT import_id FROM import_log WHERE file_sha256 = %s", (digest,))
    return cursor.fetchone() is not None


def insert_actual(cursor, transaction):
    cursor.execute("INSERT INTO actuals (item_number, card_number, transaction_date, posting_date, transaction_amount, description) VALUES (%s, %s, %s, %s, %s, %s)", (transaction["item_number"], transaction["card_number"], transaction["transaction_date"], transaction["posting_date"], transaction["transaction_amount"], transaction["description"]))
    return cursor.lastrowid


def insert_journal_entry(cursor, transaction_id, transaction_date, amount, issue):
    value = abs(amount).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    cursor.execute("INSERT INTO accounting_journal (transaction_id, `date`, budget_code, debit_code, debit, credit_code, credit) VALUES (%s, %s, %s, %s, %s, %s, %s)", (transaction_id, transaction_date, issue["issue_key"], issue["debit_code"], value, issue["credit_code"], value))
    return cursor.lastrowid


def insert_import_log(cursor, digest, filename, source_folder, rows_imported):
    cursor.execute("INSERT INTO import_log (file_sha256, file_name, source_folder, rows_imported) VALUES (%s, %s, %s, %s)", (digest, filename, source_folder, rows_imported))


def process_file(connection, path, source_type, jira_issues):
    digest = file_sha256(path)
    cursor = connection.cursor()
    try:
        if file_already_imported(cursor, digest):
            print(f"SKIP: {path.name} was already imported.")
            connection.rollback()
            return True
        transactions = read_csv_rows(path, source_type)
        imported_count, errors = 0, []
        for transaction in transactions:
            transaction_id = insert_actual(cursor, transaction)
            imported_count += 1
            issue, matches = match_jira_issue(transaction["description"], jira_issues)
            if not issue:
                if not matches:
                    detail = "No Jira Sub-task matched."
                else:
                    detail = "Multiple Jira issues matched: " + "; ".join(f"{key}: {', '.join(value['keywords'])}" for key, value in sorted(matches.items()))
                errors.append(f"ERROR: transaction_id {transaction_id}: {detail} Journal entry not created.")
                continue
            if not issue["debit_code"] or not issue["credit_code"]:
                errors.append(f"ERROR: Jira issue {issue['issue_key']} matched transaction_id {transaction_id}, but a debit or credit code is blank. Journal entry not created.")
                continue
            insert_journal_entry(cursor, transaction_id, transaction["transaction_date"], transaction["transaction_amount"], issue)
        insert_import_log(cursor, digest, path.name, source_type, imported_count)
        connection.commit()
        print(f"IMPORTED: {path.name}; actuals rows={imported_count}; journal errors={len(errors)}.")
        for error in errors:
            print(error)
        return not errors
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def list_remote_documents():
    if not SSH_KEY_PATH.is_file() or not SSH_KNOWN_HOSTS.is_file():
        raise FileNotFoundError("SSH private key or known_hosts file is missing; check the workflow SSH setup.")
    remote_command = f"find {shlex.quote(DOCUMENT_ROOT)} -type f -print"
    command = ["ssh", "-i", str(SSH_KEY_PATH), "-o", f"UserKnownHostsFile={SSH_KNOWN_HOSTS}", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", f"{SSH_USER}@{SSH_HOST}", remote_command]
    result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=180)
    return sorted(line.strip() for line in result.stdout.splitlines() if line.strip())


def parse_document_filename(file_path):
    name = PurePosixPath(file_path).name
    stem = PurePosixPath(name).stem
    keyword, separator, date_text = stem.rpartition("_")
    if not separator or not keyword:
        return None
    try:
        document_date = parse_yyyymmdd(date_text, "document filename")
    except ValueError:
        return None
    return keyword.casefold(), document_date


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
            cursor.execute("SELECT aj.journal_id, aj.budget_code FROM accounting_journal aj JOIN actuals a ON a.transaction_id = aj.transaction_id WHERE DATE(aj.`date`) = %s AND a.transaction_date = %s", (document_date, document_date))
            candidates = [(journal_id, budget_code) for journal_id, budget_code in cursor.fetchall() if keyword in issue_keywords.get(str(budget_code), set())]
            if not candidates:
                unmatched += 1
                print(f"UNMATCHED DOCUMENT: {file_path}")
                continue
            if len(candidates) > 1:
                ambiguous += 1
                print(f"AMBIGUOUS DOCUMENT: {file_path}; matching journal_ids={[row[0] for row in candidates]}; no support row created.")
                continue
            journal_id = candidates[0][0]
            if len(file_path) > 500:
                print(f"ERROR: file path exceeds support.file_path limit of 500 characters: {file_path}")
                continue
            cursor.execute("SELECT document_id FROM support WHERE journal_id = %s AND file_path = %s LIMIT 1", (journal_id, file_path))
            if cursor.fetchone():
                existing += 1
                continue
            cursor.execute("INSERT INTO support (journal_id, file_path) VALUES (%s, %s)", (journal_id, file_path))
            linked += 1
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()
    print(f"SUPPORT SCAN: files={len(paths)}; linked={linked}; already linked={existing}; unmatched={unmatched}; ambiguous={ambiguous}.")
    return unmatched == 0 and ambiguous == 0


def main():
    jira_issues = get_jira_issues()
    print(f"Loaded {len(jira_issues)} Jira Sub-task keyword rules.")
    connection = get_db_connection()
    overall_success = True
    try:
        for source_type, folder in INCOMING_FOLDERS.items():
            if not folder.exists():
                print(f"WARNING: Incoming folder does not exist: {folder}")
                continue
            for path in sorted(folder.glob("*.csv")):
                try:
                    if not process_file(connection, path, source_type, jira_issues):
                        overall_success = False
                except Exception as exc:
                    connection.rollback()
                    overall_success = False
                    print(f"ERROR processing {path.name}: {exc}", file=sys.stderr)
        try:
            if not link_supporting_documents(connection, jira_issues):
                overall_success = False
        except Exception as exc:
            connection.rollback()
            overall_success = False
            print(f"ERROR scanning Bluehost supporting documents: {exc}", file=sys.stderr)
    finally:
        connection.close()
    if not overall_success:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
