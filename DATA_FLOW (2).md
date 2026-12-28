# home_economy — Actuals Import and Supporting Documents

## Overview

The `Import Actuals` GitHub Actions workflow imports bank CSV files, retrieves Jira Sub-task matching rules, creates accounting journal entries for unambiguous matches, and links supporting documents stored on Bluehost.

The workflow also runs on a daily schedule. This lets it discover documents uploaded after the original bank CSV was processed. Previously imported CSV files are skipped using their SHA-256 file hash, but the supporting-document scan still runs.

## Data flow

```mermaid
flowchart TD
    A["GitHub repository<br/>incoming_debit/*.csv<br/>incoming_credit/*.csv"] --> B["GitHub Actions<br/>import_actuals.yml"]
    B --> C["SSH tunnel to Bluehost MySQL"]
    B --> D["SSH command to list Bluehost files"]
    B --> E["Jira Cloud REST API"]
    E --> F["Sub-task rules<br/>CSV Keyword, Debit Field Code,<br/>Credit Field Code, Issue key"]
    A --> G["src/import_actuals.py"]
    G --> H["MySQL actuals"]
    H --> I["Match transaction description<br/>against Jira CSV Keywords"]
    F --> I
    I --> J{"Exactly one Jira issue?"}
    J -->|Yes| K["Insert accounting_journal row"]
    J -->|No / multiple| L["Report error; no journal row"]
    D --> M["Scan /home2/rjicjfmy/home_documents<br/>recursively"]
    M --> N["Parse KEYWORD_YYYYMMDD filename"]
    F --> O["Match filename keyword<br/>to Jira CSV Keyword"]
    N --> P["Match date and keyword<br/>to existing journal entry"]
    O --> P
    K --> P
    P --> Q{"Exactly one journal entry?"}
    Q -->|Yes| R["Insert support row"]
    Q -->|No / multiple| S["Report unmatched or ambiguous file"]
    R --> T["MySQL support<br/>journal_id + file_path"]
    G --> U["MySQL import_log<br/>SHA-256 duplicate-file control"]
```

## Repository structure

```text
home_economy/
├── .github/
│   └── workflows/
│       └── import_actuals.yml
├── src/
│   └── import_actuals.py
├── incoming_debit/
│   └── .gitkeep
├── incoming_credit/
│   └── .gitkeep
├── requirements.txt
└── DATA_FLOW.md
```

## Bank CSV formats

| Source | Header row | First data row | Expected columns |
|---|---:|---:|---|
| Debit | 4 | 7 | `First Bank Card`, `Transaction Type`, `Date Posted`, `Transaction Amount`, `Description` |
| Credit | 3 | 4 | `Item #`, `Card #`, `Transaction Date`, `Posting Date`, `Transaction Amount`, `Description` |

The debit file does not provide a separate transaction date in this format, so `Date Posted` is used for both `actuals.transaction_date` and `actuals.posting_date`. Debit `item_number` values are generated sequentially within each file. Credit `item_number` is read from `Item #`.

Card numbers are reduced to their last four digits before storage. The original signed amount is stored in `actuals`; the journal debit and credit amounts are both the absolute amount rounded to two decimal places.

## Jira matching

The script retrieves Jira issues whose issue type is `Sub-task` and reads these fields:

| Jira field | Use |
|---|---|
| Issue key | Stored in `accounting_journal.budget_code` |
| CSV Keyword | Split on commas and compared case-insensitively |
| Debit Field Code | Stored in `accounting_journal.debit_code` |
| Credit Field Code | Stored in `accounting_journal.credit_code` |

For bank transactions, each keyword is searched as a case-insensitive substring of the transaction description. Multiple matching keywords from the same Jira issue still count as one matching issue. If no issue matches, more than one distinct issue matches, or either account code is blank, the script reports an error and does not create a journal row for that transaction.

## Supporting-document matching

The script scans this Bluehost directory recursively using SSH:

```text
/home2/rjicjfmy/home_documents/
```

This includes files in `invoices/`, `other/`, `receipts/`, and any future subfolders beneath `home_documents`.

The expected filename pattern is:

```text
KEYWORD_YYYYMMDD.ext
```

