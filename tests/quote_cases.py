"""The input combinations whose quotes are pinned in golden_quotes.json.

The prices come from parts_snapshot.csv (a frozen copy of the parts table), so
updating Elevators.xlsx does not break these tests. They fail only when the
rules code starts giving a different answer for the same parts and inputs.

To rebuild the files after a deliberate change to the rules:
    python tests/quote_cases.py
"""
import itertools
import json
import os

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
SNAPSHOT = os.path.join(HERE, "parts_snapshot.csv")
GOLDEN = os.path.join(HERE, "golden_quotes.json")


def load_snapshot() -> pd.DataFrame:
    df = pd.read_csv(SNAPSHOT, keep_default_na=False, dtype={"part_id": str})
    for col in ("costo", "venta", "iva", "unit_weight"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def cases():
    combos = itertools.product(
        (1, 3, 4, 6, 8, 10, 13, 17),                    # persons
        (2, 3, 9),                                      # stops
        (True, False),                                  # machine room
        (True, False),                                  # gearless
        ("manuales", "automaticas", "sin_puertas"),
        (("Monarch", False), ("Heytech", False), ("Heytech", True)),
        (False, True),                                  # hydraulic cylinder
    )
    for P, F, room, gearless, door, (control, encoder), hyd in combos:
        if hyd and not (P <= 3 and F <= 3):
            continue
        key = f"P{P} F{F} room={int(room)} gearless={int(gearless)} {door} {control} enc={int(encoder)} hyd={int(hyd)}"
        yield key, dict(persons=P, floors=F, machine_room=room, door_type=door, control_type=control,
                        encoder=encoder, hydraulic_cylinder=hyd, gearless=gearless)


def summarise(core, parts, inputs) -> list:
    q = core.build_quote(parts, core.make_ctx(**inputs),
                         cabina_price=1234.5, shipping_cost=77.0, cabina_cost=800.0)
    motor = q["motor"]
    # [total sin IVA, total con IVA, number of lines, number of units, capacity, motor]
    return [
        round(q["total_venta"], 2),
        round(q["total_iva"], 2),
        len(q["lines"]),
        sum(int(ln["Qty"]) for ln in q["lines"]),
        q["capacity"],
        "" if motor is None else str(motor.iloc[0]["part_id"]),
    ]


if __name__ == "__main__":
    import sys
    sys.path.insert(0, os.path.dirname(HERE))
    import core
    if "--snapshot" in sys.argv:
        core.init_db()
        core.load_parts().to_csv(SNAPSHOT, index=False)
    parts = load_snapshot()
    out = {key: summarise(core, parts, inputs) for key, inputs in cases()}
    with open(GOLDEN, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=0, sort_keys=True)
    print(f"{len(out)} quotes written to {GOLDEN}")
