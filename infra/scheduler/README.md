# Cloudflare scheduler (preferred)

Cloudflare Workers Cron + D1 is the preferred clock for scanner runs. GitHub Actions
remains the executor. The source is ready for deployment; **Cloudflare is not deployed
or activated by merging this code**. The checked-in Worker is disabled and targets a
secret-free dummy workflow. Native scans remain the temporary fallback until the
weekend probe passes and you explicitly set `SCHEDULER_AUTHORITY=external`.

Cloudflare removes dependence on GitHub's scheduled-event delivery. It does not
remove GitHub API outages or runner queues. The three-minute engine admission window
still applies: late work is skipped, never shifted to a newer slot.

## What you need to do

### 1. Create a free Cloudflare account and D1 ledger

Create and verify a [Cloudflare account](https://dash.cloudflare.com/sign-up), keeping
Workers on the Free plan. No domain or paid plan is needed. Use Node.js **24+** locally.
From a clean checkout of `main`:

```sh
cd infra/scheduler
npm ci
npm test
npm run check
npx wrangler login
npx wrangler d1 create alpaca-swing-clock
cp wrangler.jsonc wrangler.local.jsonc
```

The login opens your browser. In `wrangler.local.jsonc`, replace `database_id` with
the ID returned by `d1 create`. Leave `ENABLED` as `"false"` and `TARGET` as `"probe"`.
The local config, Wrangler state and local secrets are ignored by Git. Use
`--config wrangler.local.jsonc` for **every** command that changes Cloudflare.

Initialize the ledger, then deploy the disabled Worker:

```sh
npx wrangler d1 execute alpaca-swing-clock --remote --file schema.sql --config wrangler.local.jsonc
npx wrangler deploy --config wrangler.local.jsonc
```

Save the printed `https://alpaca-swing-clock.<your-subdomain>.workers.dev` URL.
If asked to activate a paid service, stop and check the account plan.

### 2. Install three Cloudflare secrets

Create a [fine-grained GitHub token](https://github.com/settings/personal-access-tokens/new)
for **only `ivssraviraj/alpaca-swing-trading`**, with **Actions: read and write** and an
expiration you will track. Metadata read is implicit. No Contents write or repository
administration permission is needed. Actions permission covers the whole repository;
it cannot be limited to a single workflow. Do not reuse the broad local `gh` token.

Generate two different random tokens in your password manager for monitoring and
receipts. Store all three using Wrangler's private input prompts:

```sh
npx wrangler secret put GITHUB_TOKEN --config wrangler.local.jsonc
npx wrangler secret put MONITOR_TOKEN --config wrangler.local.jsonc
npx wrangler secret put RECEIPT_TOKEN --config wrangler.local.jsonc
```

`GITHUB_TOKEN` is the new fine-grained token. Keep a copy of `RECEIPT_TOKEN` in your
password manager for step 4. Never store Alpaca, OpenAI or PostgreSQL secrets in
Cloudflare, and never paste token values into chat or source files.

### 3. Verify two consecutive weekend dummy slots

In `wrangler.local.jsonc`, set `TARGET` to `"probe"`, `ENABLED` to `"true"`, and
`ACTIVE_FROM` to a future UTC timestamp at least 20 minutes ahead. To print one:

```sh
node -p 'new Date(Date.now() + 20 * 60 * 1000).toISOString()'
npx wrangler deploy --config wrangler.local.jsonc
```

Cron changes can take up to 15 minutes to propagate. The Worker ticks every minute;
probe slots are at UTC minutes **01, 16, 31, 46**, including weekends. It dispatches
[Cloudflare Scheduler Probe](../../.github/workflows/cloudflare-probe.yml) on `main`.
That workflow does not check out the application, use broker secrets, or trade.

Privately set your shell's `WORKER_URL` and `MONITOR_TOKEN`, then inspect:

```sh
curl --fail --silent --show-error -H "Authorization: Bearer $MONITOR_TOKEN" "$WORKER_URL/status"
curl --fail --silent --show-error "$WORKER_URL/health"
```

For **two consecutive slots**, `/status` must show `PROBE_SUCCESS`, a run ID, creation
and job-start timestamps, and a `run_url`. Open each GitHub run: its `DUMMY_OK` log and
summary must contain the matching `scheduled_for` and run ID. These are
`workflow_dispatch` events from Cloudflare. A manual dummy run alone does not prove
that Cloudflare cron works. Review `slot_to_probe_seconds`; transport success alone
does not prove an engine can start inside its three-minute deadline.

Review Workers CPU/error metrics and D1 row metrics. Pause the Worker with
`ENABLED="false"` and redeploy after testing if cutover is not immediate; leaving probe
mode running requests 96 GitHub jobs/day. No live weekend test has been performed by
this source change.

### 4. Switch the scanner to observe only after the probe passes

First pause the Worker (`ENABLED="false"`, redeploy) and wait for queued/running Swing
Engine jobs to finish. Set `PAPER_ORDERS_ENABLED=false`. Check GitHub **Settings →
Environments → paper** (repository secrets can supply existing credentials):

| Kind | Name | Value / requirement |
|---|---|---|
| Secret | `APCA_API_KEY_ID`, `APCA_API_SECRET_KEY` | Existing Alpaca paper credentials |
| Secret | `DATABASE_URL` | Persistent PostgreSQL; required even for external observe, for durable slot claims |
| Secret | `SCHEDULER_RECEIPT_TOKEN` | Exactly the same value as Cloudflare `RECEIPT_TOKEN` |
| Variable | `SCHEDULER_RECEIPT_URL` | `https://<your-worker>.workers.dev/receipt` |
| Variable | `EXTERNAL_SCHEDULER_MODE` | `observe` |
| Variable | `PAPER_ORDERS_ENABLED` | `false` |
| Variable | `SCHEDULER_AUTHORITY` | `external` (set last, when ready to cut over) |

Repository inspection on 2026-11-29 found the Alpaca and PostgreSQL secret names
already present, but no scheduler variables or receipt secret. Repository variables
`PAPER_ORDERS_ENABLED` and `AI_ENABLED` were both `true`. Their values are not changed
by this code update: explicitly set the environment overrides above for observe-only
cutover. Existing secret names do not prove valid credentials or database connectivity.

Set `AI_ENABLED=false` for the first observation unless AI checks are already
validated. The dummy stage needs none of these broker/database credentials.

In the local Worker config set `TARGET="observe"`, a fresh future `ACTIVE_FROM`, and
`ENABLED="true"`; redeploy. Native scheduled scans now return
`NATIVE_SCHEDULE_DISABLED` before broker calls. The Saturday weekly report still uses
native GitHub cron; Cloudflare schedules scanner slots only. There is **no automatic
fallback to native** after cutover: rollback is explicit so delayed native events
cannot create competing scan work.

Disable the old native diagnostic workflows once comparison is finished to stop
unnecessary jobs (do not disable the Swing Engine or Cloudflare probe):

```sh
gh workflow disable scheduler-heartbeat.yml --repo ivssraviraj/alpaca-swing-trading
gh workflow disable scheduler-offset-probe.yml --repo ivssraviraj/alpaca-swing-trading
gh workflow disable scheduler-minimal-probe.yml --repo ivssraviraj/alpaca-swing-trading
```

### 5. Verify the first market-session run and monitoring

From the Dec 7, 2026 trade date, slots run every 15 minutes at **:03, :18, :33, :48**
from 8 p.m. ET on the evening preceding a NYSE trading day through its 8 p.m. close.
On NYSE half-days the daytime block ends at 5 p.m. ET. Starting Dec 9, the
external scheduler runs the regular-session scanner every five minutes, three
minutes after each candle boundary, with a two-minute engine admission window.
Extended-hours slots retain the 15-minute cadence and check held positions only. The engine checks
SIP or BOATS quotes and uses delayed historical bars for visibility when fresh
quotes are unavailable. Observe slots record exit signals. Paper execution slots
can submit an extended-hours sell limit for a bot-owned position with a fresh
quote after existing protection is confirmed canceled. Missing fresh quotes
leave protection in place. DST conversion and
session closes come from the exported exchange calendar.

For the first valid session slot, compare `/status`, the GitHub run's exact input,
its audit artifact's `schedule_receipt.json`, and the persistent PostgreSQL slot
claim. Confirm STARTED/COMPLETED receipts, actual engine status/scanned count, and
**zero submitted orders**. A zero scan may reflect a bot gate; inspect `engine_status`.
Weekend dummy success proves transport; market-session validation is still necessary.

Configure an independent uptime monitor to poll `/health` and notify you. It returns
503 if disabled, silent for three minutes, or recent expired slots show delivery,
workflow, engine, or GitHub status errors. `/status` requires the monitoring token.
**No uptime monitor or notification subscription is created by this change.**

## Guards and recovery

- The Worker supports `probe`, `observe`, and `paper-execute`. Scheduled paper execution requires the explicit Worker target `paper-execute`, external scheduler authority, the matching GitHub `EXTERNAL_SCHEDULER_MODE`, and all engine execution gates. Keep the paper target inactive until the bounded paper lifecycle test passes.
- D1 records expected slots and atomically reserves each attempt before dispatch.
  At most two attempts use the same original timestamp within three minutes.
- The engine's durable PostgreSQL claim is independent of mode, source, retry and
  run ID. It survives completion or crash: at most one admitted execution, not a
  guarantee of successful completion. Existing concurrency/locks prevent overlap.
- Admission and final pipeline-start checks reject expired slots. Queue, dependency
  installation or lock delays can exhaust the window. Never widen it just to hide
  poor delivery, or delete claims to replay old work.
- Recovery records missed expectations for the past 24 hours without replaying them.
  `/status` also reconstructs missing expectations if the clock stopped entirely.
- Offline tests cover duplicate delivery, uncertain-response retry, stale ticks,
  weekends, holidays, DST, early closes, callback monotonicity and monitoring errors.
  Runtime tests also exercise dispatch and redirect rejection inside Workers with
  the configured compatibility date; all outbound API calls are intercepted locally.
  Run the repository's Python scheduling tests as well before deployment.

## Free-plan budget and maintenance

The per-minute clock requests 1,440 ticks/day. Observe mode dispatches 508 session
slots in November 2026 and 1,816 in December with the Dec 7 expansion; probe mode dispatches 96/day. GitHub
Actions usage/quotas are separate from Cloudflare pricing.

Workers Free currently includes 100,000 requests/day and 10 ms CPU/invocation. D1
Free includes 5 million rows read/day, 100,000 rows written/day and 5 GB total storage.
These planned counts fit the request allowances; **deployed CPU and database metrics
still need verification**. Do not automatically upgrade the plan.

The checked-in calendar covers 2026-01-01 through **2027-12-31** and fails closed
outside that range. Regenerate/review it before expiry or an unscheduled closure,
using the repository's pinned Python dependencies, then commit and redeploy:

```sh
# From the repository root, with its Python 3.12 environment active:
python -m infra.scheduler.calendar_export
```

Update the export range when extending it. Rotate the GitHub token before expiration
and replace the receipt secret in both services together. Retain durable engine
claims; configure database backup and ledger retention for long-term operation.

## Stop / rollback

Set Worker `ENABLED="false"` and redeploy; already created GitHub jobs may finish.
Keep `SCHEDULER_AUTHORITY=external` while investigating. To deliberately restore
native scans, stop the Worker, wait for queued/running scans to settle, then set
`SCHEDULER_AUTHORITY=native`. Native cron is still best-effort and does not provide
the external per-slot admission guarantee. This setup does not enable paper orders.

Sources: [GitHub dispatch permissions and response](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event),
[Workers Free pricing](https://developers.cloudflare.com/workers/platform/pricing/),
[D1 Free pricing](https://developers.cloudflare.com/d1/platform/pricing/),
[cron propagation](https://developers.cloudflare.com/workers/configuration/cron-triggers/).
