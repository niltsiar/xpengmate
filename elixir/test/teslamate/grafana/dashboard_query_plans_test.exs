defmodule TeslaMate.Grafana.DashboardQueryPlansTest do
  @moduledoc """
  Runs every dashboard query against the migrated schema. Variables and macros
  are filled from the dashboard JSON the way Grafana fills them, so a query that
  names a missing column, view or function fails here.
  """

  use TeslaMate.DataCase, async: true

  alias TeslaMate.Log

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

    assert_in_delta run_aux(car)["CurrentCapacity"], 90.0, 1.0e-9

    Repo.query!("INSERT INTO xpengmate_battery (car_id, usable_kwh) VALUES ($1, 87.5)", [car.id])

    assert run_aux(car)["CurrentCapacity"] == nil
  end

  defp car_fixture do
    {:ok, car} = Log.create_car(%{efficiency: 0.15, eid: 1, vid: 1, model: "G6", vin: "vin1"})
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
  end

  defp charge_fixture(car, {start_level, end_level}, energy_added) do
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
          charge_energy_added = $4
      WHERE id = $1
      """,
      [charge.id, start_level, end_level, energy_added]
    )
  end

  defp run_panel_target(car, file, title) do
    dashboard = dashboard(file)

    [sql] =
      for p <- panels(dashboard["panels"]),
          p["title"] == title,
          t <- p["targets"],
          do: t["rawSql"]

    run_interpolated(sql, dashboard, car)
  end

  defp run_aux(car) do
    dashboard = dashboard("battery-health.json")
    [sql] = for %{"name" => "aux", "query" => sql} <- template_variables(dashboard), do: sql
    [[json]] = run_interpolated(sql, dashboard, car)
    Jason.decode!(json)
  end

  defp run_interpolated(sql, dashboard, car) do
    units = @unit_variants |> hd() |> Map.put("car_id", to_string(car.id))
    %{rows: rows} = Repo.query!(interpolate(sql, dashboard, units))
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
  defp interpolate(sql, dashboard, units) do
    variables =
      for variable <- template_variables(dashboard),
          value = variable_value(variable, units),
          into: %{
            "__from" => {:time, @time_from},
            "__to" => {:time, @time_to},
            "__interval" => {"1h", "1h", false},
            "__timezone" => {"UTC", "UTC", false}
          },
          do: {variable["name"], value}

    interpolated =
      Regex.replace(@variable, sql, fn token, braced, format, plain ->
        format_variable(variables[braced <> plain], format) || token
      end)

    Regex.replace(@macro, interpolated, fn token, name, args ->
      expand_macro(name, args) || token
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

  defp variable_value(%{"type" => type} = variable, _units) when type in ~w(textbox interval) do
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

  defp expand_macro(name, args) do
    from = "'#{DateTime.to_iso8601(@time_from)}'"
    to = "'#{DateTime.to_iso8601(@time_to)}'"

    case {name, args |> String.split(",") |> Enum.map(&String.trim/1)} do
      {"time", [column]} -> ~s(#{column} AS "time")
      {"timeFilter", [column]} -> "#{column} BETWEEN #{from} AND #{to}"
      {"timeFrom", [""]} -> from
      {"timeTo", [""]} -> to
      {"unixEpochFrom", [""]} -> to_string(DateTime.to_unix(@time_from))
      {"unixEpochTo", [""]} -> to_string(DateTime.to_unix(@time_to))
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
