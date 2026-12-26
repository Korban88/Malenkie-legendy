"""Private account review requests. An entry never authorizes a refund.

Seller commands on the bot host, using the same private event database:
    python -m bot.payment_support pending
    python -m bot.payment_support close TICKET
"""

import argparse
import os
import secrets
from pathlib import Path


def _ensure_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS payment_support (
        ticket TEXT PRIMARY KEY, recipient INTEGER NOT NULL, reason TEXT NOT NULL,
        created_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(recipient, reason))""")


def request_review(storage, recipient, reason):
    if storage is None:
        raise OSError("Payment inbox unavailable")
    if reason not in ("delivery", "refund") or type(recipient) is not int or recipient <= 0:
        raise ValueError("Invalid review request")
    # The operator must match the buyer against the order ledger. Never
    # trust an order number or payment details supplied in callback data.
    with storage.db() as db:
        _ensure_table(db)
        db.execute("""INSERT INTO payment_support(ticket,recipient,reason) VALUES (?,?,?)
                      ON CONFLICT(recipient,reason) DO NOTHING""",
                   (secrets.token_hex(6), recipient, reason))
        return db.execute("SELECT ticket FROM payment_support WHERE recipient=? AND reason=?",
                          (recipient, reason)).fetchone()[0]


def main():
    from .refund_inbox import RefundInbox

    parser = argparse.ArgumentParser(description="Проверка обращений по оплате и выдаче книг")
    commands = parser.add_subparsers(required=True, dest="action")
    commands.add_parser("pending", help="Открытые обращения и номера аккаунтов Telegram")
    close = commands.add_parser("close", help="Удалить обработанное обращение без операций с деньгами")
    close.add_argument("ticket")
    args = parser.parse_args()
    path = Path(os.getenv("LEGENDKIDS_REFUND_INBOX_PATH", ""))
    if not path.is_absolute() or not path.is_file():
        parser.error("Укажите путь к рабочей базе бота в LEGENDKIDS_REFUND_INBOX_PATH.")
    with RefundInbox(path).db() as db:
        _ensure_table(db)
        if args.action == "pending":
            print("UTC\tОбращение\tTelegram ID\tПричина")
            for row in db.execute("SELECT created_utc,ticket,recipient,reason FROM payment_support ORDER BY created_utc"):
                print(*row, sep="\t")
        elif not db.execute("DELETE FROM payment_support WHERE ticket=?", (args.ticket,)).rowcount:
            parser.error("Обращение не найдено.")


if __name__ == "__main__":
    main()
