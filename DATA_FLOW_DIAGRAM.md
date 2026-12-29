# Steering Committee Reporting — Data Flow Diagram

```mermaid
flowchart TD
 A[GitHub Actions] --> B[import_actuals.py]
 E[incoming_debit CSVs] --> B
 F[incoming_credit CSVs] --> B
 B --> C[Jira REST API v3]
 C --> D[Epic → Story → Sub-task mappings]
 B --> G{Filename exists in import_log?}
 G -->|Yes| H[Raise duplicate filename error]
 G -->|No| I[Insert import_log row]
 I --> J[Validate and normalize CSV]
 J --> K[(MySQL actuals)]
 D --> L[Match transaction description to Sub-task]
 K --> L
 L --> M[(MySQL accounting_journal)]
 N[Bluehost documents] --> O[SSH scan]
 M --> O
 D --> P[Build Epic reporting dataset]
 M --> P
 Q[(MySQL chart_of_accounts)] --> R[Build financial statements]
 M --> R
 P --> S[(reporting_projects and reporting_tasks)]
 R --> T[(reporting_financials)]
 S --> U[Portfolio dashboard and project reports]
 Y[prompts/executive_summary_prompt.txt] --> Z[ollama_client.py + local Ollama model]
 S --> Z
 Z --> U
 T --> U
 U --> V[Archive existing output files]
 V --> W[processed/Steering_Committee.pptx]
 V --> X[processed/Steering_Committee.html]
```

## Sequence

1. GitHub Actions invokes `src/import_actuals.py` for changes under `incoming_debit/` or `incoming_credit/`.
2. Jira REST API v3 supplies the Epic → Story → Sub-task hierarchy and the Sub-task fields `CSV Keyword`, `Debit Field Code`, `Credit Field Code` and `Annual Budget`.
3. Before reading a CSV, the importer checks `import_log.file_name`. A matching name raises a duplicate-import error. A new name is logged within the same database transaction as its import.
4. Debit and credit CSVs are validated against their source-specific header and data-row positions. The importer normalizes dates, amounts and descriptions, then inserts rows into `actuals`.
5. Each actual is matched to a Jira Sub-task by keyword. Exactly one match with both accounting codes creates a balanced row in `accounting_journal`, using the Jira issue key as `budget_code`. Unmatched, ambiguous or incomplete mappings are reported.
6. The importer scans the Bluehost document directory over SSH. A file named `keyword_YYYYMMDD.ext` is linked to a journal row only if its keyword and transaction date identify exactly one entry. Multiple support files may link to the same journal entry.
7. Jira Sub-task budgets and journal actuals are aggregated to Stories and Epics. The reporting snapshot is stored in MySQL.
8. `chart_of_accounts.category` and journal debit/credit values produce a cumulative Balance Sheet and a current-calendar-year Income Statement.
9. Existing `processed/Steering_Committee.pptx` and `.html` files are moved to `processed/archive/Steering_Committee_YYYYMMDD.*`. A same-day archive copy is overwritten.
10. The script creates the PowerPoint dashboard and project reports, plus an HTML equivalent. The HTML landing page is the portfolio dashboard and provides project drill-through and return navigation.

11. Before the reports are built, `src/ollama_client.py` sends each initiative's data and `prompts/executive_summary_prompt.txt` to the local Ollama model. The three-paragraph result appears on its own slide and in the HTML project view.

## Reporting calculations

- Sub-task Budget is Jira `Annual Budget`; blank values are treated as zero.
- Sub-task Actuals are current-calendar-year net postings (Life Actuals and Life Revenue cover all postings to date) classified as `Cost of Sales Expense` or `Operating Expense` using `chart_of_accounts.category` and grouped by exact Sub-task key in `accounting_journal.budget_code`.
- Epic Budget and Actuals are sums of Sub-task values. Revenue is calculated separately.
- Asset balances use debit less credit. Liability, equity, retained earnings and revenue use credit less debit. Expense balances use debit less credit.
- The Balance Sheet includes cumulative postings through the report date. The Income Statement includes current-calendar-year postings from January 1 through the report date.
- Financial calculations are deterministic; generative AI is not used to calculate balances. A local model writes the narrative summaries only.

## Reporting tables

| Table | Purpose |
|---|---|
| `reporting_projects` | Current reporting row per Epic |
| `reporting_tasks` | Current reporting row per Sub-task, linked to Epic and Story |
| `reporting_financials` | Balance Sheet and Income Statement account lines |

The script creates these three tables if absent and replaces their current snapshot on each run.

## Error handling and assumptions

- Duplicate file names are hard errors. The duplicate is not re-imported.
- CSV validation or database errors roll back the file transaction, including its import-log row.
- A row with no unique Jira match or missing accounting codes remains in `actuals`, is not journaled, is reported, and causes a non-zero run result.
- Unmatched or ambiguous support documents cause a non-zero run result. Paths longer than 500 characters are reported but not linked.
- Reporting generation is attempted after import and support processing. Any reporting failure causes a non-zero exit.
- The current report date is the machine's local date. The Balance Sheet is cumulative through that date; the Income Statement is year-to-date.
- The existing database schema must include the columns used by the importer. Specifically, `import_log` is expected to include `import_id`, `file_name`, `file_sha256`, `source_folder` and `rows_imported`; `support` is expected to include `document_id`, `journal_id` and `file_path`.
- The importer expects the Jira issue type names `Epic`, `Story` and `Sub-task`, and the exact custom field display name `Annual Budget`.
