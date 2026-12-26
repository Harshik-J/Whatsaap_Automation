"""Local storage and customer validation shared by entry, import and sending."""
import calendar
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
IST = ZoneInfo("Asia/Kolkata")


def today():
    return datetime.now(IST).date()


def next_date(day, after=None):
    """First four-month purchase anniversary strictly after the cutoff."""
    after = after or day
    elapsed = (after.year - day.year) * 12 + after.month - day.month
    cycles = max(1, elapsed // 4)
    candidate = anniversary(day, cycles)
    if candidate <= after:
        candidate = anniversary(day, cycles + 1)
    return candidate.isoformat()


def anniversary(day, cycles):
    month = day.month + 4 * cycles
    year = day.year + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


@contextmanager
def database(create=False):
    DATA.mkdir(mode=0o700, exist_ok=True)
    mode = "rwc" if create else "rw"
    uri = (DATA / "shop.sqlite3").resolve().as_uri() + "?mode=" + mode
    db = sqlite3.connect(uri, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("pragma foreign_keys=on")
    try:
        with db:
            yield db
    finally:
        db.close()


def initialize(*, create=False):
    """Migrate the original customer-as-purchase schema in one SQLite transaction."""
    with database(create=create) as db:
        db.execute("begin immediate")
        version = db.execute("pragma user_version").fetchone()[0]
        if version == 4:
            return
        if version == 3:
            install_retry_flag(db)
            return
        if version == 2:
            install_schedule(db)
            return
        if version != 0:
            raise ValueError("Unsupported shop database version.")
        legacy = db.execute("select 1 from sqlite_master where name='customer'").fetchone()
        if not legacy and not create:
            raise ValueError("Missing shop schema. Restore a verified backup before continuing.")
        if legacy:
            # Use a separate reader while this transaction excludes writers.
            snapshot = DATA / f"before-orders-{datetime.now(IST):%Y%m%d-%H%M%S-%f}.sqlite3"
            with closing(sqlite3.connect(DATA / "shop.sqlite3")) as source, closing(sqlite3.connect(snapshot)) as dest:
                source.backup(dest)
        db.execute("""create table contacts(
            phone text primary key, consent integer not null, version integer not null default 1)""")
        db.execute("""create table orders(
            id integer primary key, order_id text unique not null, phone text not null references contacts,
            name text not null, purchase text not null, due text not null, archived integer default 0,
            version integer not null default 1)""")
        db.execute("""create table deliveries(
            order_key integer references orders, due text not null, state text not null, detail text not null,
            sent_on text, primary key(order_key,due))""")
        db.execute("create index order_schedule on orders(archived,due)")
        db.execute("create table runs(mode text primary key, stamp text, summary text)")
        if legacy:
            db.execute("insert into contacts(phone,consent) select phone,consent from customer")
            db.execute("""insert into orders(id,order_id,phone,name,purchase,due)
                select id,'LEGACY-' || id,phone,name,purchase,due from customer""")
            db.execute("""insert into deliveries(order_key,due,state,detail)
                select customer_id,due,state,detail from attempt""")
            db.execute("insert into runs select mode,stamp,summary from last_run")
            for table in ("attempt", "customer", "last_run"):
                db.execute(f"drop table {table}")
        install_schedule(db)


def install_schedule(db):
    # Existing failed/reserved cycles must keep their exact keys for review.
    for row in db.execute("""select o.id,o.purchase,o.due,
            (select max(sent_on) from deliveries where order_key=o.id) as sent_on,
            (select max(due) from deliveries where order_key=o.id) as last_cycle
            from orders o where not exists(select 1 from deliveries d
            where d.order_key=o.id and d.due=o.due)""").fetchall():
        bought = date.fromisoformat(row["purchase"])
        if row["sent_on"]:
            due = next_date(bought, date.fromisoformat(row["sent_on"]))
            # A later manually skipped cycle also determines the next due date.
            due = max(due, aligned_due(bought, date.fromisoformat(row["due"])))
        else:
            due = aligned_due(bought, date.fromisoformat(row["due"]))
        # A February-clamped legacy schedule can round back onto a cycle
        # already sent or skipped. Reusing that key would strand the order.
        if row["last_cycle"]:
            due = max(due, next_date(bought, date.fromisoformat(row["last_cycle"])))
        db.execute("update orders set due=? where id=?", (due, row["id"]))
    db.execute("alter table orders add column queued integer not null default 0")
    db.execute("create index ready_by_date on orders(due,id) where queued=1")
    db.execute("create index orders_by_phone on orders(phone)")
    db.execute("create index delivery_state on deliveries(state,order_key,due) where state in ('failed','reserved')")
    db.execute("create index reserved_delivery on deliveries(order_key) where state='reserved'")
    # Store the eligibility bit with the order. The partial index is the priority queue.
    refresh = """update orders set queued=(archived=0 and
        exists(select 1 from contacts where phone=orders.phone and consent=1) and
        not exists(select 1 from deliveries where order_key=orders.id and due=orders.due))"""
    db.execute(refresh)
    for name, event, target in (
            ("order_added","after insert on orders","id=new.id"),
            ("order_changed","after update of due,phone,archived on orders","id=new.id"),
            ("permission_changed","after update of consent on contacts","phone=new.phone"),
            ("attempt_claimed","after insert on deliveries","id=new.order_key"),
            ("claim_released","after delete on deliveries","id=old.order_key")):
        db.execute(f"create trigger {name} {event} begin {refresh} where {target}; end")
    install_retry_flag(db)


def install_retry_flag(db):
    db.execute("alter table deliveries add column retryable integer not null default 0")
    db.execute("pragma user_version=4")


def aligned_due(bought, old_due):
    """Latest purchase anniversary on or before the old schedule, or the first."""
    months = (old_due.year - bought.year) * 12 + old_due.month - bought.month
    cycles = max(1, months // 4)
    if cycles > 1 and anniversary(bought, cycles) > old_due:
        cycles -= 1
    return anniversary(bought, cycles).isoformat()


def local_phone(raw):
    digits = raw.strip()
    if not re.fullmatch(r"[6-9][0-9]{9}", digits):
        raise ValueError("Enter exactly 10 digits for an Indian mobile, starting with 6, 7, 8 or 9.")
    return "91" + digits


def order_identifier(raw):
    value = raw.strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9/_.-]{0,63}", value):
        raise ValueError("Enter the receipt or battery ID (1–64 letters, digits, /, _, . or -).")
    return value


def phone_number(raw):
    digits = re.sub(r"[\s()-]", "", raw).removeprefix("+")
    if re.fullmatch(r"[6-9][0-9]{9}", digits):
        digits = "91" + digits
    if not re.fullmatch(r"91[6-9][0-9]{9}", digits):
        raise ValueError("Enter a 10-digit Indian mobile number, optionally with +91.")
    return digits


def customer_values(row):
    name = row.get("name", "").strip()
    if not 1 <= len(name) <= 100:
        raise ValueError("Enter a name of 1 to 100 characters.")
    try:
        purchased = date.fromisoformat(row.get("purchase_date", ""))
    except ValueError:
        raise ValueError("Use YYYY-MM-DD for the purchase date.") from None
    if purchased > today():
        raise ValueError("Purchase date cannot be in the future.")
    consent = row.get("consent", "").strip().lower()
    if consent not in ("yes", "no", ""):
        raise ValueError("Use yes, no or an empty consent field.")
    return name, local_phone(row.get("phone", "")), purchased.isoformat(), int(consent == "yes")


def insert_order(db, row, *, csv_import=False):
    identifier = order_identifier(row.get("order_id", ""))
    name, phone, purchase, consent = customer_values(row)
    if identifier.startswith("LEGACY-"):
        raise ValueError("LEGACY- is reserved for migrated purchases.")
    if db.execute("select 1 from orders where order_id=?", (identifier,)).fetchone():
        raise ValueError(f"Purchase ID {identifier} already exists, including archived purchases.")
    # A new sale cannot grant fresh consent to a previously opted-out mobile.
    db.execute("insert or ignore into contacts(phone,consent) values(?,?)", (phone, consent))
    withdrawn = 0
    if not consent and (not csv_import or row["consent"].strip().lower() == "no"):
        withdrawn = db.execute("update contacts set consent=0,version=version+1 where phone=? and consent=1", (phone,)).rowcount
    db.execute("insert into orders(order_id,name,phone,purchase,due) values(?,?,?,?,?)",
               (identifier,name,phone,purchase,next_date(date.fromisoformat(purchase))))
    return withdrawn


ORDER_QUERY = """
select o.*, c.consent,c.version as contact_version,d.state,d.detail,d.retryable,
    (select max(sent_on) from deliveries where order_key=o.id and state='sent') as last_sent,
    exists(select 1 from deliveries where order_key=o.id and state='sent') as ever_sent
from orders o join contacts c on c.phone=o.phone
left join deliveries d on d.order_key=o.id and d.due=o.due
"""