Example:

```text
METERGY_20260331.pdf
```

The extension is ignored. The keyword is matched against the comma-separated Jira Sub-task `CSV Keyword` values, and the date is matched to the journal transaction date. The script then inserts the full Bluehost path into the existing `support` table.

Multiple files may link to the same journal entry. The script checks for an existing `(journal_id, file_path)` pair before inserting, so repeated scans do not create duplicate links. If no journal entry matches or multiple journal entries match, the script reports the file and does not guess.

## Database tables used

### `actuals`

| Column | Use |
|---|---|
| `transaction_id` | Auto-increment primary key |
| `item_number` | Source item number or generated debit sequence |
| `card_number` | Last four card digits |
| `transaction_date` | Transaction date (debit: `Date Posted`) |
| `posting_date` | Posting date |
| `transaction_amount` | Original signed amount |
| `description` | Bank transaction description |

### `accounting_journal`

The script expects these columns: `journal_id` (auto-increment), `transaction_id`, `date`, `budget_code`, `debit_code`, `debit`, `credit_code`, and `credit`.

### `support`

The existing table is used without changing its schema:

| Column | Type | Use |
|---|---|---|
| `document_id` | `INT UNSIGNED`, auto-increment | Unique document record |
| `journal_id` | `INT UNSIGNED` | Related `accounting_journal.journal_id` |
| `file_path` | `VARCHAR(500)` | Full Bluehost filesystem path |

### `import_log`

The script expects an `import_log` table with a unique `file_sha256` value to prevent importing the same CSV content more than once. The expected columns are `import_id`, `file_sha256`, `file_name`, `source_folder`, `rows_imported`, and `imported_at`.

## GitHub repository secrets

Configure these repository secrets:

- `DB_HOST` — Bluehost SSH/MySQL host, currently `50.6.108.68`.
- `DB_NAME` — `rjicjfmy_home_economy`.
- `DB_USER` — MySQL username.
- `DB_PASSWORD` — MySQL password.
- `SSH_USER` — Bluehost SSH username, currently `rjicjfmy`.
- `SSH_PRIVATE_KEY` — private key matching the authorized Bluehost public key.
- `SSH_KNOWN_HOSTS` — verified Bluehost SSH host-key line.
- `JIRA_BASE_URL` — Jira site URL.
- `JIRA_EMAIL` — Jira account email used for API authentication.
- `JIRA_API_TOKEN` — Jira API token.

The workflow creates an SSH tunnel from the GitHub runner's local port `3307` to Bluehost MySQL port `3306`. It also uses SSH to run `find` on the Bluehost document directory. The Python script expects `DB_HOST=127.0.0.1` and `DB_PORT=3307` inside the workflow step.

## Python dependencies

`requirements.txt` must include:

```text
mysql-connector-python>=9.0,<10
requests>=2.32,<3
```

The workflow runner also uses the system OpenSSH client; no Python SSH package is required.

## Workflow schedule and behaviour

The workflow runs when files under `incoming_debit/` or `incoming_credit/` change on `main`, when manually dispatched, and daily at `13:17 UTC`.

Each run:

1. Loads Jira Sub-task rules.
2. Imports any unprocessed debit and credit CSV files.
3. Skips CSV files whose SHA-256 hash already exists in `import_log`.
4. Scans the Bluehost document directory and links any newly matched files, including files for journal entries imported on earlier runs.

The daily schedule is in UTC and does not automatically adjust for daylight saving time.

## Operational cautions

- Confirm the MySQL table and column names match the assumptions above before running the workflow.
- The script logs a CSV as imported even when individual transaction rows have Jira matching errors. Such rows remain in `actuals` without journal entries; the same CSV will be skipped on later runs. A separate reprocessing procedure would be needed to resolve those rows later.
- The supporting-document scan runs independently of whether a CSV was newly imported, but it can only link documents to journal entries that already exist.
- A filename must end in an underscore followed by an eight-digit date, for example `METERGY_20260331.pdf`.
- The script stores file paths; it does not download, move, rename, or modify the documents on Bluehost.
- Test with a small known CSV and a known document before relying on unattended imports.
