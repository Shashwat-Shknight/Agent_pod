"""Smart bundled billing: item-by-item versus package pricing, and the lowest compliant price.

For one encounter's claim lines (priced from the 2026 charge sheet and already through the CMS bundling
rules), the advisor builds every pricing path the hospital may lawfully use:

  * Itemized - each service at its contracted rate (insured) or its discounted cash price (self-pay).
  * Hospital package (self-pay) - one published price for a defined set of services; services outside the
    package keep their own price, and non-overlapping packages may combine (the cheapest mix is searched).
  * Payer package rate (in network) - when the payer contract prices the package, that rate is the only
    compliant way to bill those services; billing them one by one would unbundle the contract.
  * Patient election (commercial only) - an insured patient may pay a package price in full and ask that the
    plan not be billed (45 CFR 164.522(a)(1)(vi)); offered only when it saves the patient money.

Every path is adjudicated by the same engine as the claim (copay, deductible, coinsurance, out-of-pocket
cap, coordination of benefits), checked against the compliance rules of the ``billing_packages`` pack and
backed by payer evidence: the 271 eligibility answer, the patient's prior claims, and what this payer really
allowed on past 835s. The recommendation is the compliant path with the lowest patient price that needs no
patient election (ties: higher hospital revenue).
"""

from __future__ import annotations

import re
from datetime import date, datetime
from itertools import combinations
from statistics import median
from typing import Any, Callable

from app.rcm import engine as rcm
from app.rules import packs

MAX_COMBINATION = 3  # packages per encounter considered together (keeps the search tiny and the bill readable)


def pack() -> dict[str, Any]:
    return packs.load_pack("billing_packages")


def packages() -> dict[str, dict[str, Any]]:
    return {key: value for key, value in (pack().get("packages") or {}).items() if not key.startswith("_")}


def payer_rates(payer: str) -> dict[str, dict[str, Any]]:
    """Package rates in this payer's contract, keyed by package id."""
    name = str(payer or "").lower()
    rates = (pack().get("payer_package_rates") or {}).get("rates") or []
    return {entry["package"]: entry for entry in rates if entry.get("payer_match") and entry["payer_match"] in name}


def rule(rule_id: str) -> dict[str, str]:
    return {"id": rule_id, **((pack().get("rules") or {}).get(rule_id) or {})}


def _code(value: Any) -> str:
    return str(value or "").strip().upper()


