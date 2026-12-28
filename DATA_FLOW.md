# home_economy — Actuals Import and Accounting Journal Data Flow

## Overview

The GitHub Actions workflow imports bank CSV files into the MySQL `actuals` table, retrieves Jira Sub-task keyword rules, matches transaction descriptions, and creates accounting journal entries for unambiguous matches.

```mermaid
flowchart TD
    A["GitHub repository<br/>incoming_debit/*.csv<br/>incoming_credit/*.csv"] --> B["GitHub Actions<br/>import_actuals.yml"]
    B --> C["SSH tunnel<br/>GitHub Actions → Bluehost"]
    B --> D["Jira Cloud REST API<br/>Sub-task issues"]
    D --> E["Load Jira matching rules<br/>Issue key, CSV Keyword array,<br/>Debit Field Code, Credit Field Code"]
    A --> F["src/import_actuals.py<br/>Read and normalize CSV"]
    F --> G["MySQL: actuals<br/>Insert transaction"]
    G --> H["Get transaction_id"]
    E --> I["Match CSV keywords<br/>against transaction description"]
    H --> I
    I --> J{"Number of matching<br/>Jira issue keys?"}
    J -->|"Exactly one"| K["Create accounting_journal row"]
    J -->|"None"| L["Log error<br/>No matching Jira issue"]
    J -->|"More than one"| M["Log error with all<br/>matching issue keys and keywords"]
    K --> N["MySQL: accounting_journal"]
    G --> O["MySQL: import_log<br/>SHA-256 duplicate-file control"]
    L --> O
    M --> O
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

## Data transformations

### 1. Bank CSV → `actuals`

| `actuals` column | Debit CSV | Credit CSV |
|---|---|---|
| `transaction_id` | MySQL auto-increment | MySQL auto-increment |
| `item_number` | Generated within file | `Item #` |
| `card_number` | Last four digits of `First Bank Card` | Last four digits of `Card #` |
| `transaction_date` | `Date Posted` (provisional mapping) | `Transaction Date` |
| `posting_date` | `Date Posted` | `Posting Date` |
| `transaction_amount` | `Transaction Amount` | `Transaction Amount` |
| `description` | `Description` | `Description` |

Debit CSV header is expected on row 4, with data beginning on row 7. Credit CSV header is expected on row 3, with data beginning on row 4.

### 2. Jira Sub-task → matching rule

Only Jira issues with `Issue Type = Sub-task` are considered.

| Jira field | Use |
|---|---|
| `Issue key` | `accounting_journal.budget_code` |
| `CSV Keyword` | Split on commas into individual keywords |
| `Debit Field Code` | `accounting_journal.debit_code` |
| `Credit Field Code` | `accounting_journal.credit_code` |

Keyword comparisons are case-insensitive and use substring matching against the transaction description. Multiple keywords on one issue still identify one issue. If more than one distinct issue key matches, the transaction is reported as ambiguous and no journal row is created.

### 3. `actuals` → `accounting_journal`

| `accounting_journal` column | Source |
|---|---|
| `journal_id` | MySQL auto-increment |
| `transaction_id` | `actuals.transaction_id` |
| `date` | `actuals.transaction_date` |
| `budget_code` | Matching Jira issue key |
| `debit_code` | Jira Debit Field Code |
| `debit` | Absolute transaction amount, rounded to 2 decimal places |
| `credit_code` | Jira Credit Field Code |
| `credit` | Absolute transaction amount, rounded to 2 decimal places |

Amounts are processed with Python `Decimal`, not binary floating-point arithmetic.

## Required GitHub Actions secrets

- `DB_HOST`
- `DB_PORT` (workflow uses local tunnel port `3307` for Python)
- `DB_NAME`
- `DB_USER`
- `DB_PASSWORD`
- `SSH_USER`
- `SSH_PRIVATE_KEY`
- `SSH_KNOWN_HOSTS`
- `JIRA_BASE_URL`
- `JIRA_EMAIL`
- `JIRA_API_TOKEN`

## MySQL tables expected

- `actuals` — transaction table.
- `accounting_journal` — journal table with the columns above; `journal_id` should be auto-increment.
- `import_log` — duplicate-file tracking table with a unique `file_sha256` key and the columns `file_name`, `source_folder`, `rows_imported`, and `imported_at`.

## Important operational behaviour

- A file is skipped when its SHA-256 hash already exists in `import_log`.
- Each file is processed in a MySQL transaction.
- Actuals rows and any successfully matched journal rows are committed together.
- A transaction with no Jira match, multiple matching Jira issue keys, or missing account codes remains in `actuals`; no journal row is created for it. The script prints an error and exits with a failure status after processing.
- The file is still recorded in `import_log` after these row-level matching errors. Therefore, correcting Jira rules alone will not cause that same CSV file to be retried automatically; the unmatched transactions require a separate review/reprocessing procedure.
