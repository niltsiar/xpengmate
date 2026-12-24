# Vendored code

The modules listed below come from the XPENG Home Assistant
integration, [xpengtoolkit/xpengtoolkit](https://github.com/xpengtoolkit/xpengtoolkit)
(`custom_components/xpeng/`). They carry the mapping from XPENG's telemetry tree
to the JSON shapes TeslaMate 4.x expects, and the server that sends them.

Vendored from the **0.6.16 release** (the first release that ships the provider).

| File | Upstream | sha256 of this copy |
|---|---|---|
| `teslamate_mapping.py` | `custom_components/xpeng/teslamate_mapping.py` | `9df6aeec…` |
| `teslamate_provider.py` | `custom_components/xpeng/teslamate_provider.py` | `51b3ecdf…` |

These things differ from upstream:

* `teslamate_provider.py` has no `async_start_teslamate_provider()`, because there is no
  Home Assistant coordinator to wrap. The engine constructs
  `TeslaMateProvider(source, options)` directly.
* `teslamate_mapping.py` is **modified**. `normalise_charge_state` rounds the integer
  charge fields and derives the AC `charger_phases`. Above 270 V a sample is 3-phase AC only when P / (V * I)
  is between 1.4 and 2.1; then the voltage becomes the per-phase value. Any other sample is DC.
  A refresh must re-apply this change.
* `teslamate_provider.py` sends the car's own session energy (`charge_capacity`, the energy
  at the inlet) and never an estimate from the battery percentage.
* `teslamate_mapping.py` sends the rear trunk as `rt` and the bonnet as `ft`, the two
  fields TeslaMate reads.
* `teslamate_provider.py` sends the time of the car's data in the timestamps of a drive or a charge, and
  answers `offline` for a drive or a charge whose last frame is older than 10 minutes.
* `teslamate_mapping.py` and `teslamate_provider.py` serve no position before the car's
  first GPS fix: `vehicle_data` answers 408 "vehicle unavailable" and the stream sends no
  frame. TeslaMate then stores no position, instead of one at latitude 0, longitude 0.

Everything else in `xpeng_engine/` is original to this project.

## Why this is vendored rather than a dependency

Upstream is a Home Assistant integration, not a library: there is no package, no
stable surface, and the code moves quickly. Vendoring pins the revision the
engine was tested against, and keeps the diff to upstream reviewable — refreshing
it is a deliberate copy-and-diff, never an implicit upgrade.

## Refreshing

```bash
SRC=/path/to/xpengtoolkit/custom_components/xpeng
cp "$SRC"/{teslamate_mapping,teslamate_provider}.py engine/xpeng_engine/
python3 - <<'PY'
import ast, pathlib
for p in pathlib.Path('engine/xpeng_engine').glob('*.py'):
    ast.parse(p.read_text())
print('ok')
PY
```

Then run `python -m unittest discover -s engine/tests` and the stack's smoke test
(`scripts/smoke-test.sh`).