def _day(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return rcm.parse_date(value)


def _check(rule_id: str, ok: bool, detail: str = "") -> dict[str, Any]:
    meta = rule(rule_id)
    return {"rule": rule_id, "title": meta.get("title", rule_id), "ok": bool(ok), "detail": detail or meta.get("text", ""),
            "citation": meta.get("citation", "")}


def _money(value: float) -> str:
    return f"${value:,.2f}"


# ------------------------------------------------------------------ packages
def package_codes(spec: dict[str, Any]) -> set[str]:
    codes = {_code(code) for code in spec.get("included") or []}
    for group in spec.get("required") or []:
        codes |= {_code(code) for code in group.get("any") or []}
    return codes


def payer_policy(payer_class: str) -> dict[str, Any]:
    return (pack().get("payer_classes") or {}).get(payer_class) or {"packages": "never", "text": "No package policy for this payer class.",
                                                                    "citation": ""}


def evaluate_package(package_id: str, spec: dict[str, Any], lines: list[dict[str, Any]], *, setting: str, service_date: date,
                     age: int | None = None, package_history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Does the package fit these lines clinically? Which lines it would cover, and why not when it does not."""
    present: dict[str, list[int]] = {}
    for index, line in enumerate(lines):
        present.setdefault(_code(line.get("code")), []).append(index)
    matched, missing, required_lines = {}, [], []
    for group in spec.get("required") or []:
        hit = next((code for code in (_code(item) for item in group.get("any") or []) if code in present), None)
        if hit:
            matched[group["label"]] = hit
            required_lines += present[hit]
        else:
            missing.append(group["label"])
    optional_lines = sorted({index for code in package_codes(spec) for index in present.get(code, [])} - set(required_lines))
    checks = [_check("PRC-001", not missing,
                     ("Performed: " + ", ".join(f"{label} {code}" for label, code in matched.items())) if not missing
                     else "Not performed: " + ", ".join(missing))]
    settings = [str(item).upper() for item in spec.get("setting") or ["OPD"]]
    checks.append(_check("PRC-002", setting.upper() in settings,
                         f"Package is for {'/'.join(settings)}; this encounter is {setting.upper()}."))
    if spec.get("age"):
        low, high = spec["age"]
        ok = age is None or low <= int(age) <= high
        checks.append(_check("PRC-003", ok, f"Ages {low}-{high}; patient is {age}." if age is not None
                             else f"Ages {low}-{high}; age not on file, so the visit code's age band applies."))
    window = int(spec.get("frequency_days") or 0)
    if window:
        prior = [item for item in package_history or [] if item.get("package") == package_id and _day(item.get("date"))
                 and 0 <= (service_date - _day(item.get("date"))).days < window]
        last = max((_day(item["date"]) for item in prior), default=None)
        checks.append(_check("PRC-004", not prior, f"Once per {window} days; last sold {last:%d %b %Y}." if last
                             else f"Once per {window} days; not sold to this patient in that window."))
    valid = spec.get("valid") or []
    if len(valid) == 2:
        start, end = _day(valid[0]), _day(valid[1])
        ok = bool(start and end and start <= service_date <= end)
        checks.append(_check("PRC-005", ok, f"Published price valid {start:%d %b %Y} to {end:%d %b %Y}." if start and end
                             else "Price validity dates missing."))
    return {
        "id": package_id, "name": spec.get("name", package_id), "category": spec.get("category", ""), "price": float(spec.get("price") or 0),
        "shoppable": bool(spec.get("shoppable")), "patient_text": spec.get("patient_text", ""), "basis": spec.get("basis", ""),
        "applicable": all(check["ok"] for check in checks), "checks": checks, "matched": matched, "missing": missing,
        "required_lines": sorted(set(required_lines)), "optional_lines": optional_lines,
        "covered_codes": sorted({_code(lines[index].get("code")) for index in set(required_lines) | set(optional_lines)}),
        "near": bool(matched) or bool(optional_lines),
    }


def _assign(subset: list[dict[str, Any]]) -> dict[int, str] | None:
    """Which package owns each line in a combination; None when two packages need the same line."""
    owner: dict[int, str] = {}
    for item in subset:
        for index in item["required_lines"]:
            if index in owner:
                return None
            owner[index] = item["id"]
    for item in subset:
        for index in item["optional_lines"]:
            owner.setdefault(index, item["id"])
    return owner


def _spread(amount: float, indexes: list[int], lines: list[dict[str, Any]]) -> dict[int, float]:
    """Allocate a package amount across its lines in proportion to charge (the largest line takes the rounding)."""
    payable = [index for index in indexes if not lines[index].get("bundled") and rcm._number(lines[index].get("charge")) > 0]
    shares = {index: 0.0 for index in indexes}  # bundled or zero-charge lines sit inside the package at $0
    if not payable:
        return shares
    total = sum(rcm._number(lines[index].get("charge")) for index in payable)
    for index in payable:
        shares[index] = rcm.money(amount * rcm._number(lines[index].get("charge")) / total)
    difference = rcm.money(amount - sum(shares[index] for index in payable))
    if abs(difference) >= 0.005:
        top = max(payable, key=lambda index: rcm._number(lines[index].get("charge")))
        shares[top] = rcm.money(shares[top] + difference)
    return shares


# ------------------------------------------------------------------ adjudication of a path
def self_pay_benefits(service_date: date) -> dict[str, Any]:
    """Benefits for a patient paying out of pocket (discounted cash price, no plan)."""
    return rcm.plan_benefits(None, service_date)


def _adjudicate(lines: list[dict[str, Any]], benefits: dict[str, Any], overrides: dict[int, float], owners: dict[int, str], *,
                secondary: dict[str, Any] | None = None, primary_dx: str = "") -> dict[str, Any]:
    claim = []
    for index, line in enumerate(lines):
        claim.append(rcm.ClaimLine(
            _code(line.get("code")), str(line.get("description") or ""), rcm._number(line.get("charge")), tuple(line.get("dx") or ()),
            bool(line.get("auth_required")), str(line.get("auth_number") or ""), rcm._number(line.get("units"), 1.0) or 1.0,
            str(line.get("bundled") or ""), overrides.get(index, line.get("allowed_override")), package=owners.get(index, "")))
    result = rcm.adjudicate(claim, benefits, primary_dx=primary_dx)
    return rcm.coordinate_benefits(result, secondary) if secondary else result


def _option(kind: str, option_id: str, label: str, lines: list[dict[str, Any]], benefits: dict[str, Any], *,
            subset: list[dict[str, Any]] | None = None, rates: dict[str, float] | None = None, owners: dict[int, str] | None = None,
            secondary: dict[str, Any] | None = None, primary_dx: str = "") -> dict[str, Any]:
    subset = subset or []
    owners = owners or {}
    overrides: dict[int, float] = {}
    for item in subset:
        mine = sorted(index for index, owner in owners.items() if owner == item["id"])
        overrides.update(_spread((rates or {}).get(item["id"], item["price"]), mine, lines))
    result = _adjudicate(lines, benefits, overrides, owners, secondary=secondary, primary_dx=primary_dx)
    totals = result["totals"]
    payer_paid = rcm.money(totals["payer"] + totals.get("secondary", 0.0))
    return {
        "id": option_id, "kind": kind, "label": label, "packages": [item["id"] for item in subset],
        "package_names": [item["name"] for item in subset], "patient": totals["patient"], "payer": payer_paid,
        "hospital": rcm.money(payer_paid + totals["patient"]), "allowed": totals["allowed"], "gross": totals["charge"],
        "denied": totals["denied"], "payer_class": benefits.get("payer_class"),
        "overrides": {str(index): amount for index, amount in overrides.items()},
        "line_packages": {str(index): owner for index, owner in owners.items()},
        "lines": [{"code": line["code"], "description": line["description"], "charge": line["charge"], "allowed": line["allowed"],
                   "patient": line["patient"], "payer": rcm.money(line["payer"] + line.get("secondary", 0.0)), "package": owners.get(index, ""),
                   "carc": line["carc"]} for index, line in enumerate(result["lines"])],
        "compliant": True, "mandatory": False, "requires_election": False, "checks": [], "notes": [], "gfe": None, "agb_capped": False,
    }


def _best_subset(candidates: list[dict[str, Any]], price: Callable[[list[dict[str, Any]], dict[int, str]], float]) -> tuple[list, dict]:
    best: tuple[float, list, dict] | None = None
    for size in range(1, min(MAX_COMBINATION, len(candidates)) + 1):
        for subset in combinations(candidates, size):
            owners = _assign(list(subset))
            if owners is None:
                continue
            total = price(list(subset), owners)
            if best is None or total < best[0] - 0.005:
                best = (total, list(subset), owners)
    return (best[1], best[2]) if best else ([], {})


def _cap_and_disclose(option: dict[str, Any], *, agb_cap: float | None, self_pay_priced: bool) -> None:
    cfg = pack()
    if agb_cap is not None and option["patient"] > agb_cap + 0.004:
        cut = rcm.money(option["patient"] - agb_cap)
        option["patient"] = rcm.money(agb_cap)
        option["hospital"] = rcm.money(option["hospital"] - cut)
        option["agb_capped"] = True
        option["checks"].append(_check("PRC-008", True, f"Financial assistance: patient price capped at AGB {_money(agb_cap)} "
                                                        f"({cfg['agb']['percent']:.0%} of gross charges)."))
    elif agb_cap is not None:
        option["checks"].append(_check("PRC-008", True, f"Within the AGB cap of {_money(agb_cap)}."))
    if self_pay_priced:
        threshold = float((cfg.get("gfe") or {}).get("dispute_threshold", 400.0))
        option["gfe"] = {"amount": option["patient"], "dispute_at": rcm.money(option["patient"] + threshold),
                         "citation": cfg["gfe"]["citation"], "dispute_citation": cfg["gfe"]["dispute_citation"]}
        option["checks"].append(_check("PRC-009", True, f"Quote {_money(option['patient'])} in a good faith estimate; a bill of "
                                                        f"{_money(option['patient'] + threshold)} or more opens dispute rights."))


# ------------------------------------------------------------------ evidence
def remittance_lines(billing_rows: list[dict[str, Any]] | None = None, events: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Allowed versus charge per payer and code: posted 835s on the RCM ledger, then the chart's paid claims."""
    out, seen = [], set()
    for event in events or []:
        if not str(event.get("type") or "").startswith("remit_"):
            continue
        payload = event.get("payload") or {}
        for line in payload.get("lines") or []:
            charge = rcm._number(line.get("charge"))
            seen.add((str(event.get("account_id") or ""), _code(line.get("code"))))
            if charge <= 0 or rcm._number(line.get("denied")) > 0 or "CO-97" in (line.get("carc") or []):
                continue  # denied and bundled lines say nothing about the payer's allowed rate
            out.append({"payer": str(payload.get("payer") or ""), "code": _code(line.get("code")), "charge": charge,
                        "allowed": rcm._number(line.get("allowed")), "date": str(event.get("at") or "")[:10], "source": "835 on the RCM ledger"})
    for row in billing_rows or []:
        if str(row.get("Claim_Status") or "").strip().lower() != "paid":
            continue
        key = (str(row.get("Encounter_ID") or ""), _code(row.get("CPT_HCPCS")))
        charge = rcm._number(row.get("Charge_USD"))
        if key in seen or charge <= 0:
            continue
        out.append({"payer": str(row.get("Payer") or ""), "code": key[1], "charge": charge,
                    "allowed": rcm.money(charge - rcm._number(row.get("Contractual_Adjustment_USD"))),
                    "date": str(row.get("Service_Date") or "")[:10], "source": "Paid claim in the EHR"})
    return out


def evidence(lines: list[dict[str, Any]], benefits: dict[str, Any], *, service_date: date, history: list[dict[str, Any]] | None = None,
             remittances: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Payer evidence behind the price: eligibility (271), prior claims (837 history), what the payer allowed (835s)."""
    codes = sorted({_code(line.get("code")) for line in lines})
    klass = benefits.get("payer_class") or "Self-pay"
    payer = str(benefits.get("payer") or "Self-pay")
    eligibility = {
        "source": "271 eligibility answer (payer gateway)", "status": benefits.get("eligibility_status"),
        "detail": benefits.get("eligibility_detail"), "payer": payer, "plan": benefits.get("plan_type") or klass, "payer_class": klass,
        "member_id": benefits.get("member_id") or "", "copay": benefits.get("copay"), "deductible_left": benefits.get("remaining_deductible"),
        "coinsurance": benefits.get("coinsurance"), "oop_left": benefits.get("oop_remaining"), "contract": benefits.get("contract"),
        "checked": benefits.get("eligibility_check_date"),
    }
    claims = []
    for item in history or []:
        when = _day(item.get("date"))
        if _code(item.get("code")) in codes and when and when <= service_date:
            claims.append({"code": _code(item.get("code")), "date": when.isoformat(), "days_ago": (service_date - when).days,
                           "source": item.get("source") or "prior claim"})
    claims = sorted(claims, key=lambda item: item["date"], reverse=True)[:12]
    by_cpt = benefits.get("allowed_rates_by_cpt") or {}
    base = float(benefits.get("allowed_rate") or 0.0)
    remittance = []
    target = payer.strip().lower()
    for code in codes:
        rows = [row for row in remittances or [] if row["code"] == code and str(row.get("payer") or "").strip().lower() == target]
        contract = None if klass == "Self-pay" else round(float(by_cpt.get(code, base)), 4)
        if not rows:
            remittance.append({"code": code, "remits": 0, "contract_rate": contract, "observed_rate": None, "variance": None, "last": ""})
            continue
        observed = round(median(row["allowed"] / row["charge"] for row in rows), 4)
        remittance.append({"code": code, "remits": len(rows), "contract_rate": contract, "observed_rate": observed,
                           "variance": None if contract is None else round(observed - contract, 4), "last": max(row["date"] for row in rows)})
    seen = [item for item in remittance if item["remits"]]
    if klass == "Self-pay":
        summary = "Self-pay: no payer remittance applies; the discounted cash price is the hospital's published price."
    elif not seen:
        summary = f"No posted 835 from {payer} for these services yet: the expected price uses the contract."
    else:
        lines_seen = sum(item["remits"] for item in seen)
        gap = median(item["variance"] for item in seen if item["variance"] is not None) if any(
            item["variance"] is not None for item in seen) else 0.0
        summary = (f"{lines_seen} paid line(s) from {payer} for {len(seen)} of these services: allowed "
                   f"{median(item['observed_rate'] for item in seen):.1%} of charges vs {median(item['contract_rate'] for item in seen):.1%} "
                   "in the contract" + (" - below contract, watch for underpayment." if gap < -0.02 else "."))
    return {"eligibility": eligibility, "claims": claims, "remittance": remittance, "remittance_summary": summary}


# ------------------------------------------------------------------ the advisor
def compare(lines: list[dict[str, Any]], *, benefits: dict[str, Any], service_date: date | str, setting: str = "OPD",
            age: int | None = None, secondary: dict[str, Any] | None = None, primary_dx: str = "", fap_eligible: bool = False,
            package_history: list[dict[str, Any]] | None = None, history: list[dict[str, Any]] | None = None,
            remittances: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Every compliant way to price this encounter, the recommended one, and the evidence behind it."""
    cfg = pack()
    service_date = _day(service_date) or date.today()
    lines = [{**line, "code": _code(line.get("code")), "charge": rcm._number(line.get("charge"))} for line in lines]
    klass = benefits.get("payer_class") or "Self-pay"
    payer = str(benefits.get("payer") or "Self-pay")
    policy = payer_policy(klass)
    contract = payer_rates(payer) if klass == "Commercial" else {}
    election_cfg = cfg.get("self_pay_election") or {}
    can_elect = klass in set(election_cfg.get("payer_classes") or [])
    gross = rcm.money(sum(line["charge"] for line in lines))
    agb_cap = rcm.money(gross * float(cfg["agb"]["percent"])) if fap_eligible else None

    evaluations = [evaluate_package(package_id, spec, lines, setting=setting, service_date=service_date, age=age,
                                    package_history=package_history) for package_id, spec in packages().items()]
    for item in evaluations:  # what this payer allows for the package (shown next to the clinical checks)
        if klass == "Self-pay":
            item["payer_check"] = _check("PRC-006", True, policy["text"])
        elif item["id"] in contract:
            item["payer_check"] = _check("PRC-006", True, f"{contract[item['id']]['label']}: {_money(contract[item['id']]['rate'])}.")
        elif klass == "Commercial":
            item["payer_check"] = _check("PRC-006", False, f"{payer} has no package rate for it, so the plan is billed per service"
                                         + (" (the patient may still elect to pay the package price)." if can_elect else "."))
        else:
            item["payer_check"] = _check("PRC-006", False, f"{policy['text']} ({policy.get('citation')})")
    fits = [item for item in evaluations if item["applicable"]]
    options: list[dict[str, Any]] = []
    itemized = _option("itemized", "itemized", "Bill each service", lines, benefits, secondary=secondary, primary_dx=primary_dx)
    itemized["checks"].append(_check("PRC-006", True, "Each service at its " + ("discounted cash price." if klass == "Self-pay"
                                                                               else f"{payer} contracted rate ({benefits.get('contract')}).")))
    options.append(itemized)

    def self_pay_total(subset: list[dict[str, Any]], owners: dict[int, str], basis: dict[str, Any]) -> float:
        return _option("package", "probe", "", lines, basis, subset=subset, owners=owners)["patient"]

    if klass == "Self-pay" and fits:
        for item in fits:
            option = _option("package", f"package:{item['id']}", f"{item['name']} package", lines, benefits, subset=[item],
                             owners=_assign([item]), primary_dx=primary_dx)
            option["checks"] += item["checks"] + [item["payer_check"]]
            options.append(option)
        subset, owners = _best_subset(fits, lambda chosen, owned: self_pay_total(chosen, owned, benefits))
        if len(subset) > 1:
            option = _option("package", "package:" + "+".join(item["id"] for item in subset),
                             " + ".join(item["name"] for item in subset) + " packages", lines, benefits, subset=subset, owners=owners,
                             primary_dx=primary_dx)
            option["checks"] += [check for item in subset for check in item["checks"]] + [subset[0]["payer_check"]]
            options.append(option)
    mandatory: list[dict[str, Any]] = []
    if klass == "Commercial":
        candidates = sorted((item for item in fits if item["id"] in contract and not any(
            lines[index].get("allowed_override") is not None for index in item["required_lines"] + item["optional_lines"])),
            key=lambda item: (-(len(item["required_lines"]) + len(item["optional_lines"])), contract[item["id"]]["rate"]))
        for item in candidates:
            if _assign(mandatory + [item]) is not None:
                mandatory.append(item)
        if mandatory:
            owners = _assign(mandatory) or {}
            option = _option("payer_package", "payer_package:" + "+".join(item["id"] for item in mandatory),
                             " + ".join(item["name"] for item in mandatory) + f" at the {payer} package rate", lines, benefits,
                             subset=mandatory, rates={item["id"]: contract[item["id"]]["rate"] for item in mandatory}, owners=owners,
                             secondary=secondary, primary_dx=primary_dx)
            option["mandatory"] = True
            option["checks"] += [check for item in mandatory for check in item["checks"] + [item["payer_check"]]]
            options.append(option)
            itemized["compliant"] = False
            itemized["checks"].append(_check("PRC-007", False, f"{payer}'s contract prices "
                                             + ", ".join(item["name"] for item in mandatory) + " as one package rate; "
                                             "billing these services one by one would unbundle it."))
    elif klass != "Self-pay" and fits:
        itemized["notes"].append(f"{len(fits)} package(s) fit clinically but {payer} is {klass}: {policy['text']}")

    for option in options:
        _cap_and_disclose(option, agb_cap=agb_cap, self_pay_priced=klass == "Self-pay")

    auto = [option for option in options if option["compliant"] and not option["requires_election"]]
    tolerance = float((cfg.get("recommendation") or {}).get("tie_tolerance", 0.005))
    pool = [option for option in auto if option["mandatory"]] or auto
    recommended = min(pool, key=lambda option: (round(option["patient"] / max(tolerance, 1e-9)), -option["hospital"]))

    patient_choice = None
    if can_elect and fits:
        basis = self_pay_benefits(service_date)
        subset, owners = _best_subset(fits, lambda chosen, owned: self_pay_total(chosen, owned, basis))
        if subset:
            option = _option("election", "election:" + "+".join(item["id"] for item in subset),
                             "Patient pays " + " + ".join(item["name"] for item in subset) + " package (plan not billed)", lines, basis,
                             subset=subset, owners=owners, primary_dx=primary_dx)
            option["requires_election"] = True
            option["checks"] += [check for item in subset for check in item["checks"]]
            option["checks"].append(_check("PRC-010", True, election_cfg.get("text", "")))
            option["notes"] = list(election_cfg.get("caveats") or [])
            _cap_and_disclose(option, agb_cap=agb_cap, self_pay_priced=True)
            saves = rcm.money(recommended["patient"] - option["patient"])
            option["patient_saves"] = saves
            if saves >= float(election_cfg.get("min_savings", 25.0)):
                options.append(option)
                patient_choice = option

    best_package = min((option for option in options if option["kind"] != "itemized" and option["compliant"]),
                       key=lambda option: option["patient"], default=None)
    result = {
        "pack_version": cfg["version"], "payer": payer, "payer_class": klass, "setting": setting.upper(),
        "service_date": service_date.isoformat(), "gross": gross, "fap_eligible": bool(fap_eligible), "agb_cap": agb_cap,
        "payer_policy": policy, "packages": [{key: value for key, value in item.items() if key != "near"}
                                             for item in evaluations if item["near"] or item["applicable"]],
        "options": options, "recommended": recommended["id"], "patient_choice": patient_choice["id"] if patient_choice else None,
        "best_package": best_package["id"] if best_package else None,
        "savings": {"patient": rcm.money(itemized["patient"] - recommended["patient"]),
                    "versus": "itemized", "hospital_change": rcm.money(recommended["hospital"] - itemized["hospital"])},
        "evidence": evidence(lines, benefits, service_date=service_date, history=history, remittances=remittances),
    }
    result["summary"] = summarize(result)
    return result


def option_by_id(result: dict[str, Any], option_id: str | None) -> dict[str, Any]:
    options = {option["id"]: option for option in result.get("options") or []}
    return options.get(option_id or "") or options[result["recommended"]]


def summarize(result: dict[str, Any]) -> str:
    """One plain sentence: what to bill, what the patient pays and why it is the compliant choice."""
    best = option_by_id(result, result["recommended"])
    itemized = option_by_id(result, "itemized")
    payer, klass = result["payer"], result["payer_class"]
    if best["kind"] == "payer_package":
        text = (f"{payer} pays {', '.join(best['package_names'])} as one package rate: bill the package; billing the services one by "
                f"one is not allowed. Patient pays {_money(best['patient'])} (item by item: {_money(itemized['patient'])}).")
    elif best["kind"] == "package":
        text = (f"{best['label']}: {_money(best['patient'])} instead of {_money(itemized['patient'])} item by item "
                f"(saves {_money(itemized['patient'] - best['patient'])}).")
    else:
        fits = [item for item in result["packages"] if item["applicable"]]
        if klass == "Self-pay" and fits:
            cheapest = min(fits, key=lambda item: item["price"])
            text = f"Bill each service: {_money(best['patient'])} is lower than the {cheapest['name']} package ({_money(cheapest['price'])})."
        elif fits and klass != "Commercial":
            text = (f"{payer} ({klass}) never uses hospital package prices, so each service is billed at the plan's rate; "
                    f"the patient owes {_money(best['patient'])}.")
        else:
            text = f"Bill each service at the {'discounted cash price' if klass == 'Self-pay' else payer + ' contracted rate'}: patient owes {_money(best['patient'])}."
    if result.get("patient_choice"):
        choice = option_by_id(result, result["patient_choice"])
        text += (f" Patient option: pay {', '.join(choice['package_names'])} ({_money(choice['patient'])}) and ask that {payer} not be "
                 f"billed - saves {_money(choice['patient_saves'])}, but it does not count toward the deductible.")
    return text


def apply(result: dict[str, Any], option_id: str | None, lines: list[dict[str, Any]], benefits: dict[str, Any],
          secondary: dict[str, Any] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None]:
    """Claim lines and benefits for the chosen pricing path (package shares become each line's allowed amount)."""
    option = option_by_id(result, option_id)
    out = [dict(line) for line in lines]
    for key, amount in (option.get("overrides") or {}).items():
        index = int(key)
        if 0 <= index < len(out):
            out[index]["allowed_override"] = amount
            out[index]["package"] = (option.get("line_packages") or {}).get(key, "")
    if option["kind"] == "election":
        return out, self_pay_benefits(_day(result["service_date"]) or date.today()), None
    return out, benefits, secondary


def selection(result: dict[str, Any], option_id: str | None, *, actor: str = "", attested: bool = False) -> dict[str, Any]:
    """What gets saved with the bill and on the ledger: the choice, the alternative, the savings and the evidence summary."""
    option = option_by_id(result, option_id)
    itemized = option_by_id(result, "itemized")
    return {
        "option": option["id"], "kind": option["kind"], "label": option["label"], "packages": option["packages"],
        "recommended": result["recommended"], "followed_recommendation": option["id"] == result["recommended"],
        "patient": option["patient"], "itemized_patient": itemized["patient"], "patient_saves": rcm.money(itemized["patient"] - option["patient"]),
        "hospital": option["hospital"], "payer_class": result["payer_class"], "payer": result["payer"], "gfe": option.get("gfe"),
        "election": {"citation": pack()["self_pay_election"]["citation"], "attested": attested} if option["kind"] == "election" else None,
        "pack_version": result["pack_version"], "by": actor, "summary": result.get("summary", ""),
        "evidence": result.get("evidence", {}).get("remittance_summary", ""),
    }


# ------------------------------------------------------------------ patient explanation (AI, fact-checked)
EXPLAIN_SYSTEM = (
    "You explain a hospital bill price to a patient in plain, friendly words (reading level grade 6 to 8). Use ONLY the numbered "
    "facts. End every sentence that states a number with the fact it comes from, like [F2]. Never add amounts, dates, codes or "
    "rules that are not in the facts, and give no medical advice. 70 to 130 words."
)


def price_facts(result: dict[str, Any], option_id: str | None = None) -> list[dict[str, str]]:
    option = option_by_id(result, option_id or result["recommended"])
    itemized = option_by_id(result, "itemized")
    facts: list[dict[str, str]] = []

    def add(kind: str, text: str) -> None:
        facts.append({"id": f"F{len(facts) + 1}", "kind": kind, "text": text})

    add("price", f"Billed as: {option['label']}. You pay {_money(option['patient'])}.")
    if option["id"] != "itemized":
        add("price", f"Billed service by service, you would pay {_money(itemized['patient'])}.")
        if itemized["patient"] > option["patient"]:
            add("price", f"That is {_money(itemized['patient'] - option['patient'])} less for you.")
    for package_id in option["packages"]:
        spec = packages().get(package_id) or {}
        if spec.get("patient_text"):
            add("package", f"{spec.get('name')}: {spec['patient_text']}")
    if result["payer_class"] != "Self-pay" and option["kind"] != "election":
        add("insurance", f"Your plan, {result['payer']}, pays {_money(option['payer'])}; your share follows your copay, deductible and coinsurance.")
    if option.get("gfe"):
        add("rights", f"This price is your good faith estimate. If your bill is {_money(option['gfe']['dispute_at'])} or more, you can dispute it.")
    if option.get("agb_capped"):
        add("rights", "Because you qualify for financial assistance, your price is capped at the amount insured patients are generally billed.")
    if option["kind"] == "election":
        add("caveat", "Your plan will not be billed, so this payment will not count toward your deductible.")
    return facts


def template_explanation(facts: list[dict[str, str]]) -> str:
    return " ".join(f"{fact['text']} [{fact['id']}]" for fact in facts)


def explain(result: dict[str, Any], option_id: str | None = None, *, llm: Callable[..., str] | None = None) -> dict[str, Any]:
    """A patient-friendly explanation of the price: AI draft that passed the fact guard, else the template."""
    from app.rcm.appeals import guard  # the same fact guard as the appeals agent

    facts = price_facts(result, option_id)
    numbered = "\n".join(f"{fact['id']}: {fact['text']}" for fact in facts)
    prompt = f"Facts:\n{numbered}\n\nExplain to the patient what they will pay for this visit and why."
    problem = ""
    if llm is None:
        from app.llm_client import call_llm as llm  # noqa: PLC0415 - imported on use so tests run without it
    try:
        text = str(llm(prompt, system_prompt=EXPLAIN_SYSTEM, temperature=0.2) or "").strip()
        report = guard(text, facts)
        if report["ok"]:
            return {"text": text, "plain": strip_citations(text), "source": "AI explanation (fact-checked)", "ai": True,
                    "guard": report, "facts": facts, "problem": ""}
        problem = "AI explanation withheld: it said something not in the facts"
    except Exception as error:  # noqa: BLE001 - an LLM outage falls back to the template, and says so
        problem = f"AI unavailable ({type(error).__name__}): template used"
    text = template_explanation(facts)
    return {"text": text, "plain": strip_citations(text), "source": "Template from the facts", "ai": False, "guard": guard(text, facts),
            "facts": facts, "problem": problem}


def strip_citations(text: str) -> str:
    return re.sub(r"\s*\[F\d+\]", "", str(text or "")).strip()


def gfe_text(result: dict[str, Any], option_id: str | None = None, *, patient: str = "", provider: str = "NuuCare Hospital") -> str:
    """Plain-text good faith estimate for a self-pay price (45 CFR 149.610)."""
    option = option_by_id(result, option_id)
    gfe = option.get("gfe") or {}
    rows = [f"  {line['code']:<7} {line['description'][:46]:<46} {_money(line['allowed']):>12}"
            + (f"  ({line['package']})" if line.get("package") else "") for line in option["lines"]]
    return "\n".join([
        "GOOD FAITH ESTIMATE", f"Provider: {provider}", f"Patient: {patient or 'self-pay patient'}",
        f"Expected date of service: {result['service_date']}", f"Pricing: {option['label']}", "",
        "Items and services:", *rows, "", f"Total expected charges: {_money(gfe.get('amount', option['patient']))}", "",
        f"You have the right to a good faith estimate ({gfe.get('citation', '45 CFR 149.610')}). If your bill is "
        f"{_money(gfe.get('dispute_at', option['patient'] + 400))} or more, you may start a dispute ({gfe.get('dispute_citation', '45 CFR 149.620')}).",
        "This estimate is not a contract and does not require you to get these services.",
    ])


def catalog(lookup: Callable[[str], dict[str, Any] | None] | None = None) -> list[dict[str, Any]]:
    """Every package with its contents and, when the charge sheet is available, its item-by-item reference prices."""
    rows = []
    rates = (pack().get("payer_package_rates") or {}).get("rates") or []
    for package_id, spec in packages().items():
        required = [group.get("any", [""])[0] for group in spec.get("required") or []]
        gross = 0.0
        for code in required:
            item = (lookup(code) if lookup else None) or {}
            gross += float(item.get("price_2026") or 0)
        rows.append({
            "id": package_id, "name": spec.get("name"), "category": spec.get("category"), "price": spec.get("price"),
            "setting": spec.get("setting"), "age": spec.get("age"), "frequency_days": spec.get("frequency_days"),
            "required": [{"label": group.get("label"), "any": group.get("any")} for group in spec.get("required") or []],
            "included": spec.get("included") or [], "shoppable": bool(spec.get("shoppable")),
            "reference_gross": rcm.money(gross) if gross else None,
            "reference_cash": rcm.money(gross * (1 - float((rcm.policy().get("self_pay") or {}).get("uninsured_discount", 0.4)))) if gross else None,
            "payer_rates": [{"payer_match": entry["payer_match"], "rate": entry["rate"], "label": entry["label"]}
                            for entry in rates if entry["package"] == package_id],
            "patient_text": spec.get("patient_text"), "basis": spec.get("basis"),
        })
    return rows
