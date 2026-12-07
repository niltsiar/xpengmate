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
  end

  def down do
    execute "ALTER TABLE xpengmate_battery DROP COLUMN source"
  end
end
