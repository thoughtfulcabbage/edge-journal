# Edge Journal

A private, local trading journal for reviewing day trades. Runs on Python 3.11+ with **no third-party dependencies**. The browser interface uses local assets only.

## Start on Windows

Double-click `Start-Edge-Journal.cmd`. It starts the app and opens http://127.0.0.1:8765. Running it again opens the existing instance. The server continues running after you close the browser.

Alternatively, run `python journal.py` and open the URL. Press Ctrl+C in that terminal to stop. Use `--port 8766` to choose another port. The app only binds to `127.0.0.1`; it is not a hosted website.

## Features

- Execution-based, flat-to-flat trade grouping; long/short trades, scaling and position reversals.
- Cumulative net P&L, win rate, profit factor, expectancy, maximum drawdown, and R multiples.
- Search, account/date filters, strategy and symbol breakdowns, entry-hour analysis.
- Trade reviews with strategy, tags, initial dollar risk, notes and execution details.
- Trading calendar and persistent daily reviews.
- Preview-first CSV import, duplicate detection, batch removal, manual round trips.
- Full JSON backup and merge restore; execution CSV export.
- Local SQLite persistence; database and imports excluded from Git.

## thinkorswim / Schwab

Import a CSV Account Statement containing **Account Trade History**. Stocks and ETFs are supported. If Cash Balance is present, commissions and miscellaneous fees are matched to each execution by symbol, side, quantity, price and timestamp. A unique match within two seconds is accepted when statement sections use slightly different timestamps. Unmatched fees block the import instead of being silently discarded.

The initial importer was verified with a user-provided, three-day statement containing 810 executions. The private source file and database are not part of this repository. Synthetic tests cover the same formats and edge cases.

When a `TO CLOSE` execution exceeds known inventory, the symbol is marked **Missing history** and excluded from P&L. Import the earlier opening executions to resolve it. This check deliberately excludes the whole account/symbol/multiplier history until complete; it does not invent a starting cost basis. Positions predating the file without a position-effect column cannot be detected reliably.

## DAS Trader

Export the Trades window to CSV where supported by your DAS version. The importer recognizes `Time`, `Symbol`/`Symb`, `Side`/`B/S`, `Qty`/`Shares`, and `Price`. Include `Date` or choose a trading date for exports containing times only. Fee aliases include Fees, Commission and Commissions. Use the generic template if your columns differ. Direct DAS log watching and automatic broker synchronization are not implemented; this adapter still needs validation with your own DAS export.

## Generic CSV

Download the example from Import & data or use `static/template.csv`. One row per execution:

```csv
account,symbol,time,side,qty,price,fees,multiplier,pos_effect
Main,XYZ,2026-01-05 09:35:00,BUY,100,10,0.50,1,TO OPEN
Main,XYZ,2026-01-05 09:40:00,SELL,100,11,0.50,1,TO CLOSE
```

Quantity and fees must be nonnegative (quantity strictly positive). Prices can be zero. Use BUY/SELL or supported broker abbreviations. `pos_effect` is optional. Use unique contract symbols and an explicit multiplier for derivatives; automatic broker-specific options/futures parsing is not included. All accounts are assumed USD.

### Duplicate and ordering rules

Canonical execution values plus the occurrence count of identical rows produce a stable ID. Reimporting the same complete export for the same account is idempotent, including identical fills within a file. For reliable overlap handling, export complete trading days, keep account names consistent, and use one source per account. Mixing DAS/TOS or importing partial overlapping sets of identical fills can produce duplicates or omissions. Review import previews and batch counts. Executions at equal timestamps preserve file order; separate imports with simultaneous fills may need reconciliation.

### Calculation rules

Closed trade net P&L is signed execution cash flow minus fees. A reversal splits quantity and fees proportionally between the old and new position. Average entry and exit are quantity weighted. Open trades and known incomplete histories are excluded from all closed-trade statistics. The calendar and date filters use exit date, or entry date for open positions. No timezone conversion is applied. All timestamps are as exported, which may differ from your computer's timezone. Exact execution-price calculations can differ by cents from broker per-fill cash rounding. This is a performance journal, not a tax-lot accounting engine.

## Backup and privacy

Data is stored in `data/journal.sqlite3`. Use **Import & data  Full JSON backup** regularly. Restore merges absent IDs and preserves existing records, including existing notes. To recover an exact prior snapshot, stop the server, move the current database somewhere safe, restart with a fresh database, then restore your backup. CSV export does not contain journal notes.

The database is local and unencrypted. There is no account login, telemetry, broker connection, or remote market-data request. Other software/users with access to this computer may access it. Keep the server bound to localhost. Host validation and a per-process token protect mutation endpoints against cross-site requests. Do not deploy this server to the public internet.

To use another database location, set the `EDGE_DB` environment variable before starting the server. Do not commit real exports, databases, or backups to GitHub, even to a private repository.

## Development

```sh
python -m unittest discover -s tests -v
node --check static/app.js
```

Python's standard-library HTTP server serves the app. Tests use temporary databases and synthetic fixtures; no personal trade data is required.

## Scope

This first version covers the core journal and analytics workflow. It does not include market chart replay, screenshots, live prices, automatic broker sync, tax reporting, or Tradervue's full feature set. Edit erroneous executions by removing their import batch and reimporting corrected data; reviews can be edited directly.
