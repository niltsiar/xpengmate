defmodule TeslaMate.Vehicles.Vehicle.ChargingSyncTest do
  use TeslaMate.VehicleCase, async: false

  import ExUnit.CaptureLog

  alias TeslaMate.Vehicles.Vehicle.Summary
  alias TeslaMate.{Log, Repo}
  alias TeslaMate.Log.{ChargingProcess, Drive}

  @log_opts format: "[$level] $message\n",
            colors: [enabled: false]

  @tag :capture_log
  test "handles invalid charge data", %{test: name} do
    %{eid: eid} = car = car_fixture()
    now_ts = DateTime.utc_now() |> DateTime.to_unix(:millisecond)

    events = [
      {:ok, online_event(now_ts)},
      {:ok,
       online_event(now_ts + 1,
         drive_state: %{timestamp: now_ts + 1, latitude: 0.0, longitude: 0.0}
       )},
      {:ok, charging_event(now_ts + 2, "Charging", 0.1, range: nil)},
      {:ok, charging_event(now_ts + 3, "Charging", 0.1, range: nil)},
      {:ok, charging_event(now_ts + 4, "Charging", 0.2, range: 10)}
    ]

    assert capture_log(@log_opts, fn ->
             :ok = start_vehicle(name, events, car: car, log: false, locations: false)

             true =
               name
               |> Process.whereis()
               |> Process.link()

             assert_receive {ApiMock, {:stream, ^eid, _}}
             assert_receive {:pubsub, {:broadcast, _, _, %Summary{state: :online}}}
             assert_receive {:pubsub, {:broadcast, _, _, %Summary{state: :charging}}}
             assert_receive {:pubsub, {:broadcast, _, _, %Summary{state: :charging}}}
             assert_receive {:"$websockex_cast", :disconnect}

             refute_receive _
           end) =~
             """
             [warning] Invalid charge data: %{ideal_battery_range_km: [\"can't be blank\"]}
             """
  end

  # The database holds what a vehicle process that stopped in the middle of a
  # charge leaves behind: an open charging process, last charged at `last_ts`.
  describe "a charging process left open by a restart" do
    @describetag :capture_log

    setup do
      car = car_fixture()
      last_ts = DateTime.to_unix(DateTime.utc_now(), :millisecond) - 5 * 60_000
      start_ts = last_ts - 60 * 60_000

      {:ok, cproc} =
        Log.start_charging_process(
          car,
          %{date: date(start_ts), latitude: 0.0, longitude: 0.0, odometer: 1609.344},
          date(start_ts)
        )

      for {ts, kwh, range} <- [{start_ts, 0.0, 100}, {last_ts, 4.0, 120}] do
        {:ok, _} =
          Log.insert_charge(cproc, %{
            date: date(ts),
            charge_energy_added: kwh,
            charger_power: 4,
            ideal_battery_range_km: range
          })
      end

      %{car: car, cproc: cproc, last_ts: last_ts, start_ts: start_ts}
    end

    test "is continued and completed as one charge", %{test: name} = ctx do
      now_ts = ctx.last_ts + 3 * 60_000

      run(name, ctx.car, [
        charge(now_ts, "Charging", 4.0),
        charge(now_ts + 20_000, "Charging", 4.1),
        charge(now_ts + 40_000, "Complete", 4.2)
      ])

      assert [cproc] = eventually(&closed?/1)
      assert cproc.id == ctx.cproc.id
      assert cproc.start_date == date(ctx.start_ts)
      assert cproc.end_date == date(now_ts + 40_000)
      assert Decimal.equal?(cproc.charge_energy_added, "4.2")
      assert length(cproc.charges) == 5
    end

    test "is continued if the car first sends no charging state, a stopped charge or no session energy",
         %{test: name} = ctx do
      now_ts = ctx.last_ts + 3 * 60_000

      run(name, ctx.car, [
        charge(now_ts, nil, nil),
        charge(now_ts + 10_000, "Stopped", nil),
        charge(now_ts + 20_000, "Charging", nil),
        charge(now_ts + 40_000, "Charging", 4.1)
      ])

      assert [%{end_date: nil, charges: [_, _, _]}] =
               eventually(fn [cproc | _] -> length(cproc.charges) == 3 end)
    end

    test "is continued after the car was asleep in the middle of the charge",
         %{test: name} = ctx do
      now_ts = ctx.last_ts + 3 * 60_000

      run(name, ctx.car, [
        charge(now_ts, "Charging", 4.1),
        %TeslaApi.Vehicle{state: "asleep"},
        charge(now_ts + 60_000, "Charging", 4.2)
      ])

      assert [%{end_date: nil, charges: [_, _, _, _]}] =
               eventually(fn [cproc | _] -> length(cproc.charges) == 4 end)
    end

    test "is continued if the charging state goes missing in the middle of the charge",
         %{test: name} = ctx do
      now_ts = ctx.last_ts + 3 * 60_000

      run(name, ctx.car, [
        charge(now_ts, "Charging", 4.1),
        charge(now_ts + 20_000, nil, nil),
        charge(now_ts + 40_000, "Charging", 4.2)
      ])

      assert [%{end_date: nil, charges: [_, _, _, _]}] =
               eventually(fn [cproc | _] -> length(cproc.charges) == 4 end)
    end

    test "is closed before a drive that starts while the charging state is missing",
         %{test: name} = ctx do
      now_ts = ctx.last_ts + 3 * 60_000

      run(name, ctx.car, [
        charge(now_ts, "Charging", 4.1),
        drive_event(now_ts + 20_000, "D", 10)
      ])

      assert [%{charges: [_, _, _]} = cproc] = eventually(&closed?/1)
      assert cproc.end_date == date(now_ts)
      assert eventually(fn _ -> Repo.aggregate(Drive, :count) == 1 end)
    end

    test "is not continued by a new charge that sends its session energy late",
         %{test: name} = ctx do
      now_ts = ctx.last_ts + 3 * 60_000

      run(name, ctx.car, [
        charge(now_ts, "Charging", nil),
        charge(now_ts + 20_000, "Charging", 0.1)
      ])

      assert [%{charges: [_, _]} = old, %{end_date: nil}] = eventually(&(length(&1) == 2))
      assert old.end_date == date(ctx.last_ts)
    end

    for {what, minutes, kwh, odometer} <- [
          {"the session energy dropped", 3, 0.5, 1000},
          {"the car has moved", 3, 4.1, 1001},
          {"more than an hour has passed", 61, 4.1, 1000}
        ] do
      test "is closed with its last charge if #{what}", %{test: name} = ctx do
        now_ts = ctx.last_ts + unquote(minutes) * 60_000

        run(name, ctx.car, [charge(now_ts, "Charging", unquote(kwh), unquote(odometer))])

        assert [old, new] = eventually(&(length(&1) == 2))
        assert old.id == ctx.cproc.id
        assert old.end_date == date(ctx.last_ts)
        assert Decimal.equal?(old.charge_energy_added, 4)
        assert %{end_date: nil, charges: [_]} = new
        assert new.start_date == date(now_ts)
      end
    end

    for {what, polls} <- [
          {"reports Complete", [{1, "Complete"}]},
          {"reports Disconnected", [{1, "Disconnected"}]},
          {"unplugs after a stop", [{1, "Stopped"}, {2, "Disconnected"}]},
          {"stays stopped for more than an hour", [{1, "Stopped"}, {61, "Stopped"}]}
        ] do
      test "is closed with its last charge if the car #{what}", %{test: name} = ctx do
        polls =
          for {min, state} <- unquote(polls), do: charge(ctx.last_ts + min * 60_000, state, nil)

        run(name, ctx.car, polls)

        assert [cproc] = eventually(&closed?/1)
        assert cproc.end_date == date(ctx.last_ts)
        assert length(cproc.charges) == 2
      end
    end

    for {state, minutes, closed?} <- [
          {"asleep", 61, true},
          {"offline", 61, true},
          {"asleep", 50, false}
        ] do
      test "is #{if closed?, do: "closed", else: "kept open"} if the car is #{state} #{minutes} min after its last charge",
           %{test: name} = ctx do
        # setup leaves the last charge 5 min old
        shift = [minute: 5 - unquote(minutes)]

        for charge <- Repo.all(Log.Charge) do
          charge
          |> Ecto.Changeset.change(date: DateTime.shift(charge.date, shift))
          |> Repo.update!()
        end

        vehicle = %TeslaApi.Vehicle{state: unquote(state)}

        :ok =
          start_vehicle(name, List.duplicate({:ok, vehicle}, 5) ++ [held({:ok, vehicle})],
            car: ctx.car,
            log: false,
            locations: false
          )

        assert_receive :continue?, 1000

        assert [cproc] = ChargingProcess |> Repo.all()
        last_date = DateTime.shift(date(ctx.last_ts), shift)
        assert cproc.end_date == if(unquote(closed?), do: last_date)
      end
    end

    test "is closed before a drive starts", %{test: name} = ctx do
      run(name, ctx.car, [drive_event(ctx.last_ts + 60_000, "D", 10)])

      assert [cproc] = eventually(&closed?/1)
      assert cproc.end_date == date(ctx.last_ts)
      assert eventually(fn _ -> Repo.aggregate(Drive, :count) == 1 end)
    end

    test "is not touched by an import", %{test: name} = ctx do
      run(name, ctx.car, [charge(ctx.last_ts + 60_000, "Charging", 4.1)], import?: true)

      assert [old, _new] = eventually(&(length(&1) == 2))
      assert %{end_date: nil, charges: [_, _]} = old
    end
  end

  # No restart: the vehicle process waits in the middle of a charge.
  describe "a silence in the middle of a charge" do
    @describetag :capture_log

    setup do
      %{car: car_fixture(), ts: DateTime.to_unix(DateTime.utc_now(), :millisecond)}
    end

    for {what, state, kwh, odometer} <- [
          {"the session energy dropped", "Charging", 0.5, 1000},
          {"the car has moved", "Charging", 4.2, 1001}
        ] do
      test "ends the charging process if #{what}", %{test: name, car: car, ts: ts} do
        last_ts = ts + 20_000
        next_ts = last_ts + 30 * 60_000

        run(name, car, [
          charge(ts, "Charging", 4.0),
          charge(last_ts, "Charging", 4.1),
          charge(next_ts, unquote(state), unquote(kwh), unquote(odometer))
        ])

        assert [old, new] = eventually(&(length(&1) == 2))
        assert old.end_date == date(last_ts)
        assert Decimal.equal?(old.charge_energy_added, "0.1")
        assert %{end_date: nil, charges: [_]} = new
        assert new.start_date == date(next_ts)
      end
    end

    test "ends the charging process if the new session energy arrives late",
         %{test: name, car: car, ts: ts} do
      next_ts = ts + 30 * 60_000

      run(name, car, [
        charge(ts, "Charging", 4.0),
        charge(next_ts, "Charging", nil),
        charge(next_ts + 20_000, "Charging", 0.5)
      ])

      assert [%{charges: [_]} = old, %{end_date: nil}] = eventually(&(length(&1) == 2))
      assert old.end_date == date(ts)
    end

    test "leaves out the end of a charge it hides", %{test: name, car: car, ts: ts} do
      run(name, car, [
        charge(ts, "Charging", 4.0),
        charge(ts + 20_000, "Charging", 4.1),
        charge(ts + 30 * 60_000, "Complete", 0.5)
      ])

      assert [cproc] = eventually(&match?([%{end_date: %DateTime{}}], &1))
      assert cproc.end_date == date(ts + 20_000)
    end

    test "keeps the final energy of a charge that ended in it before the car moved",
         %{test: name, car: car, ts: ts} do
      run(name, car, [
        charge(ts, "Charging", 4.0),
        charge(ts + 30 * 60_000, "Disconnected", 9.0, 1001)
      ])

      assert [cproc] = eventually(&match?([%{end_date: %DateTime{}}], &1))
      assert Decimal.equal?(cproc.charge_energy_added, "5.0")
    end

    test "stays in the charging process of the same charge", %{test: name, car: car, ts: ts} do
      run(name, car, [
        charge(ts, "Charging", 4.0),
        charge(ts + 90 * 60_000, "Charging", 9.0),
        charge(ts + 91 * 60_000, "Complete", 9.1)
      ])

      assert [cproc] = eventually(&match?([%{end_date: %DateTime{}}], &1))
      assert cproc.end_date == date(ts + 91 * 60_000)
      assert Decimal.equal?(cproc.charge_energy_added, "5.1")
    end
  end

  defp run(name, car, events, opts \\ []) do
    events = Enum.map(events, &{:ok, &1}) ++ [fn -> Process.sleep(10_000) end]
    opts = [car: car, log: false, locations: false] ++ opts

    :ok = start_vehicle(name, [{:ok, %TeslaApi.Vehicle{state: "online"}} | events], opts)
  end

  defp charge(ts, state, kwh, odometer_miles \\ 1000) do
    event = charging_event(ts, state, kwh, range: 80)
    put_in(event.vehicle_state.odometer, odometer_miles)
  end

  defp eventually(condition, attempts \\ 100) do
    cprocs = ChargingProcess |> order_by(:start_date) |> Repo.all() |> Repo.preload(:charges)

    cond do
      condition.(cprocs) -> cprocs
      attempts == 0 -> flunk("condition not met: #{inspect(cprocs, pretty: true)}")
      true -> Process.sleep(20) && eventually(condition, attempts - 1)
    end
  end

  defp closed?([cproc | _]), do: cproc.end_date != nil

  defp date(ts), do: ts |> DateTime.from_unix!(:millisecond) |> DateTime.add(0, :microsecond)

  defp car_fixture(attrs \\ %{}) do
    {:ok, car} =
      attrs
      |> Enum.into(%{
        efficiency: 0.153,
        eid: 13442,
        model: "S",
        vid: 13442,
        name: "foo",
        trim_badging: "P100D",
        vin: "13412345F"
      })
      |> Log.create_car()

    car
  end
end
