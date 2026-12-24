defmodule TeslaMate.Grafana.DashboardQueryPlansTest do
  @moduledoc """
  Runs every dashboard query against the migrated schema. Variables and macros
  are filled from the dashboard JSON the way Grafana fills them, so a query that
  names a missing column, view or function fails here.
  """

  use TeslaMate.DataCase, async: true

  alias TeslaMate.{Locations, Log}

  @dashboard_directory Path.expand("../../../../grafana/dashboards", __DIR__)

  @time_from ~U[2026-01-01 00:00:00Z]
  @time_to ~U[2026-02-01 00:00:00Z]

  # Grafana fills query variables from the database, which is empty here. The
  # pg_stat_statements values are what their queries return on a database
  # without that extension, as the test database is.
  @query_variable_values %{
    "car_id" => "1",
    "temp_unit" => "C",
    "pressure_unit" => "bar",
    "base_url" => "http://localhost:4000",
    "aux" =>
      ~s({"MaxRangeNew": 450, "CurrentRange": 400, "UsableNew": 80, ) <>
        ~s("CurrentCapacity": 75, "RatedEfficiency": 15}),
    "determine_phases" => "3",
    "days_moving_average_percentiles" => "2",
    "exclude_formatted_string" => "(ARRAY[''])",
    "pg_stat_statements_enabled" => "0",
    "pg_stat_statements_count" => "SELECT NULL;",
    "pg_stat_statements_info_last_reset" => "SELECT NULL;",
    "pg_stat_statements_top_20_mean" => "SELECT NULL;",
    "pg_stat_statements_top_20_total" => "SELECT NULL;"
  }

  # These settings change column names in the SQL text, so every query runs
  # with each combination.
  @unit_variants for length_unit <- ~w(km mi),
                     preferred_range <- ~w(rated ideal),
                     do: %{
                       "length_unit" => length_unit,
                       "alternative_length_unit" => %{"km" => "m", "mi" => "ft"}[length_unit],
                       "preferred_range" => preferred_range
                     }

  @variable ~r/\$\{(\w+)(?::([\w:]+))?\}|\$(\w+)/
  @macro ~r/\$__(\w+)\(([^)]*)\)/

  test "every dashboard query plans against the migrated schema" do
    statements =
      for {path, dashboard} <- dashboards(),
          {target, sql} <- sql_targets(dashboard),
          units <- @unit_variants do
        label = "#{Path.relative_to(path, @dashboard_directory)} #{target}"
        {label, interpolate(sql, dashboard, units), units}
      end
      |> Enum.uniq_by(fn {label, sql, _units} -> {label, sql} end)

    assert statements != []

    failures =
      for {label, sql, units} <- statements, error = plan_error(sql) do
        "#{label} (#{units["length_unit"]}, #{units["preferred_range"]}): #{error}"
      end

    assert failures == []
  end

  test "net consumption and the measured capacity come from the drive energy" do
    car = car_fixture()
    Repo.query!("INSERT INTO xpengmate_battery (car_id, usable_kwh) VALUES ($1, 87.5)", [car.id])
    drive_fixture(car, 44, {9.3, 0.5})

    [[consumption]] = run_panel_target(car, "efficiency.json", "Ø Consumption (net)")
    aux = run_aux(car)

    assert_in_delta consumption, 20.0, 1.0e-9
    assert_in_delta aux["CurrentCapacity"], 88.0, 1.0e-9
    assert aux["UsableNew"] == 87.5
  end

  test "the capacity falls back to the charges only for a car without a battery row" do
    car = car_fixture()
    charge_fixture(car, {20, 70}, 45.0)

    aux = run_aux(car)

    assert_in_delta aux["CurrentCapacity"], 90.0, 1.0e-9
    assert_in_delta aux["UsableNew"], 90.0, 1.0e-9

    Repo.query!("INSERT INTO xpengmate_battery (car_id, usable_kwh) VALUES ($1, 87.5)", [car.id])

    assert %{"CurrentCapacity" => nil, "UsableNew" => 87.5} = run_aux(car)
  end

  test "the capacity by mileage falls back to the charges only without measured drives and a battery row" do
    car = car_fixture()
    charge_fixture(car, {20, 70}, 45.0)

    assert capacity_by_mileage(car) == [90.0, 90.0]

    Repo.query!("INSERT INTO xpengmate_battery (car_id, usable_kwh) VALUES ($1, 87.5)", [car.id])

    assert capacity_by_mileage(car) == []

    drive_fixture(car, 44, {9.3, 0.5})

    assert capacity_by_mileage(car) == [88.0, 88.0]

    Repo.query!("DELETE FROM xpengmate_battery WHERE car_id = $1", [car.id])

    assert capacity_by_mileage(car) == [88.0, 88.0]
  end

  test "the gross consumption counts the energy added by a charge without used energy" do
    car = car_fixture()
    drive_fixture(car, 44, {9.3, 0.5})
    charge_fixture(car, {20, 50}, 30.0, 33.0)
    charge_fixture(car, {20, 80}, 60.0)

    [[efficiency]] = run_panel_target(car, "efficiency.json", "Ø Consumption (gross)")
    [[overview]] = run_panel_target(car, "overview.json", "Ø Consumption (gross)")

    assert_in_delta efficiency, 20.0 * (33 + 60) / (30 + 60), 1.0e-9
    assert_in_delta overview, 200.0 * (33 + 60) / (30 + 60), 1.0e-9
  end

  test "the temperature efficiency has no speed for 0 minutes and no efficiency for net regen" do
    car = car_fixture()
    zero_minutes = drive_fixture(car, 2, {0.4, 0.0})
    net_regen = drive_fixture(car, 3, {1.0, 2.5})

    for {drive_id, duration_min, outside_temp} <- [{zero_minutes, 0, 10}, {net_regen, 6, 20}] do
      Repo.query!(
        "UPDATE drives SET duration_min = $2, outside_temp_avg = $3 WHERE id = $1",
        [drive_id, duration_min, outside_temp]
      )
    end

    assert [[_, nil, _, _, speed_regen], [_, efficiency, _, _, nil]] =
             run_panel_target(car, "efficiency.json", 2)

    assert_in_delta efficiency, 2 * 0.15 / 0.4, 1.0e-9
    assert Decimal.equal?(speed_regen, 30)
  end

  test "the consumption by time and by speed come from the drive energy" do
    car = car_fixture()

    for {distance, energy} <- [{50, {13.0, 0.5}}, {110, {24.0, 2.0}}] do
      drive_id = drive_fixture(car, distance, energy)

      Repo.query!(
        """
        UPDATE drives
        SET duration_min = 60, start_ideal_range_km = 400, end_ideal_range_km = 200,
          start_rated_range_km = 400, end_rated_range_km = 200
        WHERE id = $1
        """,
        [drive_id]
      )
    end

    assert [[_, trend, average]] =
             run_panel_target(car, "efficiency.json", "Efficiency Trend")

    assert_in_delta trend, 34.5 / 160 * 100, 1.0e-9
    assert_in_delta average, 34.5 / 160 * 100, 1.0e-9

    assert [[slow, slow_consumption, _, 1, 12.5], [fast, fast_consumption, _, 1, 22.0]] =
             run_panel_target(car, "efficiency.json", "Consumption by Speed")

    assert Decimal.equal?(slow, 40)
    assert Decimal.equal?(fast, 100)
    assert_in_delta slow_consumption, 25.0, 1.0e-9
    assert_in_delta fast_consumption, 20.0, 1.0e-9
  end

  test "the timeline parking energy needs no efficiency factor when the car moved 0.5 km or less" do
    car = car_fixture(nil)
    Repo.query!("INSERT INTO xpengmate_battery (car_id, usable_kwh) VALUES ($1, 80)", [car.id])

    positions_drive_fixture(car, 4.0, [
      {~U[2026-01-15 12:00:00Z], 70, 1000},
      {~U[2026-01-15 12:30:00Z], 66, 1020}
    ])

    positions_drive_fixture(car, 3.0, [
      {~U[2026-01-15 14:00:00Z], 63, 1020},
      {~U[2026-01-15 14:30:00Z], 60, 1040}
    ])

    positions_drive_fixture(car, 2.0, [
      {~U[2026-01-15 16:00:00Z], 58, 1040.3},
      {~U[2026-01-15 16:30:00Z], 55, 1050}
    ])

    positions_drive_fixture(car, 2.0, [
      {~U[2026-01-15 18:00:00Z], 53, 1051},
      {~U[2026-01-15 18:30:00Z], 50, 1060}
    ])

    {:ok, address} =
      Locations.create_address(%{
        display_name: "Home",
        osm_id: 1,
        osm_type: "way",
        latitude: 0.0,
        longitude: 0.0,
        raw: %{}
      })

    Repo.query!("UPDATE drives SET start_address_id = $1, end_address_id = $1", [address.id])

    [parking] =
      for %{"name" => "action_filter", "query" => actions} <-
            template_variables(dashboard("timeline.json")),
          action <- String.split(actions, ","),
          action =~ "Parking",
          do: action

    rows = run_panel_target(car, "timeline.json", 2, variables: %{"action_filter" => parking})

    assert [nil, nil, moved_little, not_moved] = Enum.map(rows, &Enum.at(&1, 13))
    assert_in_delta moved_little, (58 - 60) * 0.8, 1.0e-9
    assert_in_delta not_moved, (63 - 66) * 0.8, 1.0e-9
  end

  describe "the gross consumption of the shared query" do
    setup do
      car = car_fixture()
      Repo.query!("INSERT INTO xpengmate_battery (car_id, usable_kwh) VALUES ($1, 80)", [car.id])
      charge_fixture(car, {20, 70}, 45.0)
      %{car: car}
    end

    test "counts two drives back to back once each", %{car: car} do
      positions_drive_fixture(car, 4.0, [
        {~U[2026-01-15 12:00:00Z], 70, 1000},
        {~U[2026-01-15 12:30:00Z], 66, 1020}
      ])

      positions_drive_fixture(car, 3.0, [
        {~U[2026-01-15 12:30:00Z], 66, 1020},
        {~U[2026-01-15 13:00:00Z], 62, 1040}
      ])

      assert_gross_consumption(car, 4.0 + 3.0, 40)
    end

    test "counts the energy of a drive with one ranged position", %{car: car} do
      positions_drive_fixture(car, 4.0, [
        {~U[2026-01-15 12:00:00Z], 70, 1000},
        {~U[2026-01-15 12:30:00Z], 66, 1020}
      ])

      positions_drive_fixture(car, 3.0, [
        {~U[2026-01-15 14:00:00Z], 64, 1020, nil},
        {~U[2026-01-15 14:15:00Z], 62, 1030},
        {~U[2026-01-15 14:30:00Z], 60, 1040, nil}
      ])

      positions_drive_fixture(car, 2.0, [
        {~U[2026-01-15 16:00:00Z], 58, 1040},
        {~U[2026-01-15 16:30:00Z], 56, 1050}
      ])

      assert_gross_consumption(car, 4.0 + 3.0 + 2.0 + 4 * 0.8, 50)
    end

    test "counts a drive once when a position without a drive lies between its positions",
         %{car: car} do
      positions_drive_fixture(car, 4.0, [
        {~U[2026-01-15 12:00:00Z], 70, 1000},
        {~U[2026-01-15 12:05:00Z], 69, 1005},
        {~U[2026-01-15 12:07:00Z], 67, 1006},
        {~U[2026-01-15 12:30:00Z], 66, 1020}
      ])

      position_fixture(car, {~U[2026-01-15 12:06:00Z], 68, 1005})

      positions_drive_fixture(car, 3.0, [
        {~U[2026-01-15 14:00:00Z], 64, 1020},
        {~U[2026-01-15 14:30:00Z], 60, 1040}
      ])

      assert_gross_consumption(car, 4.0 + 3.0 + 2 * 0.8, 40)
    end

    test "counts the parked drain after a drive that ends at its start date", %{car: car} do
      positions_drive_fixture(car, 0.5, [
        {~U[2026-01-15 12:00:00Z], 70, 1000},
        {~U[2026-01-15 12:00:00Z], 69, 1001}
      ])

      positions_drive_fixture(car, 3.0, [
        {~U[2026-01-15 14:00:00Z], 66, 1001},
        {~U[2026-01-15 14:30:00Z], 62, 1021}
      ])

      assert_gross_consumption(car, 0.5 + 3.0 + 3 * 0.8, 21)
    end

    test "counts a drive that ends before its start date and the drive before it", %{car: car} do
      positions_drive_fixture(car, 4.0, [
        {~U[2026-01-15 12:00:00Z], 70, 1000},
        {~U[2026-01-15 12:30:00Z], 66, 1020}
      ])

      positions_drive_fixture(car, 3.0, [
        {~U[2026-01-15 14:00:00Z], 64, 1020},
        {~U[2026-01-15 14:30:00Z], 60, 1040}
      ])

      Repo.query!(
        "UPDATE drives SET end_date = '2026-01-15 11:00:00' WHERE start_date = '2026-01-15 14:00:00'"
      )

      assert_gross_consumption(car, 4.0 + 3.0 + 2 * 0.8, 40)
    end

    test "counts an open drive on positions by the SoC drop and the distance of its positions",
         %{car: car} do
      positions_drive_fixture(car, 4.0, [
        {~U[2026-01-15 12:00:00Z], 70, 1000},
        {~U[2026-01-15 12:30:00Z], 66, 1020}
      ])

      {:ok, open} = Log.start_drive(car, ~U[2026-01-15 14:00:00Z])

      for position <- [
            {~U[2026-01-15 14:00:00Z], 64, 1020},
            {~U[2026-01-15 14:15:00Z], 62, 1030},
            {~U[2026-01-15 14:30:00Z], 60, 1040}
          ],
          do: position_fixture(open, position)

      assert_gross_consumption(car, 4.0 + 6 * 0.8, 40, [:positions])
    end

    test "counts no energy for a charge that ends at its start date", %{car: car} do
      Repo.query!("UPDATE charging_processes SET start_date = end_date")

      positions_drive_fixture(car, 4.0, [
        {~U[2026-01-15 12:00:00Z], 70, 1000},
        {~U[2026-01-15 12:30:00Z], 66, 1020}
      ])

      assert_gross_consumption(car, 4.0, 20)
    end
  end

  test "a measured capacity is neither the capacity when new nor lets the charges measure it" do
    car = car_fixture()
    charge_fixture(car, {20, 70}, 45.0)

    Repo.query!(
      "INSERT INTO xpengmate_battery (car_id, usable_kwh, source) VALUES ($1, 85.0, 'measured')",
      [car.id]
    )

    aux = run_aux(car)
    assert aux["UsableNew"] == nil
    assert aux["CurrentCapacity"] == nil

    Repo.query!("UPDATE xpengmate_battery SET source = 'setting' WHERE car_id = $1", [car.id])

    assert run_aux(car)["UsableNew"] == 85.0
  end

  test "the cost per kWh of Statistics counts only the energy of the charges with a cost" do
    car = car_fixture()
    charge_fixture(car, {20, 50}, 30.0, 33.0)
    charge_fixture(car, {20, 80}, 60.0)
    Repo.query!("UPDATE charging_processes SET cost = NULL WHERE charge_energy_added = 60")

    assert [[_, _, _, _, used, added, used_with_cost, added_with_cost, _, cost, 2]] =
             run_panel_target(car, "statistics.json", 2, ref_id: "B")

    assert Enum.map([used, added, used_with_cost, added_with_cost, cost], &Decimal.to_float/1) ==
             [93.0, 90.0, 33.0, 30.0, 30.0]

    [panel] =
      for %{"id" => 2} = panel <- panels(dashboard("statistics.json")["panels"]), do: panel

    divisors =
      for %{"id" => "calculateField", "options" => %{"alias" => alias, "binary" => binary}} <-
            panel["transformations"],
          binary["left"]["matcher"]["options"] == "cost_charges",
          into: %{},
          do: {alias, binary["right"]["matcher"]["options"]}

    assert divisors == %{
             "avg_cost_kwh" => "sum_energy_used_with_cost_kwh",
             "avg_cost_added_kwh" => "sum_energy_added_with_cost_kwh"
           }
  end

  test "a drive of the history import, without positions and addresses, shows in Timeline and Drives" do
    car = car_fixture()
    drive_id = drive_fixture(car, 44, {9.3, 0.5})

    Repo.query!(
      "UPDATE drives SET end_date = '2026-01-15 11:00:00', duration_min = 60 WHERE id = $1",
      [drive_id]
    )

    [driving] =
      for %{"name" => "action_filter", "query" => actions} <-
            template_variables(dashboard("timeline.json")),
          action <- String.split(actions, ","),
          action =~ "Driving",
          do: action

    assert [_drive] =
             run_panel_target(car, "timeline.json", 2, variables: %{"action_filter" => driving})

    assert [row] =
             run_panel_target(car, "drives.json", 2,
               variables: %{"geofence" => "-1", "efficiency" => "slope-adjusted"}
             )

    assert_in_delta Enum.at(row, 19), 44 * 0.15 / 8.8, 1.0e-9
  end

  defp car_fixture(efficiency \\ 0.15) do
    {:ok, car} =
      Log.create_car(%{efficiency: efficiency, eid: 1, vid: 1, model: "G6", vin: "vin1"})

    car
  end

  defp drive_fixture(car, distance, {used, recovered}) do
    {:ok, drive} = Log.start_drive(car, ~U[2026-01-15 10:00:00Z])

    Repo.query!("UPDATE drives SET distance = $2 WHERE id = $1", [drive.id, distance])

    Repo.query!(
      """
      INSERT INTO xpengmate_drive_energy
        (drive_id, energy_used_kwh, energy_recovered_kwh, soc_start, soc_end, coverage)
      VALUES ($1, $2, $3, 80, 70, 1.0)
      """,
      [drive.id, used, recovered]
    )

    drive.id
  end

  defp charge_fixture(car, {start_level, end_level}, energy_added, energy_used \\ nil) do
    {:ok, charge} =
      Log.start_charging_process(
        car,
        %{date: ~U[2026-01-15 10:00:00Z], latitude: 0, longitude: 0},
        ~U[2026-01-15 10:00:00Z]
      )

    Repo.query!(
      """
      UPDATE charging_processes
      SET end_date = '2026-01-15 11:00:00', start_battery_level = $2, end_battery_level = $3,
          charge_energy_added = $4, cost = $4, charge_energy_used = $5
      WHERE id = $1
      """,
      [charge.id, start_level, end_level, energy_added, energy_used]
    )
  end

  # A drive over positions {date, battery level, odometer[, range]}, with
  # measured energy and the SoC of its first and last position.
  defp positions_drive_fixture(car, net_kwh, positions) do
    {:ok, drive} = Log.start_drive(car, positions |> hd() |> elem(0))
    [first | _] = rows = Enum.map(positions, &position_fixture(drive, &1))
    last = List.last(rows)

    Repo.query!(
      """
      UPDATE drives d
      SET end_date = e.date, start_position_id = s.id, end_position_id = e.id,
          start_km = s.odometer, end_km = e.odometer, distance = e.odometer - s.odometer
      FROM positions s, positions e
      WHERE d.id = $1 AND s.id = $2 AND e.id = $3
      """,
      [drive.id, first.id, last.id]
    )

    Repo.query!(
      """
      INSERT INTO xpengmate_drive_energy
        (drive_id, energy_used_kwh, energy_recovered_kwh, soc_start, soc_end, coverage)
      SELECT $1, $2, 0, s.battery_level, e.battery_level, 1.0
      FROM positions s, positions e
      WHERE s.id = $3 AND e.id = $4
      """,
      [drive.id, net_kwh, first.id, last.id]
    )
  end

  defp position_fixture(drive_or_car, {date, level, odometer}),
    do: position_fixture(drive_or_car, {date, level, odometer, level * 5.0})

  defp position_fixture(drive_or_car, {date, level, odometer, range}) do
    {:ok, position} =
      Log.insert_position(drive_or_car, %{
        date: date,
        latitude: 0.0,
        longitude: 0.0,
        battery_level: level,
        odometer: odometer,
        ideal_battery_range_km: range,
        rated_battery_range_km: range
      })

    position
  end

  # The shared query runs on drive and charge events for a month, and on
  # positions for a day (Trip, Charging Stats) or with high precision
  # (Statistics). The charge of the setup costs 1 per kWh.
  defp assert_gross_consumption(car, kwh, km, paths \\ [:events, :positions]) do
    day = {~U[2026-01-15 00:00:00Z], ~U[2026-01-16 00:00:00Z]}

    actual =
      for {label, time_range} <- [events: {@time_from, @time_to}, positions: day],
          label in paths,
          {file, panel} <- [{"trip.json", 32}, {"charging-stats.json", 26}],
          into: %{} do
        value =
          case run_panel_target(car, file, panel, time_range: time_range) do
            [[_metric, total, _consumption]] -> total
            [[cost_per_100]] -> cost_per_100
          end

        {{file, label}, Float.round(value, 9)}
      end

    actual =
      for {label, high_precision} <- [events: "0", positions: "1"],
          label in paths,
          into: actual do
        [[_from, _to, _display, _date, consumption, false]] =
          run_panel_target(car, "statistics.json", 2,
            ref_id: "D",
            variables: %{"high_precision" => high_precision}
          )

        {{"statistics.json", label}, Float.round(consumption, 9)}
      end

    expected = %{
      {"trip.json", :events} => Float.round(kwh, 9),
      {"trip.json", :positions} => Float.round(kwh, 9),
      {"charging-stats.json", :events} => Float.round(kwh / km * 100, 9),
      {"charging-stats.json", :positions} => Float.round(kwh / km * 100, 9),
      {"statistics.json", :events} => Float.round(kwh * 1000 / km, 9),
      {"statistics.json", :positions} => Float.round(kwh * 1000 / km, 9)
    }

    assert actual == Map.filter(expected, fn {{_file, label}, _value} -> label in paths end)
  end

  defp capacity_by_mileage(car) do
    for ref_id <- ["Projected Range", "Median"],
        [_odometer, kwh, _date] <-
          run_panel_target(car, "battery-health.json", 28, ref_id: ref_id),
        do: Decimal.to_float(kwh)
  end

  defp run_panel_target(car, file, panel, opts \\ []) do
    dashboard = dashboard(file)
    ref_id = opts[:ref_id]

    [sql] =
      for p <- panels(dashboard["panels"]),
          panel in [p["id"], p["title"]],
          t <- p["targets"],
          ref_id in [nil, t["refId"]],
          do: t["rawSql"]

    run_interpolated(sql, dashboard, car, opts)
  end

  defp run_aux(car) do
    dashboard = dashboard("battery-health.json")
    [sql] = for %{"name" => "aux", "query" => sql} <- template_variables(dashboard), do: sql
    [[json]] = run_interpolated(sql, dashboard, car)
    Jason.decode!(json)
  end

  defp run_interpolated(sql, dashboard, car, opts \\ []) do
    units = @unit_variants |> hd() |> Map.put("car_id", to_string(car.id))
    %{rows: rows} = Repo.query!(interpolate(sql, dashboard, units, opts))
    rows
  end

  defp dashboard(file) do
    @dashboard_directory |> Path.join(file) |> File.read!() |> Jason.decode!()
  end

  defp dashboards do
    @dashboard_directory
    |> Path.join("**/*.json")
    |> Path.wildcard()
    |> Enum.map(&{&1, &1 |> File.read!() |> Jason.decode!()})
  end

  defp sql_targets(dashboard) do
    panel_targets =
      for panel <- panels(dashboard["panels"] || []),
          %{"rawSql" => sql} = target <- panel["targets"] || [] do
        {~s(panel #{panel["id"]} "#{panel["title"]}" refId #{target["refId"]}), sql}
      end

    variable_queries =
      for %{"type" => "query", "query" => query} = variable <- template_variables(dashboard) do
        {"variable #{variable["name"]}", if(is_map(query), do: query["rawSql"], else: query)}
      end

    panel_targets ++ variable_queries
  end

  defp panels(panels), do: Enum.flat_map(panels, &[&1 | panels(&1["panels"] || [])])

  defp template_variables(dashboard), do: get_in(dashboard, ["templating", "list"]) || []

  # Grafana interpolates variables in the frontend, then the Postgres backend
  # expands the $__ macros. A token neither step knows stays in the SQL.
  # The options :time_range ({from, to}) and :variables (name => value)
  # replace the dashboard defaults.
  defp interpolate(sql, dashboard, units, opts \\ []) do
    {from, to} = time_range = Keyword.get(opts, :time_range, {@time_from, @time_to})

    variables =
      for variable <- template_variables(dashboard),
          value = variable_value(variable, units),
          into: %{
            "__from" => {:time, from},
            "__to" => {:time, to},
            "__interval" => {"1h", "1h", false},
            "__timezone" => {"UTC", "UTC", false}
          },
          do: {variable["name"], value}

    overrides = Keyword.get(opts, :variables, %{})

    variables =
      for %{"name" => name} = variable <- template_variables(dashboard),
          value = overrides[name],
          into: variables,
          do: {name, {value, value, quoted?(variable)}}

    interpolated =
      Regex.replace(@variable, sql, fn token, braced, format, plain ->
        format_variable(variables[braced <> plain], format) || token
      end)

    Regex.replace(@macro, interpolated, fn token, name, args ->
      expand_macro(name, args, time_range) || token
    end)
  end

  # A custom "All" value is used unformatted.
  defp variable_value(%{"includeAll" => true, "allValue" => all}, _units)
       when all not in [nil, ""],
       do: {:all, all}

  defp variable_value(%{"type" => "custom"} = variable, _units) do
    options =
      for option <- String.split(variable["query"], ",") do
        case String.split(option, " : ", parts: 2) do
          [text, value] -> {String.trim(text), String.trim(value)}
          [value] -> {String.trim(value), String.trim(value)}
        end
      end

    current = get_in(variable, ["current", "value"])
    {text, value} = Enum.find(options, hd(options), fn {_text, value} -> value == current end)
    {value, text, quoted?(variable)}
  end

  defp variable_value(%{"type" => type} = variable, _units)
       when type in ~w(textbox interval switch) do
    value = get_in(variable, ["current", "value"]) || variable["query"]
    {value, value, false}
  end

  defp variable_value(%{"type" => "query", "name" => name} = variable, units) do
    case Map.merge(@query_variable_values, units) do
      %{^name => value} -> {value, value, quoted?(variable)}
      _ -> nil
    end
  end

  defp variable_value(_variable, _units), do: nil

  # The SQL datasource quotes the value of a multi-value or "All" variable.
  defp quoted?(variable), do: variable["multi"] == true or variable["includeAll"] == true

  defp format_variable({:time, time}, ""), do: to_string(DateTime.to_unix(time, :millisecond))
  defp format_variable({:time, time}, "date:seconds"), do: to_string(DateTime.to_unix(time))
  defp format_variable({:all, value}, _format), do: value
  defp format_variable({value, _text, true}, ""), do: sql_string(value)
  defp format_variable({value, _text, false}, ""), do: String.replace(value, "'", "''")
  defp format_variable({value, _text, _quoted}, format) when format in ~w(raw pipe), do: value
  defp format_variable({_value, text, _quoted}, "text"), do: text
  defp format_variable({value, _text, _quoted}, "sqlstring"), do: sql_string(value)
  defp format_variable(_variable, _format), do: nil

  defp sql_string(value), do: "'" <> String.replace(value, "'", "''") <> "'"

  defp expand_macro(name, args, {time_from, time_to}) do
    from = "'#{DateTime.to_iso8601(time_from)}'"
    to = "'#{DateTime.to_iso8601(time_to)}'"

    case {name, args |> String.split(",") |> Enum.map(&String.trim/1)} do
      {"time", [column]} -> ~s(#{column} AS "time")
      {"timeFilter", [column]} -> "#{column} BETWEEN #{from} AND #{to}"
      {"timeFrom", [""]} -> from
      {"timeTo", [""]} -> to
      {"unixEpochFrom", [""]} -> to_string(DateTime.to_unix(time_from))
      {"unixEpochTo", [""]} -> to_string(DateTime.to_unix(time_to))
      {"timeGroup", [column, interval | _]} -> time_group(column, interval)
      {"timeGroupAlias", [column, interval | _]} -> time_group(column, interval, ~s( AS "time"))
      _ -> nil
    end
  end

  defp time_group(column, interval, suffix \\ "") do
    with [_, count, unit] <- Regex.run(~r/^'?(\d+)([smhd])'?$/, interval) do
      seconds =
        String.to_integer(count) * %{"s" => 1, "m" => 60, "h" => 3600, "d" => 86_400}[unit]

      "floor(extract(epoch from #{column})/#{seconds})*#{seconds}" <> suffix
    end
  end

  defp plan_error(sql) do
    case Regex.scan(~r/\$\{?\w+/, sql) do
      [] ->
        # EXPLAIN cannot wrap SHOW, which only reads a setting.
        statement = if sql =~ ~r/^\s*show\b/i, do: sql, else: "EXPLAIN " <> sql

        case Repo.query(statement, [], mode: :savepoint) do
          {:ok, _plan} -> nil
          {:error, %Postgrex.Error{postgres: %{message: message}}} -> message
        end

      unresolved ->
        "unresolved #{unresolved |> List.flatten() |> Enum.uniq() |> Enum.join(", ")}"
    end
  end
end
