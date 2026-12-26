import csv
import hmac
import io
import os
import secrets
import sqlite3
from collections import deque
from threading import Lock
from time import monotonic
from datetime import date, datetime, timedelta

from flask import Flask, Response, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

import store
from sender import queue_counts

PAGE_SIZE = 50
FIELDS = ("order_id", "name", "phone", "purchase_date", "consent")


def app_factory():
    app = Flask(__name__)
    app.config.update(SECRET_KEY=os.environ["SESSION_SECRET"], MAX_CONTENT_LENGTH=1024*1024,
                      TRUSTED_HOSTS=["localhost", "127.0.0.1"], SESSION_COOKIE_SAMESITE="Strict",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=8))
    attempts = deque()
    attempt_lock = Lock()
    password_hash = os.environ["DASHBOARD_PASSWORD_HASH"]

    @app.before_request
    def guard():
        session.setdefault("csrf", secrets.token_urlsafe(32))
        if request.method == "POST" and not hmac.compare_digest(
                session["csrf"].encode(), request.form.get("csrf", "").encode()):
            abort(400)
        if request.endpoint not in ("login", "static") and not session.get("signed_in"):
            return redirect(url_for("login"))

    @app.after_request
    def private(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'none'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.errorhandler(sqlite3.OperationalError)
    def database_problem(err):
        code = getattr(err, "sqlite_errorcode", 0) & 255
        message = ("The database is busy. Refresh and try again." if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                   else "The database is unavailable. Check disk space and the local database before retrying.")
        app.logger.error("Database operation failed (%s)", getattr(err, "sqlite_errorname", "unknown"))
        return render_template("problem.html", message=message), 503

    @app.errorhandler(413)
    def large_upload(_):
        return render_template("problem.html", message="Upload too large. Split the CSV into smaller files under 1 MB."), 413

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            with attempt_lock:
                now = monotonic()
                while attempts and attempts[0] <= now - 60:
                    attempts.popleft()
                if len(attempts) >= 8:
                    return render_template("problem.html", message="Too many sign-in attempts. Try again in one minute."), 429
                attempts.append(now)
            if check_password_hash(password_hash, request.form.get("password", "")):
                with attempt_lock:
                    attempts.clear()
                session.clear()
                session.update(signed_in=True, csrf=secrets.token_urlsafe(32))
                session.permanent = True
                return redirect(url_for("home"))
            flash("Incorrect password.")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    def home():
        q = request.args.get("q", "").strip()
        conditions = ["o.archived=0"]
        params = []
        if q:
            digits = "".join(ch for ch in q if ch.isdigit())
            phone_search = digits if digits and all(ch in "+0123456789- ()" for ch in q) else q
            conditions.append("(instr(lower(o.name),lower(?)) or instr(o.phone,?) or instr(o.order_id,upper(?)))")
            params.extend((q, phone_search, q))
        cursor = request.args.get("cursor", "")
        backward = request.args.get("direction") == "back" and bool(cursor)
        if cursor:
            try:
                due, raw_id = cursor.split(":", 1)
                key = int(raw_id)
                if not 0 < key < 2**63:
                    raise ValueError()
                params.extend((date.fromisoformat(due).isoformat(), key))
            except ValueError:
                abort(400)
            conditions.append("(o.due,o.id) < (?,?)" if backward else "(o.due,o.id) > (?,?)")
        order = "o.due desc,o.id desc" if backward else "o.due,o.id"
        with store.database() as db:
            rows = db.execute(store.ORDER_QUERY + " where " + " and ".join(conditions)
                              + " order by " + order + " limit ?", (*params, PAGE_SIZE + 1)).fetchall()
            runs = db.execute("select * from runs order by mode").fetchall()
            counts = queue_counts(db)
        more = len(rows) > PAGE_SIZE
        rows = rows[:PAGE_SIZE]
        if backward:
            rows.reverse()
        def marker(row):
            return f"{row['due']}:{row['id']}"
        previous = marker(rows[0]) if rows and (more if backward else cursor) else None
        following = marker(rows[-1]) if rows and (cursor if backward else more) else None
        mode = "Live" if os.getenv("LIVE_SEND") == "yes" else "Preview"
        stamp = next((r["stamp"] for r in runs if r["mode"] == mode), "")
        try:
            last = datetime.strptime(stamp, "%d %b %Y %H:%M IST").replace(tzinfo=store.IST)
            stale = datetime.now(store.IST) - last > timedelta(hours=26)
        except ValueError:
            stale = True
        backup_folder = store.ROOT / "backups"
        recent_backup = any((backup_folder / f"daily-{store.today() - timedelta(days=days)}.sqlite3").is_file()
                            for days in (0, 1))
        return render_template("home.html", recent_backup=recent_backup, rows=rows, runs=runs, counts=counts, q=q,
                               today=store.today().isoformat(), previous=previous, following=following,
                               mode=mode, stale=stale, cursor=cursor)

    def current_order(db, cid):
        old = db.execute(store.ORDER_QUERY + " where o.id=? and o.archived=0", (cid,)).fetchone()
        if old is None:
            abort(404)
        if request.method == "POST" and (str(old["version"]) != request.form.get("version")
                or str(old["contact_version"]) != request.form.get("contact_version")):
            abort(409)
        return old

    @app.errorhandler(409)
    def conflict(_):
        return render_template("conflict.html"), 409

    @app.route("/add", methods=["GET", "POST"])
    @app.route("/edit/<int:cid>", methods=["GET", "POST"])
    def edit(cid=None):
        with store.database() as db:
            if request.method == "POST":
                db.execute("begin immediate")
            old = current_order(db,cid) if cid is not None else None
            if request.method == "POST":
                try:
                    if old is None:
                        store.insert_order(db,request.form)
                    else:
                        name, phone, purchase, consent = store.customer_values(request.form)
                        if consent and (not old["consent"] or phone != old["phone"]) and request.form.get("fresh") != "yes":
                            raise ValueError("Confirm fresh permission before enabling reminders.")
                        if phone != old["phone"]:
                            existing = db.execute("select consent from contacts where phone=?", (phone,)).fetchone()
                            if existing and consent and not existing["consent"]:
                                raise ValueError("This number has opted out. Move the purchase with consent off first.")
                        if purchase != old["purchase"] and db.execute(
                                "select 1 from deliveries where order_key=?", (cid,)).fetchone():
                            raise ValueError("The original purchase date is locked after its first reminder attempt.")
                        db.execute("insert or ignore into contacts(phone,consent) values(?,?)", (phone,consent))
                        db.execute("update contacts set consent=?,version=version+1 where phone=? and consent!=?",
                                   (consent,phone,consent))
                        due = old["due"]
                        if purchase != old["purchase"]:
                            due = store.next_date(date.fromisoformat(purchase))
                        db.execute("update orders set name=?,phone=?,purchase=?,due=?,version=version+1 where id=?",
                                   (name,phone,purchase,due,cid))
                except ValueError as err:
                    flash(str(err))
                else:
                    flash("Purchase saved.")
                    return redirect(url_for("home"))
            return render_template("edit.html", old=old, today=store.today().isoformat())

    @app.post("/delete/<int:cid>")
    def delete(cid):
        if request.form.get("confirm") != "yes":
            abort(400)
        with store.database() as db:
            db.execute("begin immediate")
            current_order(db,cid)
            db.execute("update orders set archived=1,version=version+1 where id=?", (cid,))
        flash("Purchase archived. Its ID and reminder history are retained.")
        return redirect(url_for("home"))

    @app.post("/retry/<int:cid>")
    def retry(cid):
        with store.database() as db:
            db.execute("begin immediate")
            order = current_order(db, cid)
            if not order["consent"] or order["due"] != request.form.get("due"):
                abort(409)
            released = db.execute("""delete from deliveries where order_key=? and due=?
                and state='failed' and retryable=1""", (cid, order["due"])).rowcount
            if not released:
                abort(409)
            db.execute("update orders set version=version+1 where id=?", (cid,))
        flash("Purchase queued for the next live run.")
        return redirect(url_for("home"))

    @app.post("/skip/<int:cid>")
    def skip(cid):
        with store.database() as db:
            db.execute("begin immediate")
            order = current_order(db,cid)
            due = request.form.get("due")
            changed = db.execute("""update deliveries set state='skipped' where order_key=?
                and due=? and state='failed'""", (cid, due)).rowcount
            if changed:
                db.execute("update orders set due=?,version=version+1 where id=? and due=?",
                           (store.next_date(date.fromisoformat(order["purchase"]),store.today()), cid, due))
        flash("Review complete. Next cycle scheduled." if changed else "Refresh to see the current status.")
        return redirect(url_for("home"))

    @app.get("/import/sample")
    def sample():
        return Response(",".join(FIELDS) + "\r\n", mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=customer-template.csv"})

    @app.route("/import", methods=["GET", "POST"])
    def bulk():
        if request.method == "POST":
            try:
                if request.form.get("water") != "yes" or "file" not in request.files:
                    raise ValueError("Select a CSV and confirm the battery type.")
                decoded = request.files["file"].read().decode("utf-8-sig")
                reader = csv.DictReader(io.StringIO(decoded, newline=""), strict=True)
                if sorted(reader.fieldnames or []) != sorted(FIELDS):
                    raise ValueError("Use the five column headings from the template.")
                count = 0
                withdrawals = 0
                with store.database() as db:
                    db.execute("begin immediate")
                    for row in reader:
                        if None in row or None in row.values():
                            raise ValueError(f"Line {reader.line_num}: check the column count.")
                        try:
                            withdrawals += store.insert_order(db, row, csv_import=True)
                        except ValueError as err:
                            raise ValueError(f"Line {reader.line_num}: {err}") from None
                        count += 1
                    if withdrawals and request.form.get("withdraw") != "yes":
                        raise ValueError(f"This would stop reminders for {withdrawals} existing mobile number(s). "
                                         "Review the no rows, select the file again and confirm withdrawals.")
                    if not count:
                        raise ValueError("The CSV has no customers.")
            except (UnicodeError, csv.Error):
                flash("Invalid CSV. Save as UTF-8 CSV and try again. No records added.")
            except ValueError as err:
                flash(f"{err} No records added.")
            else:
                flash(f"Imported {count} purchases.")
                return redirect(url_for("home"))
        return render_template("import.html")

    return app
