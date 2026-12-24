defmodule TeslaMate.Repo.Migrations.QueueDrivesWithoutTerrainElevation do
  use Ecto.Migration

  # The stream positions that a car without elevation sent got none so far.
  # Terrain looks only at the drives of the last 10 days and at this queue.
  def up do
    execute """
    INSERT INTO terrain_elevation_queue (drive_id)
    SELECT id FROM drives d
    WHERE end_date IS NOT NULL AND EXISTS (
      SELECT FROM positions p
      WHERE p.drive_id = d.id AND p.odometer IS NOT NULL
        AND p.ideal_battery_range_km IS NULL AND p.elevation IS NULL
    )
    ON CONFLICT DO NOTHING
    """
  end

  def down, do: :ok
end
