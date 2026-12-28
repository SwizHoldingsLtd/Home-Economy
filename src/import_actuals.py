import csv
import hashlib
import os
import sys
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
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
ROOT = Path(__file__).resolve().parents[1]
INCOMING_FOLDERS = {
    "debit": ROOT / "incoming_debit",
    "credit": ROOT / "incoming_credit",
}
JIRA_PAGE_SIZE = 100
MONEY_QUANTUM = Decimal("0.01")


def get_db_connection():
    return mysql.connector.connect(
        host=DB_HOST,
        port=DB_PORT,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASSWORD,
        autocommit=False,
    )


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
    if value.startswith("custom field (") and value.endswith(")"):
        value = value[len("custom field ("):-1].strip()
    return value


def get_jira_field_ids(session):
    fields = jira_request(session, "/rest/api/3/field")
    wanted = {
        "csv keyword": None,
        "credit field code": None,
        "debit field code": None,
    }
    for field in fields:
        name = normalize_field_name(field.get("name"))
        if name in wanted:
            wanted[name] = field["id"]
    missing = [name for name, field_id in wanted.items() if not field_id]
    if missing:
        raise RuntimeError(f"Jira custom fields not found: {', '.join(missing)}")
    return wanted


def field_to_text(value):
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("value") or value.get("name") or value.get("key") or "")
    if isinstance(value, list):
        return ", ".join(filter(None, (field_to_text(item) for item in value)))
    return str(value).strip()


def parse_csv_keywords(value):
    if not value:
        return []
    return [part.strip().casefold() for part in str(value).split(",") if part.strip()]


def get_jira_issues():
    session = requests.Session()
    session.auth = HTTPBasicAuth(JIRA_EMAIL, JIRA_API_TOKEN)
    session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})
    field_ids = get_jira_field_ids(session)
    requested_fields = [
        "issuetype",
        field_ids["csv keyword"],
        field_ids["credit field code"],
        field_ids["debit field code"],
    ]
    jql = 'issuetype = "Sub-task" ORDER BY key ASC'
    issues = []
    next_page_token = None
    while True:
        payload = {
            "jql": jql,
            "fields": requested_fields,
            "maxResults": JIRA_PAGE_SIZE,
        }
        if next_page_token:
            payload["nextPageToken"] = next_page_token
        result = jira_request(session, "/rest/api/3/search/jql", payload)
        for item in result.get("issues", []):
            fields = item.get("fields", {})
            issue_type = (fields.get("issuetype") or {}).get("name", "")
            if issue_type.casefold() != "sub-task":
                continue
            raw_keywords = field_to_text(fields.get(field_ids["csv keyword"]))
            issue = {
                "issue_key": item["key"],
                "csv_keywords": parse_csv_keywords(raw_keywords),
                "debit_code": field_to_text(fields.get(field_ids["debit field code"])),
                "credit_code": field_to_text(fields.get(field_ids["credit field code"])),
            }
            if issue["csv_keywords"]:
                issues.append(issue)
        next_page_token = result.get("nextPageToken")
        if not next_page_token:
            break
    return issues


def match_jira_issue(description, jira_issues):
    description = (description or "").casefold()
    matches = {}
    for issue in jira_issues:
        matched_keywords = [
            keyword for keyword in issue["csv_keywords"]
            if keyword and keyword in description
        ]
        if matched_keywords:
            matches[issue["issue_key"]] = {
                "issue": issue,
                "keywords": matched_keywords,
            }
    if len(matches) == 1:
        return next(iter(matches.values()))["issue"], matches
    return None, matches


def parse_yyyymmdd(value, label):
    value = (value or "").strip()
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError(f"Invalid {label} date {value!r}; expected YYYYMMDD.") from exc


