"""Run from the project directory with python shop.py --help."""
import argparse
import getpass
import os
import secrets
import sqlite3
from waitress import serve

from dotenv import load_dotenv
from werkzeug.security import generate_password_hash

from recovery import backup
import sender
import store
from dashboard import app_factory


def setup():
    path = store.ROOT / ".env"
    if path.exists():
        raise ValueError(".env already exists. Setup leaves it intact.")
    password = getpass.getpass("Choose a dashboard password (at least 12 characters): ")
    if len(password) < 12 or password != getpass.getpass("Repeat password: "):
        raise ValueError("Use at least 12 characters and enter the same password twice.")
    store.initialize(create=True)
    with path.open("x") as out:
        out.write(f"SESSION_SECRET={secrets.token_urlsafe(40)}\n")
        out.write(f"DASHBOARD_PASSWORD_HASH='{generate_password_hash(password)}'\n")
        out.write((store.ROOT / ".env.example").read_text())


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Hind Motor Store battery reminders")
    parser.add_argument("action", choices=["setup", "dashboard", "preview", "daily", "test-message", "backup", "daily-backup"])
    args = parser.parse_args()
    if args.action == "setup":
        setup()
        print("Password set. Start with python shop.py dashboard.")
        return
    load_dotenv(store.ROOT / ".env", interpolate=False)
    store.initialize()
    if args.action == "dashboard":
        if not all(os.getenv(key) for key in ("SESSION_SECRET", "DASHBOARD_PASSWORD_HASH")):
            raise ValueError("Run python shop.py setup first.")
        print("Open http://127.0.0.1:8765 on this laptop.", flush=True)
        serve(app_factory(), host="127.0.0.1", port=8765, threads=4,
              connection_limit=32, channel_timeout=30, max_request_body_size=1024*1024)
    elif args.action in ("backup", "daily-backup"):
        print(f"Verified backup saved to {backup(automatic=args.action == 'daily-backup')}")
    elif args.action == "test-message":
        allowed = os.getenv("TEST_PHONE", "").strip()
        if not allowed:
            raise ValueError("Set TEST_PHONE locally to your authorized test number first.")
        phone = store.phone_number(input("Confirm authorized recipient number: "))
        if phone != store.phone_number(allowed):
            raise ValueError("Number does not match TEST_PHONE.")
        sender.configured_sender()(phone, "TEST-ORDER-1")
        print("Meta accepted the test message.")
    else:
        live = args.action == "daily" and os.getenv("LIVE_SEND") == "yes"
        print(sender.run(sender.configured_sender() if live else None, list_due=args.action == "preview", report_errors=True))


if __name__ == "__main__":
    try:
        main()
    except sender.SenderBusy as err:
        print(err)
        raise SystemExit(75) from None
    except sender.RunHadFailures as err:
        raise SystemExit(str(err)) from None
    except (OSError, sqlite3.Error, ValueError, KeyError, IndexError, TypeError) as err:
        # Network exception strings can contain configuration details.
        if isinstance(err, ValueError):
            raise SystemExit(str(err)) from None
        raise SystemExit("Operation failed. Check local configuration and connectivity before retrying.") from None
