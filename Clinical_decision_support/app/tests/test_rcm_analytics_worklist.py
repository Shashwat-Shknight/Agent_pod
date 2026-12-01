"""HFMA first-pass KPIs from the ledger, denial analytics and the prioritized work queue."""

from datetime import date

from app.rcm import analytics, ledger, lifecycle, worklist

TODAY = date(2026, 12, 1)


def account(account_id, status="Ready to submit", **extra):
    return {"Account_ID": account_id, "Encounter_ID": account_id, "Patient_ID": "P-" + account_id, "Patient_Name": account_id.title(),
            "Payer": "Athena Health Insurance", "Plan_Type": "PPO", "Service_Date": "2026-11-20", "Claim_Status": status, **extra}


def walk(row, steps):
    for event, payload in steps:
        row, _ = lifecycle.advance(row, event, payload=payload)
    return row


REMIT_DENIED = {"payer": "Athena Health Insurance", "charge": 2423.0, "denied": 2100.0, "denial_codes": ["CO-50"],
                "lines": [{"code": "93306", "charge": 2100.0, "denied": 2100.0, "carc": ["CO-50"]},
                          {"code": "99213", "charge": 323.0, "denied": 0.0, "carc": ["CO-45"]}]}
REMIT_PAID = {"payer": "Athena Health Insurance", "charge": 436.0, "denied": 0.0, "paid": 210.0,
              "lines": [{"code": "99213", "charge": 323.0, "denied": 0.0, "carc": ["CO-45"]}]}


def build():
    a = walk(account("alpha"), [("scrubbed", {"clean": True}), ("submitted", {"service_date": "2026-11-20"}), ("ack_accepted", {}),
                                ("remit_paid", REMIT_PAID)])
    b = walk(account("bravo"), [("scrubbed", {"clean": False, "findings": [{"edit": "NEC-001", "severity": "error"}]}),
                                ("scrub_override", {"reason": "ABN"}), ("submitted", {}), ("ack_accepted", {}),
                                ("remit_partial", REMIT_DENIED)])
    c = walk(account("charlie"), [("scrubbed", {"clean": True}), ("submitted", {}), ("ack_rejected", {"problems": ["payer"]})])
    d = walk(account("delta"), [("submitted", {}), ("ack_accepted", {}), ("remit_paid", REMIT_PAID),
                                ("underpayment_found", {"underpaid": 21.51, "lines": [{"code": "99213", "variance": -21.51}]})])
    accounts = [{**a, "Payer_Expected_Payment": 210.0}, {**b, "Denied_Amount": 2100.0, "Denial_Reasons": "CO-50",
                                                         "Insurance_Adjudication_Date": "2026-11-28"},
                {**c, "Payer_Expected_Payment": 300.0}, {**d, "Insurance_Adjudication_Date": "2026-11-28"}]
    return accounts, ledger.events()


def test_first_pass_kpis_are_exact_from_the_ledger():
    _, events = build()
    passes = analytics.first_pass(events)
    assert passes["Clean claim rate %"] == 66.7  # alpha and charlie scrubbed clean; bravo was released by override
    assert passes["First-pass acceptance %"] == 75.0  # charlie rejected at the 277CA
    assert passes["Initial denial rate % (claims)"] == round(100 / 3, 1)
    assert passes["Charge lag (days)"] is not None


def test_denial_analytics_by_root_cause():
    accounts, events = build()
    rows = analytics.denial_lines(events, accounts)
    assert [(row["cpt"], row["carc"], row["root_cause"]) for row in rows] == [("93306", "CO-50", "Medical necessity")]
    causes = analytics.breakdown(rows, "root_cause")
    assert causes[0]["amount"] == 2100.0 and causes[0]["preventable"] and causes[0]["share %"] == 100.0
    metrics = analytics.kpis(accounts, events, today=TODAY)
    assert metrics["Underpayments found $"] == 21.51 and metrics["Preventable denials % ($)"] == 100.0


def test_work_queue_ranks_by_recovery_and_urgency():
    accounts, events = build()
    items = worklist.build(accounts, events, today=TODAY)
    kinds = {item["type"]: item for item in items}
    assert set(kinds) == {"Denial", "Clearinghouse rejection", "Underpayment"}
    denial = kinds["Denial"]
    assert denial["root_cause"] == "Medical necessity" and denial["deadline"] == "2027-05-27"  # 180-day commercial window
    assert denial["owner"] == "Coding & CDI" and 0 < denial["p_recover"] < 1
    assert items[0]["type"] == "Denial"  # the largest expected recovery comes first
    assert worklist.summary(items)["items"] == 3


def test_overturn_odds_learn_from_appeal_outcomes():
    prior = worklist.overturn_odds([])["Medical necessity"]
    for name in ("x1", "x2", "x3", "x4"):
        walk(account(name, "Accepted"), [("remit_denied", {"denial_codes": ["CO-50"]}), ("appeal_filed", {}), ("appeal_overturned", {})])
    learned = worklist.overturn_odds(ledger.events())["Medical necessity"]
    assert learned > prior
