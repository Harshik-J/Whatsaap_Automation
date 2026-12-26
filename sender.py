"""Preview, reserve and submit four-month reminder cycles."""
import fcntl
import os
import re
from datetime import date, datetime

import requests

import store


class RunHadFailures(RuntimeError):
    """Run summary already recorded; the scheduler should report failure."""


class SenderBusy(RuntimeError):
    """A live run already owns the sender lock."""


class RecipientRejected(ValueError):
    """Meta explicitly rejected delivery to this recipient."""


class DeferredSend(ValueError):
    """Definite shared rejection. Leave this purchase eligible for the next run."""


def configured_sender():
    version, number, token, template, language = [
        os.getenv(key, "").strip() for key in
        ("GRAPH_VERSION", "PHONE_NUMBER_ID", "WHATSAPP_TOKEN", "TEMPLATE_NAME", "TEMPLATE_LANGUAGE")]
    if not (re.fullmatch(r"v[0-9]+\.[0-9]+", version) and re.fullmatch(r"[0-9]+", number)
            and token and template and language):
        raise ValueError("Complete the Meta settings in .env before live sending.")

    def submit(phone, order_id):
        payload = {"messaging_product": "whatsapp", "to": phone, "type": "template",
                   "template": {"name": template, "language": {"code": language},
                                "components": [{"type": "body", "parameters": [{"type": "text", "text": order_id}]}]}}
        response = requests.post(f"https://graph.facebook.com/{version}/{number}/messages",
                                 json=payload, headers={"Authorization": f"Bearer {token}"},
                                 timeout=(5, 15), allow_redirects=False)
        if 400 <= response.status_code < 500:
            try:
                body = response.json()
            except ValueError:
                body = None
            error = body.get("error") if isinstance(body, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            if code in (131026, 131056):
                raise RecipientRejected(f"Meta rejected this recipient (code {code}).")
            if response.status_code in (401, 403, 429) or code in (190, 130429, 132001, 132015, 132016):
                raise DeferredSend(f"Meta rejected the request (HTTP {response.status_code}). Check credentials, limits and template.")
        if not 200 <= response.status_code < 300:
            raise ValueError(f"Meta returned HTTP {response.status_code}.")
        message_id = response.json()["messages"][0]["id"]
        if not isinstance(message_id, str) or not message_id.startswith("wamid."):
            raise ValueError("Missing Meta message ID.")
        return message_id
    return submit


DUE_RANGE = """select id,order_id,phone,purchase,due from orders where queued=1 and due<=?"""
DUE_ORDERS = DUE_RANGE + " order by due,id"
NEXT_DUE = DUE_RANGE + " and (due,id) > (?,?) order by due,id limit 1"


def run(submit=None, *, list_due=True, report_errors=False):
    cutoff = store.today().isoformat()
    if submit is None:
        if list_due:
            with store.database() as db:
                rows = db.execute(DUE_ORDERS, (cutoff,)).fetchall()
            for row in rows:
                print(f"Due {row['due']} · mobile ending {row['phone'][-4:]}")
        return record_run("Preview")
    with (store.DATA / "sender.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if report_errors:
                raise SenderBusy("Another live sender is running.")
            return "Another sender is running."
        with store.database() as db:
            db.execute("update deliveries set state='failed',detail='Interrupted during send.' where state='reserved'")
        sent = 0
        deferred = rejected = unknown = 0
        last_defer_reason = ""
        cursor = ("", 0)
        while True:
            with store.database() as db:
                db.execute("begin immediate")
                row = db.execute(NEXT_DUE, (cutoff, *cursor)).fetchone()
                if row is None:
                    break
                cursor = row["due"], row["id"]
                key = row["id"], row["due"]
                db.execute("insert into deliveries(order_key,due,state,detail) values(?,?,'reserved','Sending')",key)
            # The committed reservation authorizes exactly one submission to the
            # selected number. An opt-out after this point applies to future claims.
            try:
                detail = submit(row["phone"], row["order_id"])
            except (DeferredSend, requests.ConnectTimeout) as err:
                deferred += 1
                last_defer_reason = str(err) if isinstance(err, DeferredSend) else "Connection timed out before sending."
                with store.database() as db:
                    db.execute("delete from deliveries where order_key=? and due=?", key)
            except RecipientRejected as err:
                rejected += 1
                with store.database() as db:
                    db.execute("update deliveries set state='failed',detail=?,retryable=1 where order_key=? and due=?",
                               (str(err), *key))
            except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
                unknown += 1
                detail = "Submission unconfirmed. Review this purchase before skipping its cycle."
                with store.database() as db:
                    db.execute("update deliveries set state='failed',detail=? where order_key=? and due=?", (detail,*key))
            else:
                day = store.today()
                with store.database() as db:
                    db.execute("update deliveries set state='sent',detail=?,sent_on=? where order_key=? and due=?",
                               (detail,day.isoformat(),*key))
                    db.execute("update orders set due=? where id=?",
                               (store.next_date(date.fromisoformat(row["purchase"]), day),row["id"]))
                sent += 1
        failures = ""
        if deferred or rejected or unknown:
            failures = f"{deferred} deferred, {rejected} recipient rejections, {unknown} unknown outcomes"
            if last_defer_reason:
                failures += f". Last deferral: {last_defer_reason}"
        summary = record_run("Live", sent=sent, failures=failures)
        if failures and report_errors:
            raise RunHadFailures(summary)
        return summary


def record_run(mode, *, sent=0, failures=""):
    with store.database() as db:
        db.execute("begin immediate")
        ready, review = queue_counts(db)
        summary = f"{ready} due · {review} need review"
        if mode == "Live":
            summary = f"{sent} accepted · {summary}"
        if failures:
            summary += f" · Run completed: {failures}"
        db.execute("insert or replace into runs values(?,?,?)",
                   (mode, datetime.now(store.IST).strftime("%d %b %Y %H:%M IST"), summary))
    return summary


def queue_counts(db):
    ready = db.execute("select count(*) from orders where queued=1 and due<=?",
                       (store.today().isoformat(),)).fetchone()[0]
    review = db.execute("""select count(*) from deliveries d indexed by delivery_state
        join orders o on o.id=d.order_key where d.state in ('failed','reserved')
        and o.archived=0 and d.due=o.due""").fetchone()[0]
    return ready, review
