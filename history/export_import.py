"""Import XPENG data-export zips into the xpengmate database.

The zips are rolling 30-day windows, so importing several of them describes the
same drives and charges more than once. This command:

1. parses every zip and merges the windows (`export_parser.merge_exports`), so a
   drive cut at a window edge is stitched and a drive described twice is kept
   once;
2. replaces the drive times that the gap repair guessed with the export's trip
   times (`reconcile_drive_edges`), for every zip given, imported before or not;
3. inserts only what is genuinely new: a record that overlaps an existing drive
   or charging session from any source (live logger, EVConduit, a previous
   export) is skipped, because those sources carry richer data - GPS in
   particular - and re-inserting would duplicate history. A trip whose km an
   existing drive holds is skipped too, even when the recorded times differ;
4. attaches the export's SoC/odometer/range to existing GPS positions, the
   pack power to drive positions, the hourly tyre pressures to the nearest
   position, and energy used, energy recovered, SoC and coverage to each drive
   (`export_enrich`);
5. records each imported file by content hash, so re-uploading the same file
   inserts nothing twice (the zip is parsed, reconciled and enriched again) and
   the settings page can list what has been imported. The record also holds the
   version of the energy rules (`export_enrich.ENERGY_RULES`) the zip was enriched
   with, so a zip imported under older rules is enriched again once.

Deliberately absent: positions. The export has no coordinates, and inventing
them is worse than leaving the maps empty.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import psycopg

import export_enrich
import reconcile_drive_edges
import repair_drive_gaps
from export_parser import Charge, ExportData, MergedExport, Drive, parse_files, usable_zips
from import_history import Store, naive_utc

_LOGGER = logging.getLogger("xpengmate.export_import")

#: Share of a trip's km an existing drive must hold for the trip to count as logged.
KM_COVER_RATIO = 0.5
CHARGE_OVERLAP_RATIO = 0.3
POSITION_LINK_TOLERANCE_HOURS = 6
MIN_STATE_SECONDS = 60


SCHEMA = """
CREATE TABLE IF NOT EXISTS xpengmate_export_imports (
    filename     text        PRIMARY KEY,
    sha256       text        NOT NULL UNIQUE,
    vin          text        NOT NULL DEFAULT '',
    filesize     bigint,
    timer_start  bigint,
    timer_end    bigint,
    samples      integer,
    drives       integer,
    charges      integer,
    tyre_hours   integer,
    imported_at  timestamptz NOT NULL DEFAULT now()
)
"""

#: Adds the column a table from before it lacks (PostgreSQL only).
ADD_ENERGY_RULES_COLUMN = (
    "ALTER TABLE xpengmate_export_imports"
    " ADD COLUMN IF NOT EXISTS energy_rules smallint NOT NULL DEFAULT 0"
)


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat()


def _km_covered(drive: Drive, kms: list[tuple[float, float]]) -> bool:
    if drive.odometer_start is None or drive.odometer_end is None:
        return False
    length = drive.odometer_end - drive.odometer_start
    return any(
        min(high, drive.odometer_end) - max(low, drive.odometer_start) > KM_COVER_RATIO * length
        for low, high in kms
    )


class Importer:
    def __init__(self, dsn: str, vin: str) -> None:
        self.store = Store(dsn, vin)
        self.conn = self.store.conn
        self.imports: list[dict[str, Any]] = []
        self.added_drives = 0
        self.skipped_drives = 0
        self.merged_drives = 0
        self.merged_charges = 0
        self._last_drive_id = 0
        self._last_charge_id = 0
        self.added_charges = 0
        self.skipped_charges = 0
        self.added_states = 0
        self.skipped_states = 0
        self.tyre_updates = 0
        self.enriched = 0
        self.energy_drive_ids: set[int] = set()
        self.enrich_failed: list[str] = []

    # -- schema / bookkeeping ---------------------------------

    def prepare(self) -> None:
        # A session lock, so it outlasts the per-row commits; closing the connection releases it.
        # It comes before the DDL: the repair job takes this lock before it touches the same tables.
        with self.conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (repair_drive_gaps.DRIVES_LOCK_KEY,))
        self.store.prepare()
        with self.conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute(ADD_ENERGY_RULES_COLUMN)
            cur.execute(repair_drive_gaps.SCHEMA)
            cur.execute(repair_drive_gaps.ADD_CONFIRMED_COLUMNS)
        self.conn.commit()

    def seen(self, sha256: str) -> bool:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM xpengmate_export_imports WHERE sha256 = %s", (sha256,)
            )
            return cur.fetchone() is not None

    def mark_energy_rules(self, sha256: str) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                "UPDATE xpengmate_export_imports SET energy_rules = %s WHERE sha256 = %s",
                (export_enrich.ENERGY_RULES, sha256),
            )
        self.conn.commit()

    def record_file(self, data: ExportData, sha256: str, size: int) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO xpengmate_export_imports
                    (filename, sha256, vin, filesize, timer_start, timer_end,
                     samples, drives, charges, tyre_hours, energy_rules)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (filename) DO UPDATE SET
                    sha256 = EXCLUDED.sha256,
                    vin = EXCLUDED.vin,
                    filesize = EXCLUDED.filesize,
                    timer_start = EXCLUDED.timer_start,
                    timer_end = EXCLUDED.timer_end,
                    samples = EXCLUDED.samples,
                    drives = EXCLUDED.drives,
                    charges = EXCLUDED.charges,
                    tyre_hours = EXCLUDED.tyre_hours,
                    energy_rules = EXCLUDED.energy_rules,
                    imported_at = now()
                """,
                (
                    Path(data.path).name,
                    sha256,
                    data.vin or self.store.vin,
                    size,
                    data.timer_start,
                    data.timer_end,
                    data.samples,
                    len(data.drives),
                    len(data.charges),
                    len(data.tyres),
                    export_enrich.ENERGY_RULES,
                ),
            )
        self.conn.commit()
        self.imports.append(
            {
                "filename": Path(data.path).name,
                "vin": data.vin,
                "timer_start": data.timer_start,
                "timer_end": data.timer_end,
                "samples": data.samples,
                "drives": len(data.drives),
                "charges": len(data.charges),
                "tyre_hours": len(data.tyres),
            }
        )

    # -- existing coverage ------------------------------------

    def existing_windows(self, table: str, start_column: str = "start_date") -> list[tuple[int, int, int]]:
        with self.conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT id,
                       extract(epoch FROM {start_column})::bigint,
                       COALESCE(extract(epoch FROM end_date)::bigint, extract(epoch FROM {start_column})::bigint)
                FROM {table}
                WHERE car_id = %s
                """,
                (self.store.car_id,),
            )
            return [(int(row[0]), int(row[1]), int(row[2])) for row in cur.fetchall()]

    def tracked_export_ids(self, kind: str) -> dict[int, str]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT target_id, source_key FROM xpengmate_import WHERE kind = %s",
                (kind,),
            )
            return {int(row[0]): row[1] for row in cur.fetchall() if row[0] is not None}

    def existing_kms(self) -> list[tuple[float, float]]:
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT start_km, end_km FROM drives"
                " WHERE car_id = %s AND start_km IS NOT NULL AND end_km IS NOT NULL",
                (self.store.car_id,),
            )
            return [(float(row[0]), float(row[1])) for row in cur.fetchall()]

    # -- drives -----------------------------------------------

    def reconcile(self, drives: list[Drive], paths: list[str]) -> dict[str, Any]:
        """Move guessed drive edges to the export's trip times, in the open transaction."""
        trips = [
            reconcile_drive_edges.Trip(naive_utc(d.start), naive_utc(d.end), d.odometer_start, d.odometer_end)
            for d in drives
            if d.odometer_start is not None and d.odometer_end is not None
        ]
        with self.conn.cursor() as cur:
            return reconcile_drive_edges.reconcile(
                cur, self.store.car_id, trips, lambda moments: export_enrich.samples_at(paths, moments)
            )

    def import_drives(self, drives: list[Drive], existing: list[tuple[int, int, int]]) -> None:
        export_tracked = self.tracked_export_ids("export-drive")
        windows = [(start, end, row_id, row_id in export_tracked) for row_id, start, end in existing]
        kms = self.existing_kms()
        for drive in drives:
            duration = max(1, drive.duration_seconds)
            overlapping = [
                (row_id, start, end, is_export)
                for start, end, row_id, is_export in windows
                if drive.start <= end and drive.end >= start
            ]
            if not overlapping and _km_covered(drive, kms):
                self.skipped_drives += 1
                continue
            if overlapping:
                # A longer version from a newer window replaces a truncated one.
                replace: tuple[int, int, int] | None = None
                for row_id, start, end, is_export in overlapping:
                    if is_export and drive.start <= start and drive.end >= end and duration > (end - start):
                        replace = (row_id, start, end)
                        break
                if replace is None:
                    self.skipped_drives += 1
                    continue
                with self.conn.cursor() as cur:
                    cur.execute("DELETE FROM drives WHERE id = %s", (replace[0],))
                    cur.execute(
                        "DELETE FROM xpengmate_import WHERE kind = 'export-drive' AND target_id = %s",
                        (replace[0],),
                    )
                self.merged_drives += 1
            self._insert_drive(drive)
            windows.append((drive.start, drive.end, self._last_drive_id, True))
            if drive.odometer_start is not None and drive.odometer_end is not None:
                kms.append((drive.odometer_start, drive.odometer_end))

    def _insert_drive(self, drive: Drive) -> None:
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO drives
                    (start_date, end_date, distance, duration_min, start_km, end_km,
                     speed_max, power_max, power_min, outside_temp_avg, inside_temp_avg,
                     start_ideal_range_km, end_ideal_range_km, start_rated_range_km,
                     end_rated_range_km, ascent, descent, car_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
                """,
                (
                    dt.datetime.fromtimestamp(drive.start, dt.timezone.utc).replace(tzinfo=None),
                    dt.datetime.fromtimestamp(drive.end, dt.timezone.utc).replace(tzinfo=None),
                    round(drive.distance_km, 2),
                    round(drive.duration_seconds / 60),
                    drive.odometer_start,
                    drive.odometer_end,
                    int(round(drive.speed_max)) if drive.speed_max is not None else None,
                    int(round(drive.power_max)) if drive.power_max is not None else None,
                    int(round(drive.power_min)) if drive.power_min is not None else None,
                    None,
                    None,
                    drive.range_start,
                    drive.range_end,
                    drive.range_start,
                    drive.range_end,
                    None,
                    None,
                    self.store.car_id,
                ),
            )
            drive_id = int(cur.fetchone()[0])
            self.store.remember("export-drive", drive.key(), drive_id)
            self._last_drive_id = drive_id
        self.conn.commit()
        self.added_drives += 1

    # -- charges ----------------------------------------------

    def import_charges(self, charges: list[Charge], existing: list[tuple[int, int, int]]) -> None:
        export_tracked = self.tracked_export_ids("export-charge")
        windows = [(start, end, row_id, row_id in export_tracked) for row_id, start, end in existing]
        for charge in charges:
            duration = max(1, charge.duration_seconds)
            overlapping = [
                (row_id, start, end, is_export)
                for start, end, row_id, is_export in windows
                if charge.start <= end and charge.end >= start
            ]
            if overlapping:
                replace: tuple[int, int, int] | None = None
                for row_id, start, end, is_export in overlapping:
                    if is_export and charge.start <= start and charge.end >= end and duration > (end - start):
                        replace = (row_id, start, end)
                        break
                if replace is None:
                    self.skipped_charges += 1
                    continue
                with self.conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM charging_processes WHERE id = %s", (replace[0],)
                    )
                    cur.execute(
                        "DELETE FROM xpengmate_import WHERE kind = 'export-charge' AND target_id = %s",
                        (replace[0],),
                    )
                self.merged_charges += 1
            self._insert_charge(charge)
            windows.append((charge.start, charge.end, self._last_charge_id, True))

    def _nearest_position(self, start_epoch: int) -> int | None:
        # positions.date is naive UTC: a timestamptz bound would shift with the database time zone.
        start = naive_utc(start_epoch)
        tolerance = dt.timedelta(hours=POSITION_LINK_TOLERANCE_HOURS)
        nearest: list[tuple[dt.timedelta, int]] = []
        with self.conn.cursor() as cur:
            for low, high, order in ((start - tolerance, start, "DESC"), (start, start + tolerance, "ASC")):
                cur.execute(
                    "SELECT id, date FROM positions WHERE car_id = %s AND date BETWEEN %s AND %s"
                    f" ORDER BY date {order} LIMIT 1",
                    (self.store.car_id, low, high),
                )
                row = cur.fetchone()
                if row:
                    nearest.append((abs(row[1] - start), int(row[0])))
        return min(nearest)[1] if nearest else None

    def _insert_charge(self, charge: Charge) -> None:
        position_id = self._nearest_position(charge.start)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO charging_processes
                    (start_date, end_date, charge_energy_added, charge_energy_used,
                     start_battery_level, end_battery_level, duration_min,
                     outside_temp_avg, car_id, position_id, address_id,
                     start_ideal_range_km, end_ideal_range_km,
                     start_rated_range_km, end_rated_range_km, geofence_id, cost)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id
                """,
                (
                    dt.datetime.fromtimestamp(charge.start, dt.timezone.utc).replace(tzinfo=None),
                    dt.datetime.fromtimestamp(charge.end, dt.timezone.utc).replace(tzinfo=None),
                    charge.energy_dc_kwh or None,
                    charge.energy_input_kwh or None,
                    charge.soc_start,
                    charge.soc_end,
                    round(charge.duration_seconds / 60),
                    None,
                    self.store.car_id,
                    position_id,
                    None,
                    charge.range_start,
                    charge.range_end,
                    charge.range_start,
                    charge.range_end,
                    None,
                    None,
                ),
            )
            charge_id = int(cur.fetchone()[0])
            self._insert_charge_sample(cur, charge_id, charge)
            self.store.remember("export-charge", charge.key(), charge_id)
            self._last_charge_id = charge_id
        self.conn.commit()
        self.added_charges += 1

    def _insert_charge_sample(self, cur, charge_id: int, charge: Charge) -> None:
        """One synthetic charge sample.

        TeslaMate classifies AC/DC from the (mode of) ``charger_phases`` in the
        charge samples and derives battery capacity from the last sample of a
        session. Without any samples every imported session read as DC and the
        capacity panels stayed empty. The export only gives a 1 Hz aggregate, so
        one sample at the end of the session is enough to describe it.
        """
        cur.execute(
            """
            INSERT INTO charges
                (date, battery_level, usable_battery_level, charge_energy_added,
                 charger_power, charger_phases, fast_charger_present,
                 ideal_battery_range_km, rated_battery_range_km, charging_process_id)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (
                dt.datetime.fromtimestamp(charge.end, dt.timezone.utc).replace(tzinfo=None),
                charge.soc_end,
                charge.soc_end,
                round(charge.energy_dc_kwh or charge.energy_input_kwh, 2),
                int(round(charge.mean_power_kw)),
                charge.ac_phases,
                charge.is_dc_fast,
                charge.range_end or 0,
                charge.range_end or 0,
                charge_id,
            ),
        )

    # -- states -----------------------------------------------

    def import_states(self, online: list[tuple[int, int]], sleeping_gap: int = 300) -> None:
        existing = self.existing_windows("states")
        proposed: list[tuple[str, int, int]] = []
        for index, (start, end) in enumerate(online):
            if end - start >= MIN_STATE_SECONDS:
                proposed.append(("online", start, end))
            if index + 1 < len(online):
                next_start = online[index + 1][0]
                if next_start - end >= sleeping_gap:
                    proposed.append(("asleep", end, next_start))
        for state, start, end in proposed:
            # Export spans abut each other; a shared boundary is not overlap.
            if any(start < existing_end and end > existing_start for _id, existing_start, existing_end in existing):
                self.skipped_states += 1
                continue
            with self.conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO states (state, start_date, end_date, car_id)
                    VALUES (%s,%s,%s,%s) RETURNING id
                    """,
                    (
                        state,
                        dt.datetime.fromtimestamp(start, dt.timezone.utc).replace(tzinfo=None),
                        dt.datetime.fromtimestamp(end, dt.timezone.utc).replace(tzinfo=None),
                        self.store.car_id,
                    ),
                )
                state_id = int(cur.fetchone()[0])
                self.store.remember("export-state", f"export-state:{state}:{start}", state_id)
            self.conn.commit()
            existing.append((state_id, start, end))
            self.added_states += 1

    # -- tyres + enrichment -----------------------------------

    def import_tyres(self, tyres: dict[int, tuple]) -> None:
        rows = []
        for hour, values in sorted(tyres.items()):
            if not any(value is not None for value in values):
                continue
            rows.append((hour * 3600, *values))
        if not rows:
            return
        with self.conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS xpengmate_export_tyres")
            cur.execute(
                """
                CREATE TEMP TABLE xpengmate_export_tyres (
                    recorded_at bigint PRIMARY KEY,
                    fl numeric, fr numeric, rl numeric, rr numeric
                )
                """
            )
            cur.executemany(
                "INSERT INTO xpengmate_export_tyres VALUES (%s,%s,%s,%s,%s)", rows
            )
            cur.execute(
                """
                UPDATE positions p SET
                    tpms_pressure_fl = COALESCE(p.tpms_pressure_fl, (
                        SELECT t.fl FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1)),
                    tpms_pressure_fr = COALESCE(p.tpms_pressure_fr, (
                        SELECT t.fr FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1)),
                    tpms_pressure_rl = COALESCE(p.tpms_pressure_rl, (
                        SELECT t.rl FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1)),
                    tpms_pressure_rr = COALESCE(p.tpms_pressure_rr, (
                        SELECT t.rr FROM xpengmate_export_tyres t
                        WHERE abs(t.recorded_at - extract(epoch FROM p.date)) <= 3600
                        ORDER BY abs(t.recorded_at - extract(epoch FROM p.date)) LIMIT 1))
                WHERE p.car_id = %s
                """,
                (self.store.car_id,),
            )
            self.tyre_updates = cur.rowcount
        self.conn.commit()

    def enrich_from(self, files: list[ExportData]) -> None:
        for data in files:
            try:
                self.enriched += export_enrich.enrich(self.store, data.path)
                if data.samples:
                    self.energy_drive_ids |= export_enrich.store_drive_energy(
                        self.store, data.path, data.timer_start, data.timer_end
                    )
            except Exception:  # noqa: BLE001 - one zip must not stop the others
                self.conn.rollback()
                self.enrich_failed.append(Path(data.path).name)
                _LOGGER.warning("could not enrich from %s", data.path, exc_info=True)

    # -- finish -----------------------------------------------

    def summary(self) -> dict[str, Any]:
        return {
            "added_drives": self.added_drives,
            "skipped_drives": self.skipped_drives,
            "merged_drives": self.merged_drives,
            "added_charges": self.added_charges,
            "skipped_charges": self.skipped_charges,
            "added_states": self.added_states,
            "skipped_states": self.skipped_states,
            "tyre_positions": self.tyre_updates,
            "enriched_positions": self.enriched,
            "drive_energies": len(self.energy_drive_ids),
            "enrich_failed": self.enrich_failed,
            "files": self.imports,
        }


