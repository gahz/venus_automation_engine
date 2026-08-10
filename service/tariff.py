"""
Nicaragua residential electricity tariff (DISNORTE/DISSUR, T-70 BT
DOMESTICO), progressive/block-billed: each kWh block is taxed at its own
tier rate, not the whole month's consumption at one marginal rate. Rates
live in tariff_data.json (own confidence notes on which fields are
confirmed against real bills vs. estimated), not hardcoded here, so this
stays a single calculation reading one data file, not a copy that could
drift from its numbers.

Vendored into this service on purpose (a duplicate of a shared definition
this workspace also keeps a JS copy of elsewhere) rather than imported
across a repo boundary at runtime - this project is meant to stand alone
as its own repo, and a hard runtime dependency reaching outside it would
break the moment it's extracted. Update both copies together if the tariff
itself changes; this file has no automatic way to notice a drift.

Usage:
    from tariff import calculate_bill
    result = calculate_bill(288)
"""
import json
import os

_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tariff_data.json")

with open(_DATA_PATH) as _f:
    _data = json.load(_f)

TIERS = [
    {"up_to": float("inf") if t["up_to"] is None else t["up_to"], "rate": t["rate"]}
    for t in _data["tiers"]
]
REGULACION_RATE = _data["regulacion_rate"]
IVA_RATE = _data["iva_rate"]

# The house isn't fully wired through the Multi yet - some real grid
# consumption (lighting, outlets, whatever's still on the old panel) never
# passes through this system at all, so it's invisible to every kWh figure
# this project tracks. Pricing that tracked kWh as if it were the *only*
# consumption in the month would price it starting from tier 1, which is
# wrong once the untracked portion has already used up the cheaper tiers -
# this project's own kWh is really landing on top of that, at whatever
# marginal tier that pushes it into. This offset (set once, e.g. 150 for
# "the rest of the house uses about 150kWh/month we don't see") is added to
# every calculate_bill() call by default, so every bill/savings figure this
# project computes already prices at the correct, more expensive marginal
# tier without each caller needing to know this exists. Defaults to 0 (no
# offset, exactly today's behavior) - meant to be set back to 0 (or the env
# var removed) once the whole house is wired through the Multi and every
# kWh really is tracked.
UNMETERED_HOUSE_KWH_OFFSET = float(os.environ.get("AUTOMATION_UNMETERED_HOUSE_KWH_OFFSET", "0"))

# Alumbrado/comercializacion are a flat fee per consumption bracket, not
# proportional to kWh and not computed progressively like the energy tiers -
# a bill's total lands in exactly one bracket and pays that bracket's flat
# amount, no summing across blocks. See tariff_data.json's own confidence
# notes for which brackets are real, observed values vs. an extrapolated
# guess from the nearest one that is.
ALUMBRADO_COMERCIALIZACION_BRACKETS = [
    {
        "up_to": float("inf") if b["up_to"] is None else b["up_to"],
        "alumbrado": b["alumbrado"],
        "comercializacion": b["comercializacion"],
    }
    for b in _data["alumbrado_comercializacion_brackets"]
]


def alumbrado_and_comercializacion(kwh):
    for bracket in ALUMBRADO_COMERCIALIZACION_BRACKETS:
        if kwh <= bracket["up_to"]:
            return bracket["alumbrado"], bracket["comercializacion"]
    raise ValueError("no bracket covers this kWh - check ALUMBRADO_COMERCIALIZACION_BRACKETS")


def energy_charge(kwh):
    remaining = kwh
    prev_up_to = 0
    total = 0.0
    breakdown = []
    for tier in TIERS:
        if remaining <= 0:
            break
        block_size = min(remaining, tier["up_to"] - prev_up_to)
        block_charge = block_size * tier["rate"]
        breakdown.append({
            "from": prev_up_to,
            "to": prev_up_to + block_size,
            "kwh": block_size,
            "rate": tier["rate"],
            "charge": block_charge,
        })
        total += block_charge
        remaining -= block_size
        prev_up_to = tier["up_to"]
    return total, breakdown


def calculate_bill(kwh, offset=None):
    """
    Full bill for kwh of consumption *from the start of the billing month*
    - progressive tariffs price a kWh based on where it falls in the
      month's cumulative total, not in isolation, so this is never
      meaningfully called with an arbitrary sub-period's kWh alone (see
      predictive_model.compute_economics for how a "today"/partial-month
      slice is derived: the difference between two cumulative calls to
      this function, not a standalone calculation).

    `offset` (defaults to UNMETERED_HOUSE_KWH_OFFSET - see its own comment)
    is added to kwh before pricing, so every caller's kwh is priced as
    landing on top of whatever real consumption this project can't see at
    all, not from a clean zero. Pass offset=0 explicitly to bypass this
    (see _verify_against_reference_bills below, checking historical bills
    that have nothing to do with this project's own offset).
    """
    if offset is None:
        offset = UNMETERED_HOUSE_KWH_OFFSET
    priced_kwh = kwh + offset
    energy, breakdown = energy_charge(priced_kwh)
    alumbrado, comercializacion = alumbrado_and_comercializacion(priced_kwh)
    # Regulacion INE is 1% of (energy + alumbrado + comercializacion), NOT
    # energy alone - confirmed exact against real reference bills at that basis.
    regulacion_base = energy + alumbrado + comercializacion
    regulacion = regulacion_base * REGULACION_RATE
    subtotal = regulacion_base + regulacion
    iva = subtotal * IVA_RATE
    total = subtotal + iva
    return {
        "kwh": kwh,
        "priced_kwh": priced_kwh,
        "energy": energy,
        "alumbrado": alumbrado,
        "comercializacion": comercializacion,
        "regulacion": regulacion,
        "subtotal": subtotal,
        "iva": iva,
        "total": total,
        "breakdown": breakdown,
    }


def _verify_against_reference_bills():
    # offset=0 always, regardless of AUTOMATION_UNMETERED_HOUSE_KWH_OFFSET -
    # these are historical real bills, priced exactly as billed with no
    # unmetered-house adjustment of any kind.
    for ref in _data["reference_bills"]:
        result = calculate_bill(ref["kwh"], offset=0)
        print(f"Reference bill check ({ref['period']}, {ref['kwh']} kWh):")
        print(f"  energy:          {result['energy']:.2f}  (bill: {ref['energy']})")
        print(f"  alumbrado:       {result['alumbrado']:.2f}  (bill: {ref['alumbrado']})")
        print(f"  comercializacion:{result['comercializacion']:.2f}  (bill: {ref['comercializacion']})")
        print(f"  regulacion:      {result['regulacion']:.2f}  (bill: {ref['regulacion']})")
        print(f"  iva:             {result['iva']:.2f}  (bill: {ref['iva']})")
        print(f"  TOTAL:           {result['total']:.2f}  (bill: {ref['total']})")
        print()


if __name__ == "__main__":
    _verify_against_reference_bills()
