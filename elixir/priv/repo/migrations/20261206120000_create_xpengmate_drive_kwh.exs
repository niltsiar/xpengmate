defmodule TeslaMate.Repo.Migrations.CreateXpengmateDriveKwh do
  use Ecto.Migration

  # This migration owns every fork table that another process reads.
  def up do
    # xpengmate_drive_energy holds the energy the history service measured
    # from an export; installs that ran it already have the table with data.
    execute """
    CREATE TABLE IF NOT EXISTS xpengmate_drive_energy (
        drive_id             integer          PRIMARY KEY REFERENCES drives (id) ON DELETE CASCADE,
        energy_used_kwh      double precision NOT NULL,
        energy_recovered_kwh double precision NOT NULL
    )
    """

    execute """
    ALTER TABLE xpengmate_drive_energy
        ADD COLUMN IF NOT EXISTS soc_start smallint,
        ADD COLUMN IF NOT EXISTS soc_end   smallint,
        ADD COLUMN IF NOT EXISTS coverage  real
    """

    execute """
    CREATE TABLE IF NOT EXISTS xpengmate_battery (
        car_id     smallint         PRIMARY KEY REFERENCES cars (id) ON DELETE CASCADE,
        usable_kwh double precision NOT NULL,
        updated_at timestamp        NOT NULL DEFAULT now()
    )
    """

    # The energy of each drive from the first source that applies: measured,
    # SoC drop x usable capacity, range drop x efficiency. net_kwh_known is
    # NULL for a soc drive with a SoC drop below 3 (the integer SoC is too
    # coarse for one drive) and for a range drive with a range drop of 0; the
    # totals read net_kwh. capacity_kwh is the energy per 100% SoC drop of a
    # measured drive with a positive net energy, a SoC drop of 5 or more and
    # an export coverage of 0.98 or more. The view reads drives (id, car_id,
    # start_position_id, end_position_id, start/end_rated_range_km,
    # start/end_ideal_range_km), positions (id, battery_level), cars (id,
    # efficiency) and settings (preferred_range).
    # Postgres refuses ALTER COLUMN TYPE on a column a view reads: a migration
    # that alters one of them must drop this view and create it again.
    execute """
    CREATE OR REPLACE VIEW xpengmate_drive_kwh AS
    SELECT
        v.*,
        CASE
            WHEN v.source = 'measured' THEN v.net_kwh
            WHEN v.source = 'soc' AND v.soc_start - v.soc_end >= 3 THEN v.net_kwh
            WHEN v.source = 'range' AND v.net_kwh <> 0 THEN v.net_kwh
        END AS net_kwh_known,
        CASE WHEN v.source = 'measured'
            AND v.net_kwh > 0
            AND v.soc_start - v.soc_end >= 5
            AND v.coverage >= 0.98
            THEN v.net_kwh * 100 / (v.soc_start - v.soc_end)
        END AS capacity_kwh
    FROM (
        SELECT
            k.drive_id,
            k.car_id,
            CASE k.source
                WHEN 'measured' THEN k.energy_used_kwh - k.energy_recovered_kwh
                WHEN 'soc' THEN GREATEST(k.start_level - k.end_level, 0) * k.usable_kwh / 100.0
                WHEN 'range' THEN GREATEST(k.range_drop, 0) * k.efficiency
            END AS net_kwh,
            k.energy_used_kwh AS discharged_kwh,
            k.energy_recovered_kwh AS regen_kwh,
            CASE WHEN k.soc_start IS NOT NULL AND k.soc_end IS NOT NULL
                THEN k.soc_start ELSE k.start_level END AS soc_start,
            CASE WHEN k.soc_start IS NOT NULL AND k.soc_end IS NOT NULL
                THEN k.soc_end ELSE k.end_level END AS soc_end,
            k.coverage,
            k.source
        FROM (
            SELECT
                d.id AS drive_id,
                d.car_id,
                e.energy_used_kwh,
                e.energy_recovered_kwh,
                e.soc_start,
                e.soc_end,
                e.coverage,
                sp.battery_level AS start_level,
                ep.battery_level AS end_level,
                b.usable_kwh,
                r.range_drop,
                c.efficiency,
                CASE
                    WHEN e.drive_id IS NOT NULL THEN 'measured'
                    WHEN b.car_id IS NOT NULL
                        AND sp.battery_level IS NOT NULL
                        AND ep.battery_level IS NOT NULL THEN 'soc'
                    WHEN r.range_drop IS NOT NULL AND c.efficiency IS NOT NULL THEN 'range'
                END AS source
            FROM drives d
            LEFT JOIN cars c ON c.id = d.car_id
            LEFT JOIN xpengmate_drive_energy e ON e.drive_id = d.id
            LEFT JOIN xpengmate_battery b ON b.car_id = d.car_id
            LEFT JOIN positions sp ON sp.id = d.start_position_id
            LEFT JOIN positions ep ON ep.id = d.end_position_id
            CROSS JOIN LATERAL (
                SELECT CASE WHEN (SELECT preferred_range FROM settings LIMIT 1) = 'ideal'
                    THEN d.start_ideal_range_km - d.end_ideal_range_km
                    ELSE d.start_rated_range_km - d.end_rated_range_km
                END AS range_drop
            ) r
        ) k
    ) v
    """
  end

  def down do
    # xpengmate_drive_energy and its columns stay: they hold measured data.
    execute "DROP VIEW xpengmate_drive_kwh"
    execute "DROP TABLE xpengmate_battery"
  end
end
