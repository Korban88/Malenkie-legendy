"""Private receipt storage identity regression tests (real local SQLite)."""
import os
import sqlite3

import pytest

from bot.refund_inbox import RefundInbox


def payload():
    return dict(invoice_payload='lk1:3:'+'a'*32, external_user_id='101',
                currency='XTR', total_amount=10,
                telegram_payment_charge_id='synthetic-charge')


def test_normal_and_other_recipient(tmp_path):
    inbox = RefundInbox(tmp_path/'a'/'refund.sqlite')
    ticket = inbox.delivery_ticket('101')
    assert ticket is not None
    assert inbox.delivery_allowed('101', ticket=ticket)
    inbox.enqueue(payload())
    assert not inbox.delivery_allowed('101', ticket=ticket)
    assert inbox.delivery_allowed('102')


def test_replacement_at_same_path_blocks_fresh_authorization(tmp_path):
    inbox = RefundInbox(tmp_path/'a'/'refund.sqlite')
    inbox.enqueue(payload())
    assert not inbox.delivery_allowed('101')
    replacement = RefundInbox(tmp_path/'b'/'refund.sqlite')
    os.replace(replacement.path, inbox.path)
    assert inbox.delivery_ticket('101') is None
    assert not inbox.delivery_allowed('101')


def test_replacement_at_same_path_invalidates_inflight_ticket(tmp_path):
    inbox = RefundInbox(tmp_path/'a'/'refund.sqlite')
    ticket = inbox.delivery_ticket('101')
    assert ticket is not None
    replacement = RefundInbox(tmp_path/'b'/'refund.sqlite')
    os.replace(replacement.path, inbox.path)
    assert not inbox.delivery_allowed('101', ticket=ticket)


def test_replacement_cannot_accept_new_refund(tmp_path):
    inbox = RefundInbox(tmp_path/'a'/'refund.sqlite')
    replacement = RefundInbox(tmp_path/'b'/'refund.sqlite')
    os.replace(replacement.path, inbox.path)
    with pytest.raises(OSError):
        inbox.enqueue(payload())
    assert not inbox.delivery_allowed('101')


def test_existing_store_reopens_after_clean_restart(tmp_path):
    inbox = RefundInbox(tmp_path/'a'/'refund.sqlite')
    inbox.enqueue(payload())
    reopened = RefundInbox(inbox.path)
    assert not reopened.delivery_allowed('101')
    assert reopened.delivery_allowed('102')


def test_detected_replacement_remains_closed_after_original_restored(tmp_path):
    inbox = RefundInbox(tmp_path/'a'/'refund.sqlite')
    ticket = inbox.delivery_ticket('101')
    backup = inbox.path.with_suffix('.backup')
    os.replace(inbox.path, backup)
    replacement = RefundInbox(tmp_path/'b'/'refund.sqlite')
    os.replace(replacement.path, inbox.path)
    assert not inbox.delivery_allowed('101', ticket=ticket)
    os.replace(backup, inbox.path)
    assert not inbox.delivery_allowed('101')
    assert not inbox.delivery_allowed('102')
    assert RefundInbox(inbox.path).delivery_allowed('102')


def test_replacement_during_connect_detected(tmp_path, monkeypatch):
    inbox = RefundInbox(tmp_path/'a'/'refund.sqlite')
    inbox.enqueue(payload())
    replacement = RefundInbox(tmp_path/'b'/'refund.sqlite')
    connect = sqlite3.connect

    def swap_then_connect(*args, **kwargs):
        os.replace(replacement.path, inbox.path)
        return connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', swap_then_connect)
    assert not inbox.delivery_allowed('101')
