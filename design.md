# WhatsApp Battery Reminder

## What the shop will use

A password-protected dashboard for an Ambala battery shop and a daily Python sender share one local SQLite database. A customer who agrees to reminders receives the shop’s approved distilled-water reminder every four calendar months. The dashboard and sender run independently, so closing the browser does not stop scheduled reminders.

**Initial setup.** Both the dashboard and the daily sender run on the owner’s Linux laptop. Open the dashboard in the laptop’s browser. It listens only on 127.0.0.1. See [the operating guide](README.md) for setup, the proposed English template and daily commands.

## Purchases and consent

Each battery has a unique purchase ID and its own four-month schedule. Several purchases can share one customer mobile. The dashboard shows ID, name, contact number, original purchase date, last accepted reminder, next reminder and status. Manual entry and CSV import share the same validation. Archiving preserves the ID and send history. Opting out disables reminders for every purchase on that mobile. Older forms and CSV imports cannot reverse an opt-out.

## Reminder dates and queue

Calculate each anniversary from the original purchase date in Asia/Kolkata. For an October 31 purchase, use the last day of February and June, then return to October 31. A late run sends one reminder per overdue purchase and advances to the first anniversary strictly after the send date. Skipping an uncertain cycle uses the same rule from the review date.

SQLite maintains a partial B-tree index on (due date, internal order ID) containing only eligible purchases. Inserts, imports, schedule changes, claims, archiving and consent changes update eligibility in the same database transaction. A mobile-number index limits consent updates to the affected customer's purchases. The live sender claims the earliest due purchase and stops when no due entry remains. Preview reads the due range without claiming it.

A durable claim and a single-sender lock prevent repeat submissions. A definite shared rejection leaves the purchase due for a later run. An uncertain result holds that purchase for review. The run advances through its ordered queue after each attempt. Each template submission includes that purchase’s unique ID. Separate preview and live summaries show outstanding work. Meta acceptance is recorded locally. The dashboard and timer operate independently.

## What the owner provides

- Choose the preferred daily run time for the laptop. The proposed Linux setup uses a persistent daily systemd timer, with catch-up after the laptop resumes operation.
- Configure a Meta business portfolio, WhatsApp Business Account and registered sending number. Choose the wording and language and obtain template approval. Keep the approved template name, language, phone number ID and access token in the laptop’s local configuration. The implementer must verify the supported Graph API version, permissions and template request against Meta’s current documentation before writing the integration. [Meta’s WhatsApp Cloud API collection](https://www.postman.com/meta/whatsapp-business-platform/collection/wlk6lh4/whatsapp-cloud-api)
- Set the dashboard password locally and provide an authorized recipient for a live test. Confirm the message text, sender and language on that handset before enabling the production schedule.

## Build, verify and operate

1. Implement SQLite storage and calendar rules. Test month ends, leap years, repeated mobiles and duplicate purchase IDs, opt-outs and several missed cycles using fictitious customers.
2. Build the dashboard and test sign-in, add, edit, delete and consent withdrawal. Confirm the server binds to loopback and the sender skips ineligible records.
3. Integrate the sender with a simulated Meta endpoint first. Test overlapping runs, explicit rejection, timeout and a crash after acceptance. Repeated runs must produce at most one submission per purchase per cycle. Verify dry-run leaves the reminder queue untouched.
4. Deliver exact installation, start, preview and scheduler commands with the implementation. Preview the queue, perform the authorized handset test, then enable the daily live run. Review failed reminders and the last run time from the dashboard.
5. Keep SQLite and its journal files in data/, backups in backups/, and secrets in .env. Use a consistent SQLite backup and test restoring with live sending disabled. Before resuming from an older backup, reconcile reminders sent since that backup to prevent repeat sends.

## Git and review

The GitHub repository is currently public. Publish only reviewed source, setup examples with placeholder values, and this guide. Keep customer information, exports, logs, backups and credentials local. Work on a side branch. Show the changed files and wait for the owner’s **approved** before any commit, push or merge. One contributor can build this version using this guide.
