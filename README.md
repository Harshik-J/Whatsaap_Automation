# Hind Motor Store battery reminders

The dashboard and daily sender run on this Linux laptop. Customer records stay under `data/`. You can start entering customers before connecting WhatsApp.

## Open the dashboard

On the shop laptop, open **http://127.0.0.1:8765** and sign in with your dashboard password. The dashboard starts with your Linux user session. To restart it after a code update, run `systemctl --user restart hind-dashboard.service`.

For a fresh installation at ~/Projects/Whatsapp_Automation, use Python 3.11 or later on Linux. From the project directory run:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python shop.py setup
systemctl --user enable --now "$PWD/schedule/hind-dashboard.service"
```

Setup prompts for a local password once. Follow **Daily operation** below to enable the scheduler on a fresh installation.

## Enter purchases

Use **Add purchase** or download the blank template from **Import CSV**. Enter one battery per row. Use a stable receipt identifier or line ID such as INV-123-1 and INV-123-2 for two batteries on one invoice. Both can have the same mobile number. Each gets its own dashboard row and reminder schedule. IDs are case-insensitive and remain reserved after archiving.

CSV headings are `order_id,name,phone,purchase_date,consent`. Enter a 10-digit Indian mobile starting with 6–9 and a YYYY-MM-DD date. Enter yes only with permission. Blank preserves existing permission and leaves new numbers off. An explicit no withdraws permission across that mobile’s purchases. The import requests confirmation before applying withdrawals. An import cannot restore withdrawn consent. An invalid row or duplicate purchase ID cancels the batch. Use **Edit purchase** to restore consent after obtaining fresh permission. If another tab has changed the record, reopen it before saving.

On upgrade, stop the old dashboard and sender before launching the new version. The first launch preserves a snapshot of the original customer database in data/ and assigns existing records IDs such as LEGACY-1. Keep using those records for their original purchases. Legacy acceptances without timestamps display “Date unavailable.”

## Preview and test

```bash
.venv/bin/python shop.py preview
.venv/bin/python -m unittest -v
.venv/bin/python shop.py backup
```

Preview reports due customers with masked mobiles and records the run time. It never contacts Meta. Backup creates a consistent SQLite copy under `backups/`. For recovery, stop the timer, sender and dashboard. Set LIVE_SEND=no before restoring a database. Reconcile sends, archived orders and consent withdrawals since the backup before enabling live mode. An older backup alone cannot tell which later sends took place.

## Connect WhatsApp when ready

Proposed English template for the shop to review and submit to Meta:

> It’s time to check the water level in the battery for purchase {{1}}. If it needs topping up, please use distilled water and follow the instructions for your battery.
>
> Regards,  
> Team Hind Motor Store

Submit a template with one positional body variable, {{1}}, for the purchase ID. Use INV-123-1 as a sample value. The handset test uses TEST-ORDER-1. In the local `.env`, set GRAPH_VERSION to the supported version shown for your Meta app, PHONE_NUMBER_ID to the registered sender ID, WHATSAPP_TOKEN to the messaging access token, and TEMPLATE_NAME and TEMPLATE_LANGUAGE to the exact approved values. Keep the sender in preview while setting these up. The API uses the approved template stored by Meta. [Meta message endpoint](https://developers.facebook.com/documentation/business-messaging/whatsapp/reference/whatsapp-business-phone-number/message-api) · [Meta template request](https://www.postman.com/meta/whatsapp-business-platform/request/o65u5m5/send-message-template-text)

For a **real handset test**, set TEST_PHONE locally to the number the owner authorizes and run `.venv/bin/python shop.py test-message`. It asks you to re-enter the number, sends immediately and does not process customers. If the result is unclear, inspect the handset before repeating. Once the wording and sender are confirmed, set LIVE_SEND=yes to enable live **daily** runs. The **preview** command always stays a preview.

## Daily operation

The supplied user timer runs at **10:00 AM India time** by default. To choose another time, edit OnCalendar in the timer before enabling it. From the project folder run:

```bash
systemctl --user link "$PWD/schedule/hind-reminders.service" "$PWD/schedule/hind-reminders.timer"
systemctl --user daemon-reload
systemctl --user enable --now hind-reminders.timer
systemctl --user list-timers hind-reminders.timer
```

Check immediately with `.venv/bin/python shop.py daily`. It previews unless LIVE_SEND=yes. Keep the laptop signed in for the user timer. A missed run catches up when the timer is active again. To pause scheduled reminders, run `systemctl --user disable --now hind-reminders.timer`. The dashboard shows preview and live runs separately. The daily check reads an indexed queue in due-date order. A late send catches up once per overdue purchase and keeps its original four-month dates. For a scheduler problem, inspect `systemctl --user status hind-reminders.service`.

A failed or interrupted submission is held for review. Check the handset or Meta records if available. **Skip failed cycle** advances to the first purchase anniversary after review (in four-month increments). This system tracks Meta acceptance, not delivery. See [design.md](design.md) for the scheduling and consent rules.

## Backups and operational review

The laptop has a separate daily backup timer at 09:55 IST. It keeps seven verified daily snapshots in `backups/`. Manual backups are retained separately. On a fresh installation, run the following from the project directory:

```bash
systemctl --user link "$PWD/schedule/hind-backup.service"
systemctl --user enable --now "$PWD/schedule/hind-backup.timer"
systemctl --user start hind-backup.service
```

Restart the dashboard after changing its environment settings. The daily sender reads its environment when it starts. See the [engineering review and restore procedure](engineering-review.md) for verified controls, outstanding risks and recovery steps.

## When a reminder fails

| Dashboard result | What the shop should do |
| --- | --- |
| Recipient rejected | Check the mobile number and permission. For a recipient rate limit, wait. After correction, choose **Queue retry** to schedule one attempt on the next live run. Other purchases continue. |
| Outcome unknown | The customer may have received it. Check available records or ask the customer if appropriate. Leave it held during investigation. Choose **Skip failed cycle** to resume at the next purchase anniversary. This cycle has no retry action. |
| Purchase deferred, still due | For a definite account, template, rate-limit or connection-before-send failure, correct the reported issue or wait for the limit to clear. The next live run picks up queued purchases. |
| Submission in progress | The live sender has already claimed this cycle. A saved opt-out stops future claims immediately. The already-authorized message can still arrive. If the process dies, the next live run converts the claim to an unknown outcome. |

Each failed submission is recorded independently. The sender continues to the next eligible purchase, including another battery on the same mobile. Deferred purchases are attempted at most once per run. The scheduled job reports failures after processing the queue. Preview shows the queue without blocking a live sender. If a scheduled live run overlaps another live run, systemd retries the busy exit after two minutes, limited to three starts within twenty minutes. After changing unit files, reload the user service manager.
