"""NuuCare RCM: the revenue-cycle domain service.

Everything here is pure domain logic or a persistence port: no Streamlit, no HTTP client. The Streamlit
screens, the FastAPI routes (``/rcm/*``) and the tests all call the same functions.

    engine      eligibility & benefits (271), expected adjudication, COB, patient accounts, aging
    bundling    CMS 2026 bundling: NCCI, global surgery, lab panels, OPPS packaging, 3-day window, TEAM, case rates
    pricing     smart bundled billing: item vs package price, lowest compliant option, payer evidence, GFE
    gateway     payer connectivity port (270/271, 278, 837 -> 277CA, 835); simulated payer for the demo
    lifecycle   the claim state machine: which status changes are allowed, by which event
    ledger      append-only, hash-chained claim event ledger (BILLING.RCM_EVENTS; JSONL in local mode)
    scrubber    pre-submission claim edits with stable IDs; errors block submission
    risk        explainable denial-risk score, learned from remittance history
    x12         277CA and 835 documents: build (simulated payer) and parse (what posting reads)
    remit       ERA posting from a parsed 835, with payment-variance (underpayment) detection
    carc        CARC/RARC catalog, root causes, appeal windows, timely filing
    denials     corrected claims, appeals and write-offs
    appeals     AI appeal-letter agent: drafts only from a fact sheet, then a guard checks every fact
    analytics   HFMA MAP Key KPIs and denial analytics
    worklist    one prioritized work queue across rejections, holds, denials, underpayments and A/R

Policy lives in rule packs (rcm_policy, claim_edits, bundling, rcm_denials, billing_packages), never in code.
"""
