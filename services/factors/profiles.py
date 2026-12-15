"""Which factor weights and gates a screen uses: the presets.yaml default, or a saved
Weights Studio profile. The nightly council list, the factor backtest and the forward
evaluation all read the same setting (nightly.profile), so they rank alike."""

import psycopg
from psycopg.rows import TupleRow

from services.factors.definitions import Gates, load_presets


def screen_profile(
    conn: psycopg.Connection[TupleRow], name: str | None
) -> tuple[dict[str, float], Gates]:
    presets = load_presets()
    if name is None:
        return presets.presets[presets.default], presets.gates
    row = conn.execute(
        "SELECT family_weights, gates FROM weight_profiles WHERE name = %s", (name,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no saved weight profile named {name!r} (nightly.profile)")
    return {k: float(v) for k, v in row[0].items()}, Gates(**row[1])
