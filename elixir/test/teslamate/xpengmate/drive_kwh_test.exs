defmodule TeslaMate.XpengMate.DriveKwhTest do
  use TeslaMate.DataCase, async: true

  alias TeslaMate.Log

  defp car_fixture(vid, efficiency \\ 0.15) do
    {:ok, car} =
      Log.create_car(%{efficiency: efficiency, eid: vid, vid: vid, model: "G6", vin: "vin#{vid}"})

    car
  end

  defp battery_fixture(car, usable_kwh) do
    Repo.query!("INSERT INTO xpengmate_battery (car_id, usable_kwh) VALUES ($1, $2)", [
      car.id,
      usable_kwh
    ])
  end

  defp drive_fixture(car, opts) do
    {soc_start, soc_end} = Keyword.get(opts, :soc, {nil, nil})
    {rated_start, rated_end} = Keyword.get(opts, :rated, {nil, nil})
    {ideal_start, ideal_end} = Keyword.get(opts, :ideal, {nil, nil})

    {:ok, drive} = Log.start_drive(car, ~U[2026-12-06 10:00:00Z])
    start_pos = position_fixture(drive, "2026-12-06 10:00:00Z", soc_start)
    end_pos = position_fixture(drive, "2026-12-06 10:30:00Z", soc_end)

    Repo.query!(
      """
      UPDATE drives
      SET start_position_id = $2, end_position_id = $3,
          start_rated_range_km = $4, end_rated_range_km = $5,
          start_ideal_range_km = $6, end_ideal_range_km = $7
      WHERE id = $1
      """,
      [drive.id, start_pos.id, end_pos.id, rated_start, rated_end, ideal_start, ideal_end]
    )

    drive.id
  end

  defp position_fixture(drive, date, battery_level) do
    {:ok, position} =
      Log.insert_position(drive, %{
        date: date,
        latitude: 0.0,
        longitude: 0.0,
        battery_level: battery_level
      })

    position
  end

  defp energy_fixture(drive_id, used, recovered, soc \\ {nil, nil}, coverage \\ nil) do
    {soc_start, soc_end} = soc

    Repo.query!(
      """
      INSERT INTO xpengmate_drive_energy
        (drive_id, energy_used_kwh, energy_recovered_kwh, soc_start, soc_end, coverage)
      VALUES ($1, $2, $3, $4, $5, $6)
      """,
      [drive_id, used, recovered, soc_start, soc_end, coverage]
    )
  end

  defp set_ranges(drive_id, rated_start, rated_end) do
    Repo.query!(
      "UPDATE drives SET start_rated_range_km = $2, end_rated_range_km = $3 WHERE id = $1",
      [drive_id, rated_start, rated_end]
    )
  end

  defp set_preferred_range(range) do
    Repo.query!("UPDATE settings SET preferred_range = $1", [range])
  end

  defp kwh(drive_id) do
    %{columns: columns, rows: [row]} =
      Repo.query!("SELECT * FROM xpengmate_drive_kwh WHERE drive_id = $1", [drive_id])

    columns |> Enum.map(&String.to_atom/1) |> Enum.zip(row) |> Map.new()
  end

  defp capacity_drive(car, net_kwh, soc_drop, hours_ago) do
    drive_id = drive_fixture(car, [])
    energy_fixture(drive_id, net_kwh, 0.0, {80, 80 - soc_drop}, 1.0)
    start_date = NaiveDateTime.add(~N[2026-12-06 10:00:00], -hours_ago * 3600)
    Repo.query!("UPDATE drives SET start_date = $2 WHERE id = $1", [drive_id, start_date])
    drive_id
  end

  defp capacity_now(car) do
    %{rows: rows} =
      Repo.query!("SELECT capacity_kwh, drives FROM xpengmate_capacity_now WHERE car_id = $1", [
        car.id
      ])

    case rows do
      [[capacity_kwh, drives]] -> {capacity_kwh, drives}
      [] -> nil
    end
  end

  test "a drive with measured energy takes it, with the SoC pair of the energy row" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    drive_id = drive_fixture(car, soc: {80, 70}, rated: {300, 280})
    energy_fixture(drive_id, 5.0, 1.0, {81, 69}, 0.75)

    assert %{
             source: "measured",
             soc_start: 81,
             soc_end: 69,
             coverage: 0.75
           } = row = kwh(drive_id)

    assert_in_delta row.net_kwh, 4.0, 1.0e-9
  end

  test "a drive without measured energy takes the SoC drop times the usable capacity" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    drive_id = drive_fixture(car, soc: {80, 70}, rated: {300, 280})

    assert %{source: "soc", soc_start: 80, soc_end: 70} =
             row = kwh(drive_id)

    assert_in_delta row.net_kwh, 8.75, 1.0e-9
  end

  test "a drive without a battery row takes the range drop times the efficiency" do
    car = car_fixture(1, 0.15)
    drive_id = drive_fixture(car, rated: {300, 280})

    assert %{source: "range"} = row = kwh(drive_id)
    assert_in_delta row.net_kwh, 3.0, 1.0e-9
  end

  test "only the range source depends on the range columns" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    measured = drive_fixture(car, soc: {80, 70}, rated: {300, 280})
    energy_fixture(measured, 5.0, 1.0)
    soc = drive_fixture(car, soc: {80, 70}, rated: {300, 280})
    range = drive_fixture(car_fixture(2, 0.15), rated: {300, 280})

    for drive_id <- [measured, soc, range], do: set_ranges(drive_id, 300, 200)

    assert_in_delta kwh(measured).net_kwh, 4.0, 1.0e-9
    assert_in_delta kwh(soc).net_kwh, 8.75, 1.0e-9
    assert_in_delta kwh(range).net_kwh, 15.0, 1.0e-9
  end

  test "a measured drive without SoC on its energy row takes the SoC of its positions" do
    car = car_fixture(1)
    drive_id = drive_fixture(car, soc: {80, 70})
    energy_fixture(drive_id, 5.0, 1.0, {81, nil})

    assert %{source: "measured", soc_start: 80, soc_end: 70} = kwh(drive_id)
  end

  test "a drive with SoC but without a battery row falls to the range source" do
    car = car_fixture(1, 0.15)
    drive_id = drive_fixture(car, soc: {80, 70}, rated: {300, 280})

    assert %{source: "range", soc_start: 80, soc_end: 70} = row = kwh(drive_id)
    assert_in_delta row.net_kwh, 3.0, 1.0e-9
  end

  test "a SoC drop of 0 gives 0 kWh from the soc source" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    drive_id = drive_fixture(car, soc: {70, 70}, rated: {300, 280})

    assert %{source: "soc", net_kwh: +0.0} = kwh(drive_id)
  end

  test "a SoC rise gives 0 kWh from the soc source" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    drive_id = drive_fixture(car, soc: {70, 72}, rated: {300, 280})

    assert %{source: "soc", net_kwh: +0.0} = kwh(drive_id)
  end

  test "the known net energy is NULL for a soc drop below 3 and a range drop of 0" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    soc_zero = drive_fixture(car, soc: {70, 70})
    soc_two = drive_fixture(car, soc: {72, 70})
    soc_three = drive_fixture(car, soc: {73, 70})
    measured_one = drive_fixture(car, soc: {70, 69})
    energy_fixture(measured_one, 1.0, 0.5)
    measured_zero = drive_fixture(car, soc: {70, 70})
    energy_fixture(measured_zero, 1.0, 1.0)
    range_car = car_fixture(2, 0.15)
    range_one = drive_fixture(range_car, soc: {70, 69}, rated: {300, 290})
    range_zero = drive_fixture(range_car, rated: {300, 300})

    assert %{source: "soc", net_kwh: +0.0, net_kwh_known: nil} = kwh(soc_zero)
    assert %{source: "soc", net_kwh_known: nil} = row = kwh(soc_two)
    assert_in_delta row.net_kwh, 1.75, 1.0e-9
    assert_in_delta kwh(soc_three).net_kwh_known, 2.625, 1.0e-9
    assert %{source: "measured", net_kwh_known: 0.5} = kwh(measured_one)
    assert %{source: "measured", net_kwh_known: +0.0} = kwh(measured_zero)
    assert %{source: "range", net_kwh_known: 1.5} = kwh(range_one)
    assert %{source: "range", net_kwh: +0.0, net_kwh_known: nil} = kwh(range_zero)
  end

  test "the capacity needs a measured drive with a SoC drop of 5 or more, 98% coverage and a positive net energy" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    qualifying = drive_fixture(car, soc: {75, 70})
    energy_fixture(qualifying, 5.0, 0.5, {75, 70}, 1.0)
    small_drop = drive_fixture(car, soc: {74, 70})
    energy_fixture(small_drop, 4.0, 0.4, {74, 70}, 1.0)
    low_coverage = drive_fixture(car, soc: {80, 70})
    energy_fixture(low_coverage, 9.0, 0.0, {80, 70}, 0.97)
    negative_net = drive_fixture(car, soc: {80, 70})
    energy_fixture(negative_net, 0.0, 5.0, {80, 70}, 1.0)
    soc_source = drive_fixture(car, soc: {80, 70})

    assert_in_delta kwh(qualifying).capacity_kwh, 90.0, 1.0e-9
    assert %{source: "measured", capacity_kwh: nil} = kwh(small_drop)
    assert %{source: "measured", capacity_kwh: nil} = kwh(low_coverage)
    assert %{source: "measured", capacity_kwh: nil} = kwh(negative_net)
    assert %{source: "soc", capacity_kwh: nil} = kwh(soc_source)
  end

  test "a negative range drop gives 0 kWh" do
    car = car_fixture(1, 0.15)
    drive_id = drive_fixture(car, rated: {280, 300})

    assert %{source: "range", net_kwh: +0.0} = kwh(drive_id)
  end

  test "the preferred range picks the rated or the ideal range columns" do
    car = car_fixture(1, 0.15)
    drive_id = drive_fixture(car, rated: {300, 280}, ideal: {300, 260})

    set_preferred_range("rated")
    assert_in_delta kwh(drive_id).net_kwh, 3.0, 1.0e-9

    set_preferred_range("ideal")
    assert_in_delta kwh(drive_id).net_kwh, 6.0, 1.0e-9
  end

  test "a drive that no source applies to has no energy" do
    car = car_fixture(1)
    drive_id = drive_fixture(car, soc: {80, 70})

    assert %{source: nil, net_kwh: nil} = kwh(drive_id)
  end

  test "the capacity now of a car divides the summed energy by the summed SoC drop" do
    car = car_fixture(1)
    # 100 kWh and 90 kWh per 100%: the mean of the drives is 95, the sums give 92.
    capacity_drive(car, 5.0, 5, 1)
    capacity_drive(car, 18.0, 20, 2)
    small_drop = drive_fixture(car, [])
    energy_fixture(small_drop, 4.0, 0.0, {80, 76}, 1.0)
    other_car = car_fixture(2)
    capacity_drive(other_car, 6.0, 5, 1)

    assert {capacity, 2} = capacity_now(car)
    assert_in_delta capacity, 92.0, 1.0e-9
    assert {other, 1} = capacity_now(other_car)
    assert_in_delta other, 120.0, 1.0e-9
  end

  test "the capacity now reads only the latest 100 drives with a capacity" do
    car = car_fixture(1)
    capacity_drive(car, 10.0, 5, 101)
    for hours_ago <- 1..100, do: capacity_drive(car, 4.5, 5, hours_ago)

    assert {capacity, 100} = capacity_now(car)
    assert_in_delta capacity, 90.0, 1.0e-9
  end

  test "a car without a drive with a capacity has no capacity now" do
    car = car_fixture(1)
    battery_fixture(car, 87.5)
    drive_fixture(car, soc: {80, 70})

    assert capacity_now(car) == nil
  end

  test "the capacity of a drive does not depend on the battery row" do
    car = car_fixture(1)
    drive_id = capacity_drive(car, 9.0, 10, 1)
    without_row = {kwh(drive_id).capacity_kwh, capacity_now(car)}

    battery_fixture(car, 87.5)
    assert {kwh(drive_id).capacity_kwh, capacity_now(car)} == without_row

    Repo.query!(
      "UPDATE xpengmate_battery SET usable_kwh = 50.0, source = 'measured' WHERE car_id = $1",
      [car.id]
    )

    assert {kwh(drive_id).capacity_kwh, capacity_now(car)} == without_row
    assert_in_delta elem(without_row, 0), 90.0, 1.0e-9
  end
end
