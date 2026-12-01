"""Claim state machine and the hash-chained RCM ledger."""

import json

import pytest

from app.rcm import ledger, lifecycle
from app.rcm.lifecycle import LifecycleError


def account(status="Ready to submit", denial="", account_id="ENC-1"):
    return {"Account_ID": account_id, "Encounter_ID": account_id, "Patient_ID": "P1", "Claim_Status": status, "Denial_Status": denial}


def test_happy_path_moves_one_step_at_a_time_and_is_ledgered():
    row = account()
    for event, expected in (("submitted", "Submitted"), ("ack_accepted", "Accepted"), ("remit_paid", "Paid")):
        row, entry = lifecycle.advance(row, event, actor="tester")
        assert row["Claim_Status"] == expected and entry["to_status"] == expected
    chain = ledger.events("ENC-1")
    assert [event["type"] for event in chain] == ["submitted", "ack_accepted", "remit_paid"]
    assert [event["seq"] for event in chain] == [1, 2, 3] and chain[0]["prev"] == ledger.GENESIS
    assert chain[1]["prev"] == chain[0]["hash"] and ledger.verify(chain)["ok"]


def test_skipping_a_step_is_refused_with_a_reason():
    with pytest.raises(LifecycleError, match="allowed only from Accepted"):
        lifecycle.advance(account("Ready to submit"), "remit_paid")
    with pytest.raises(LifecycleError):
        lifecycle.advance(account("Paid"), "submitted")
    assert ledger.events("ENC-1") == []  # nothing is written for a refused event


def test_denial_correction_and_appeal_paths():
    denied, _ = lifecycle.advance(account("Accepted"), "remit_partial")
    assert (denied["Claim_Status"], denied["Denial_Status"]) == ("Partially denied", "Open")
    corrected, _ = lifecycle.advance(denied, "corrected_claim")
    assert (corrected["Claim_Status"], corrected["Denial_Status"]) == ("Ready to submit", "Corrected claim sent")
    row = corrected
    for event in ("submitted", "ack_accepted", "remit_paid"):
        row, _ = lifecycle.advance(row, event)
    assert row["Denial_Status"] == "Resolved"

    appealed, _ = lifecycle.advance(account("Denied", "Open", "ENC-2"), "appeal_filed")
    assert appealed["Denial_Status"] == "Appeal filed"
    won, _ = lifecycle.advance(appealed, "appeal_overturned")
    assert (won["Claim_Status"], won["Denial_Status"]) == ("Accepted", "Overturned")
    paid, _ = lifecycle.advance(won, "remit_paid")
    assert paid["Denial_Status"] == "Overturned"
    with pytest.raises(LifecycleError):
        lifecycle.advance({**paid, "Claim_Status": "Denied"}, "written_off")  # an overturned denial cannot be written off

    lost, _ = lifecycle.advance(lifecycle.advance(account("Denied", "Open", "ENC-3"), "appeal_filed")[0], "appeal_upheld")
    closed, _ = lifecycle.advance(lost, "written_off")
    assert closed["Denial_Status"] == "Written off"


def test_prepared_event_is_written_only_after_the_caller_saves():
    row, spec = lifecycle.advance(account(), "submitted", record=False)
    assert row["Claim_Status"] == "Submitted" and ledger.events("ENC-1") == []
    lifecycle.write(row, spec)
    assert [event["type"] for event in ledger.events("ENC-1")] == ["submitted"]


def test_next_events_lists_what_the_account_allows():
    assert "submitted" in lifecycle.next_events(account()) and "remit_paid" not in lifecycle.next_events(account())
    assert set(lifecycle.next_events(account("Denied", "Open"))) >= {"corrected_claim", "appeal_filed", "written_off"}


def test_ledger_detects_edited_and_deleted_history():
    row = account()
    for event in ("submitted", "ack_accepted", "remit_paid"):
        row, _ = lifecycle.advance(row, event, payload={"amount": 100})
    path = ledger.ledger_path()
    lines = path.read_text(encoding="utf-8").splitlines()
    edited = json.loads(lines[1])
    edited["payload"]["amount"] = 1  # someone edits a posted amount
    path.write_text("\n".join([lines[0], json.dumps(edited), lines[2]]) + "\n", encoding="utf-8")
    report = ledger.verify()
    assert not report["ok"] and report["broken"][0]["seq"] == 2 and "changed" in report["broken"][0]["reason"]

    path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")  # someone deletes an event
    report = ledger.verify()
    assert not report["ok"] and "missing" in report["broken"][0]["reason"]


def test_money_events_do_not_change_status():
    row, entry = lifecycle.advance(account("Paid"), "patient_payment", payload={"amount": 25})
    assert row["Claim_Status"] == "Paid" and entry["from_status"] == entry["to_status"] == "Paid"
