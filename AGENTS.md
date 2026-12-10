# Repository instructions

Push repository changes to `main` only. Do not push to any other branch.

## Workflow follow-through

- After pushing a workflow or engine fix, check CI and the next relevant scheduled run on the pushed revision. Inspect the engine outcome and diagnostics even if GitHub reports success.
- When workflow checks uncover a failure, diagnose it, fix recoverable issues within the task scope, test, push to main, and verify the result without waiting for another prompt. Report any remaining external blocker or degraded behavior explicitly. Preserve execution safeguards.

## Daily candidate reporting

- The `Alpaca Daily Candidates` tab in [ChatGPT Portfolio](https://docs.google.com/spreadsheets/d/1H5tCmvZATxNHXZd2wgL_-bMmNy7TXSSM39oDfZGg6Xk/edit#gid=1840641992) tracks one row per New York session date and symbol that matched a swing setup. Rows include setups, unique signal counts, risk approvals, rejection reasons, and the latest planned entry range, stop, and target when a valid plan exists.
- The Dec 7, 2026 session was written and verified through the connected Google account. It contained eight symbols and 25 unique signals.
- Sync during the scanner run when at least one setup matches. Include matches that fail trade-plan checks or later entry gates. Update existing rows by session date and symbol.
- GitHub has `GOOGLE_SHEET_ID` and `GOOGLE_SA_JSON_BASE64` configured at repository scope. A live scan with a matching setup verifies that the service account can write to the spreadsheet.