def import_exports(
    dsn: str, vin: str, paths: list[str], dry_run: bool = False
) -> dict[str, Any]:
    importer = Importer(dsn, vin)
    try:
        importer.prepare()
        given = len(paths)
        paths = usable_zips(paths, vin)
        every: MergedExport = parse_files(paths)
        reconciled = importer.reconcile(every.drives, paths)
        _LOGGER.info(
            "drive edges reconciled: %d edges changed, %d guesses skipped, %d positions moved, %d positions linked",
            len(reconciled["changed"]),
            len(reconciled["skipped"]),
            reconciled["positions_moved"],
            reconciled["positions_linked"],
        )
        if dry_run:
            importer.conn.rollback()
            return {"ok": True, "dry_run": True, "reconciled": reconciled}
        importer.conn.commit()
        fresh: list[str] = []
        fresh_shas: set[str] = set()
        for path in paths:
            sha = file_sha256(path)
            if sha in fresh_shas or importer.seen(sha):
                _LOGGER.info("%s was already imported (sha %s); skipping", Path(path).name, sha[:12])
                continue
            fresh.append(path)
            fresh_shas.add(sha)
        if fresh:
            merged = every if len(fresh) == len(paths) else parse_files(fresh)
            importer.import_drives(merged.drives, importer.existing_windows("drives"))
            importer.import_charges(
                merged.charges, importer.existing_windows("charging_processes")
            )
            importer.import_states(merged.online)
            importer.import_tyres(merged.tyres)
        # Every zip given, so a zip imported before gets the current enrichment and energy rules.
        importer.enrich_from(every.files)
        # Recorded only after the rows and the enrichment landed, so a failed import can be retried.
        # A zip imported before gets the current energy rules version the same way.
        for path in paths:
            if Path(path).name in importer.enrich_failed:
                continue
            if path in fresh:
                data = next(item for item in every.files if item.path == path)
                importer.record_file(data, file_sha256(path), os.path.getsize(path))
            else:
                importer.mark_energy_rules(file_sha256(path))
        summary = importer.summary()
        summary.update(
            {
                "ok": bool(paths) and not importer.enrich_failed,
                "refused": given - len(paths),
                "duplicates": len(paths) - len(fresh),
                "files_imported": len(fresh),
                "reconciled": reconciled,
                "vin": every.vin or vin,
            }
        )
        logged = {key: value for key, value in summary.items() if key != "reconciled"}
        _LOGGER.info("export import complete: %s", json.dumps(logged, default=str)[:800])
        return summary
    finally:
        importer.store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zips", nargs="*", help="export zip paths")
    parser.add_argument("--database-url", default=os.environ.get("XPENGMATE_DATABASE_URL", ""))
    parser.add_argument("--vin", default=os.environ.get("XPENG_VIN", ""))
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report the drive edges the export would move, roll them back, import nothing"
        " (the schema preparation still commits)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    paths = args.zips or [
        item
        for item in os.environ.get("XPENG_EXPORT_ZIPS", "").split(os.pathsep)
        if item
    ]
    if not paths:
        print("no export zips given", file=sys.stderr)
        return 2
    if not args.database_url or not args.vin:
        print("XPENGMATE_DATABASE_URL and XPENG_VIN are required", file=sys.stderr)
        return 2
    summary = import_exports(args.database_url, args.vin, paths, args.dry_run)
    print(json.dumps(summary, indent=2, default=str))
    # A single line the service can find unambiguously in the log stream.
    print("EXPORT_IMPORT_SUMMARY " + json.dumps(summary, default=str))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
