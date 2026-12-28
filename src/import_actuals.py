
import csv
import hashlib
import os
import re
import sys
from decimal import Decimal, InvalidOperation
from datetime import datetime
from pathlib import Path
import mysql.connector

ROOT = Path(__file__).resolve().parent.parent
FOLDERS = {
    "incoming_debit": {
        "header_row": 4,
        "data_row": 7,
        "headers": ["firstbankcard", "transactiontype", "dateposted", "transactionamount", "description"],
        "type": "debit"
    },
    "incoming_credit": {
        "header_row": 3,
        "data_row": 4,
        "headers": ["item", "card", "transactiondate", "postingdate", "transactionamount", "description"],
        "type": "credit"
    }
}

def clean(value):
    return str(value or "").replace("\u00a0", " ").strip().strip("'").strip()

def normalize_header(value):
    return re.sub(r"[^a-z0-9]", "", clean(value).lower())

def parse_date(value):
    value = clean(value)
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Invalid date: {value}")

def parse_amount(value):
    value = clean(value).replace(",", "").replace("$", "")
    try:
        return Decimal(value).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise ValueError(f"Invalid transaction amount: {value}")

def normalize_card(value):
    digits = re.sub(r"\D", "", clean(value))
    if len(digits) < 4:
        raise ValueError("Card number must contain at least four digits")
    return digits[-4:]

def normalize_file(path, folder):
    config = FOLDERS[folder]

    with path.open("r", encoding="utf-8-sig", newline="") as file:
        rows = list(csv.reader(file))

    header_index = config["header_row"] - 1
    data_index = config["data_row"] - 1

    if len(rows) <= header_index:
        raise ValueError("CSV does not contain the expected header row")

    actual_headers = [normalize_header(x) for x in rows[header_index]]
    if actual_headers[:len(config["headers"])] != config["headers"]:
        raise ValueError(
            f"Unexpected CSV headers: {rows[header_index]}"
        )

    normalized = []
    generated_item = 0

    for line_number, row in enumerate(rows[data_index:], start=config["data_row"]):
        if not row or not any(clean(value) for value in row):
            continue

        if config["type"] == "debit":
            if len(row) < 5:
                raise ValueError(f"Invalid debit row {line_number}")

            card = normalize_card(row[0])
            transaction_type = clean(row[1]).upper()

            if transaction_type not in ("CREDIT", "DEBIT"):
                raise ValueError(f"Invalid transaction type on row {line_number}")

            posting_date = parse_date(row[2])
            transaction_date = posting_date
            amount = parse_amount(row[3])
            description = clean(row[4])

            generated_item += 1
            item_number = generated_item

        else:
            if len(row) < 6:
                raise ValueError(f"Invalid credit row {line_number}")

            item_number = int(clean(row[0]))
            card = normalize_card(row[1])
            transaction_date = parse_date(row[2])
            posting_date = parse_date(row[3])
            amount = parse_amount(row[4])
            description = clean(row[5])

        if item_number < 0:
            raise ValueError(f"Invalid item number on row {line_number}")

        if len(description) > 255:
            raise ValueError(f"Description exceeds 255 characters on row {line_number}")

        normalized.append((
            item_number,
            card,
            transaction_date,
            posting_date,
            amount,
            description
        ))

    if not normalized:
        raise ValueError("No transaction rows found in CSV")

    return normalized

def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()

def connect_database():
    return mysql.connector.connect(
        host="127.0.0.1",
        port=int(os.getenv("DB_PORT", "3307")),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        database=os.environ["DB_NAME"],
        connection_timeout=20
    )

def import_file(connection, path, folder):
    digest = file_hash(path)
    cursor = connection.cursor()

    try:
        cursor.execute(
            "SELECT import_id FROM import_log WHERE file_sha256 = %s",
            (digest,)
        )

        if cursor.fetchone():
            print(f"SKIPPED: {path.name} - already imported")
            connection.rollback()
            return 0

        transactions = normalize_file(path, folder)

        cursor.executemany(
            """
            INSERT INTO actuals (
                item_number,
                card_number,
                transaction_date,
                posting_date,
                transaction_amount,
                description
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            transactions
        )

        cursor.execute(
            """
            INSERT INTO import_log (
                file_sha256,
                file_name,
                source_folder,
                rows_imported
            )
            VALUES (%s, %s, %s, %s)
            """,
            (digest, path.name, folder, len(transactions))
        )

        connection.commit()
        print(f"IMPORTED: {path.name} - {len(transactions)} rows")
        return len(transactions)

    except Exception:
        connection.rollback()
        raise

    finally:
        cursor.close()

def main():
    connection = connect_database()
    total = 0
    failures = []

    try:
        for folder in FOLDERS:
            directory = ROOT / folder

            if not directory.exists():
                continue

            for path in sorted(directory.glob("*.csv")):
                try:
                    total += import_file(connection, path, folder)
                except Exception as error:
                    failures.append(f"{path.name}: {error}")
                    print(f"FAILED: {path.name}: {error}")

    finally:
        connection.close()

    print(f"TOTAL ROWS IMPORTED: {total}")

    if failures:
        print("IMPORT ERRORS:")
        for error in failures:
            print(error)
        sys.exit(1)

if __name__ == "__main__":
    main()