def parse_amount(value):
    try:
        return Decimal(str(value).replace(",", "").strip()).quantize(
            MONEY_QUANTUM, rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid transaction amount: {value!r}") from exc


def normalize_card_number(value):
    digits = "".join(character for character in str(value) if character.isdigit())
    if not digits:
        raise ValueError("Card number is blank or invalid.")
    return digits[-4:]


def read_csv_rows(path, source_type):
    with path.open("r", encoding="utf-8-sig", newline="") as csv_file:
        rows = list(csv.reader(csv_file))
    if source_type == "debit":
        header_index, data_index = 3, 6
        expected = ["first bank card", "transaction type", "date posted",
                    "transaction amount", "description"]
    else:
        header_index, data_index = 2, 3
        expected = ["item #", "card #", "transaction date", "posting date",
                    "transaction amount", "description"]
    if len(rows) <= header_index:
        raise ValueError(f"{path.name}: CSV does not contain the expected header row.")
    headers = [header.strip().casefold() for header in rows[header_index]]
    if headers[:len(expected)] != expected:
        raise ValueError(
            f"{path.name}: unexpected headers on row {header_index + 1}. "
            f"Expected {expected}; found {headers}."
        )
    normalized = []
    for row_number, row in enumerate(rows[data_index:], start=data_index + 1):
        if not row or not any(cell.strip() for cell in row):
            continue
        if len(row) < len(expected):
            raise ValueError(f"{path.name}: row {row_number} has too few columns.")
        if source_type == "debit":
            transaction_type = row[1].strip().upper()
            if transaction_type not in {"CREDIT", "DEBIT"}:
                raise ValueError(
                    f"{path.name}: row {row_number} has invalid transaction type "
                    f"{transaction_type!r}."
                )
            posting_date = parse_yyyymmdd(row[2], "Date Posted")
            transaction = {
                "item_number": len(normalized) + 1,
                "card_number": normalize_card_number(row[0]),
                "transaction_date": posting_date,
                "posting_date": posting_date,
                "transaction_amount": parse_amount(row[3]),
                "description": row[4].strip(),
            }
        else:
            transaction = {
                "item_number": int(row[0].strip()),
                "card_number": normalize_card_number(row[1]),
                "transaction_date": parse_yyyymmdd(row[2], "Transaction Date"),
                "posting_date": parse_yyyymmdd(row[3], "Posting Date"),
                "transaction_amount": parse_amount(row[4]),
                "description": row[5].strip(),
            }
        if not transaction["description"]:
            raise ValueError(f"{path.name}: row {row_number} has a blank description.")
        if len(transaction["description"]) > 255:
            raise ValueError(f"{path.name}: row {row_number} description exceeds 255 characters.")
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
    cursor.execute(
        """
        INSERT INTO actuals
            (item_number, card_number, transaction_date, posting_date,
             transaction_amount, description)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            transaction["item_number"],
            transaction["card_number"],
            transaction["transaction_date"],
            transaction["posting_date"],
            transaction["transaction_amount"],
            transaction["description"],
        ),
    )
    return cursor.lastrowid


def insert_journal_entry(cursor, transaction_id, transaction_date, amount, issue):
    journal_amount = abs(amount).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)
    cursor.execute(
        """
        INSERT INTO accounting_journal
            (transaction_id, `date`, budget_code, debit_code, debit,
             credit_code, credit)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            transaction_id,
            transaction_date,
            issue["issue_key"],
            issue["debit_code"],
            journal_amount,
            issue["credit_code"],
            journal_amount,
        ),
    )


def insert_import_log(cursor, digest, filename, source_folder, rows_imported):
    cursor.execute(
        """
        INSERT INTO import_log
            (file_sha256, file_name, source_folder, rows_imported)
        VALUES (%s, %s, %s, %s)
        """,
        (digest, filename, source_folder, rows_imported),
    )


def process_file(connection, path, source_type, jira_issues):
    digest = file_sha256(path)
    cursor = connection.cursor()
    try:
        if file_already_imported(cursor, digest):
            print(f"SKIP: {path.name} was already imported.")
            connection.rollback()
            return True
        transactions = read_csv_rows(path, source_type)
        imported_count = 0
        errors = []
        for transaction in transactions:
            transaction_id = insert_actual(cursor, transaction)
            imported_count += 1
            issue, matches = match_jira_issue(transaction["description"], jira_issues)
            if len(matches) == 0:
                errors.append(
                    f"ERROR: No Jira Sub-task matched transaction_id {transaction_id}; "
                    f"description={transaction['description']!r}. Journal entry not created."
                )
                continue
            if len(matches) > 1:
                details = "; ".join(
                    f"{key}: {', '.join(value['keywords'])}"
                    for key, value in sorted(matches.items())
                )
                errors.append(
                    f"ERROR: Multiple Jira issue matches for transaction_id {transaction_id}; "
                    f"description={transaction['description']!r}; matches: {details}. "
                    "Journal entry not created."
                )
                continue
            if not issue["debit_code"] or not issue["credit_code"]:
                errors.append(
                    f"ERROR: Jira issue {issue['issue_key']} matched transaction_id "
                    f"{transaction_id}, but a debit or credit code is blank. "
                    "Journal entry not created."
                )
                continue
            insert_journal_entry(
                cursor,
                transaction_id,
                transaction["transaction_date"],
                transaction["transaction_amount"],
                issue,
            )
        insert_import_log(cursor, digest, path.name, source_type, imported_count)
        connection.commit()
        print(
            f"IMPORTED: {path.name}; actuals rows={imported_count}; "
            f"journal errors={len(errors)}."
        )
        for error in errors:
            print(error)
        return len(errors) == 0
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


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
    finally:
        connection.close()
    if not overall_success:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
