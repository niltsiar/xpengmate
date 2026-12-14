defmodule TeslaMate.Repo.Migrations.AddXpengmateBatterySource do
  use Ecto.Migration

  # 'setting' is the usable capacity the owner set; 'measured' is the history
  # service's capacity from the export drives, which Battery Health must not
  # read as the capacity when new.
  def up do
    execute """
    ALTER TABLE xpengmate_battery
        ADD COLUMN source text NOT NULL DEFAULT 'setting'
            CONSTRAINT xpengmate_battery_source_check CHECK (source IN ('setting', 'measured'))
    """

    # Usable (now) of Battery Health and the measured capacity of the history
    # service: sum(net_kwh) x 100 / sum(SoC drop) over the latest 100 drives of
    # each car with a capacity_kwh. capacity_kwh never reads xpengmate_battery,
    # which the history service fills from this view.
    # A migration that drops xpengmate_drive_kwh must drop this view first.
    execute """
    CREATE VIEW xpengmate_capacity_now AS
    SELECT
        car_id,
        sum(net_kwh) * 100 / sum(soc_start - soc_end) AS capacity_kwh,
        count(*) AS drives
    FROM (
        SELECT
            k.car_id,
            k.net_kwh,
            k.soc_start,
            k.soc_end,
            row_number() OVER (PARTITION BY k.car_id ORDER BY d.start_date DESC, d.id DESC) AS n
        FROM xpengmate_drive_kwh k
        INNER JOIN drives d ON d.id = k.drive_id
        WHERE k.capacity_kwh IS NOT NULL
    ) recent
    WHERE n <= 100
    GROUP BY car_id
    """
  end

  def down do
    execute "DROP VIEW xpengmate_capacity_now"
    execute "ALTER TABLE xpengmate_battery DROP COLUMN source"
  end
end
