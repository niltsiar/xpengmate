defmodule TeslaMateWeb.XpengMateLiveTest do
  use TeslaMateWeb.ConnCase

  import Mock

  alias TeslaMate.XpengMate.Client

  defp client_mock(dataact_status, exports_status \\ %{"running" => false, "imports" => []}) do
    {Client, [],
     [
       engine_status: fn -> {:error, "service unreachable"} end,
       history_status: fn -> {:error, "service unreachable"} end,
       exports_status: fn -> {:ok, exports_status} end,
       dataact_status: fn -> dataact_status end
     ]}
  end

  defp history_mock(config, test_pid) do
    {Client, [],
     [
       engine_status: fn -> {:error, "service unreachable"} end,
       history_status: fn -> {:ok, %{"configured" => false, "config" => config}} end,
       exports_status: fn -> {:ok, %{"running" => false, "imports" => []}} end,
       dataact_status: fn -> {:error, :not_configured} end,
       put_history_config: fn payload ->
         send(test_pid, {:history_config, payload})
         {:ok, %{}}
       end
     ]}
  end

  defp backlog(count, covered_until) do
    %{
      "running" => false,
      "imports" => [],
      "drives_without_export" => count,
      "export_covered_until" => covered_until
    }
  end

  defp find(html, selector), do: html |> Floki.parse_document!() |> Floki.find(selector)

  defp over_https(conn), do: put_req_header(conn, "x-forwarded-proto", "https")

  defp attrs(html, selector) do
    html |> find(selector) |> Enum.map(fn {_tag, attrs, _children} -> Map.new(attrs) end)
  end

  describe "export request" do
    test "hides the request form when dataact is not configured", %{conn: conn} do
      with_mocks [client_mock({:error, :not_configured})] do
        assert {:ok, _view, html} = live(over_https(conn), "/xpengmate")

        assert find(html, "#exports-form") != []
        assert find(html, "#export-request-form") == []
      end
    end

    test "shows the form and a status error when dataact is unreachable", %{conn: conn} do
      with_mocks [client_mock({:error, "service unreachable"})] do
        assert {:ok, _view, html} = live(over_https(conn), "/xpengmate")

        assert [_form] = find(html, "#export-request-form")
        assert html =~ "Export request status unavailable: service unreachable"
      end
    end

    test "a page loaded over HTTPS renders the form with a CSRF token in the first response",
         %{conn: conn} do
      with_mocks [client_mock({:ok, %{"state" => "idle"}})] do
        dead_html = conn |> over_https() |> get("/xpengmate") |> html_response(200)
        assert {:ok, _view, live_html} = live(over_https(conn), "/xpengmate")

        for html <- [dead_html, live_html] do
          assert [%{"action" => "/xpengmate/export-request", "method" => "post"}] =
                   attrs(html, "#export-request-form")

          assert [%{"type" => "hidden", "value" => token}] =
                   attrs(html, "#export-request-form input[name='_csrf_token']")

          assert token != ""

          assert [%{"type" => "email", "autocomplete" => "username"}] =
                   attrs(html, "#export-request-form input[name='email']")

          assert [%{"type" => "password", "autocomplete" => "current-password"}] =
                   attrs(html, "#export-request-form input[name='password']")
        end
      end
    end

    test "a page loaded over plain HTTP hides the form and asks for HTTPS", %{conn: conn} do
      with_mocks [client_mock({:ok, %{"state" => "idle"}})] do
        dead_html = conn |> get("/xpengmate") |> html_response(200)
        assert {:ok, _view, live_html} = live(conn, "/xpengmate")

        for html <- [dead_html, live_html] do
          assert find(html, "#export-request-form") == []
          assert html |> find("#export-request-https") |> Floki.text() =~ "over HTTPS"
        end
      end
    end

    test "shows the step of a running job and keeps one reload timer", %{conn: conn} do
      status = %{
        "state" => "running",
        "step" => "login",
        "message" => "logging in",
        "finished_at" => nil
      }

      with_mocks [client_mock({:ok, status})] do
        assert {:ok, view, html} = live(conn, "/xpengmate")

        assert [line] = find(html, "#export-request-status")
        assert Floki.text(line) =~ "running, step login, logging in"

        timer = refresh_timer(view)
        assert is_integer(Process.read_timer(timer))

        render_click(view, "refresh")
        assert refresh_timer(view) == timer
      end
    end
  end

  describe "drives without export data" do
    test "shows how many drives wait for an export, also without dataact", %{conn: conn} do
      with_mocks [client_mock({:error, :not_configured}, backlog(3, 1_772_870_400))] do
        assert {:ok, _view, html} = live(conn, "/xpengmate")

        text = html |> find("#drives-without-export") |> Floki.text()
        assert text =~ "3 drives without export data (exports cover until 2026-03-07 08:00)"
      end
    end

    test "shows no line when the count is unknown", %{conn: conn} do
      with_mocks [client_mock({:error, :not_configured}, backlog(nil, nil))] do
        assert {:ok, _view, html} = live(conn, "/xpengmate")

        assert find(html, "#drives-without-export") == []
      end
    end
  end

  describe "engine source form" do
    test "has no usable battery field and saves a payload without it", %{conn: conn} do
      test_pid = self()

      mock =
        {Client, [],
         [
           engine_status: fn -> {:error, "service unreachable"} end,
           history_status: fn -> {:error, "service unreachable"} end,
           exports_status: fn -> {:ok, %{"running" => false, "imports" => []}} end,
           dataact_status: fn -> {:error, :not_configured} end,
           put_engine_config: fn payload ->
             send(test_pid, {:engine_config, payload})
             {:ok, %{}}
           end
         ]}

      with_mocks [mock] do
        assert {:ok, view, html} = live(conn, "/xpengmate")

        assert find(html, "#source-form [name='source[usable_battery_kwh]']") == []

        view
        |> form("#source-form", source: %{vin: "L1NNSGHA0SB123456"})
        |> render_submit()

        assert_received {:engine_config, payload}
        assert payload == %{"source" => "ha", "vin" => "L1NNSGHA0SB123456"}
      end
    end
  end

  describe "an engine with the removed source saved" do
    test "shows the error of the engine and offers the provider source", %{conn: conn} do
      status = %{
        "source" => "xpeng",
        "last_error" => "The xpeng source was removed",
        "config" => %{"source" => "xpeng", "provider_url" => "http://ha:8200"}
      }

      mock =
        {Client, [],
         [
           engine_status: fn -> {:ok, status} end,
           history_status: fn -> {:error, "service unreachable"} end,
           exports_status: fn -> {:ok, %{"running" => false, "imports" => []}} end,
           dataact_status: fn -> {:error, :not_configured} end
         ]}

      with_mocks [mock] do
        assert {:ok, _view, html} = live(conn, "/xpengmate")

        assert html =~ "The xpeng source was removed"
        assert [%{"value" => "provider"}] = attrs(html, "#source-form option[selected]")

        assert [%{"value" => "http://ha:8200"}] =
                 attrs(html, "#source-form [name='source[provider_url]']")
      end
    end
  end

  describe "history form" do
    test "shows the stored usable capacity, or a blank field when none is stored", %{conn: conn} do
      for {config, shown} <- [{%{"usable_battery_kwh" => 80.0}, "80.0"}, {%{}, ""}] do
        with_mocks [history_mock(config, self())] do
          assert {:ok, _view, html} = live(conn, "/xpengmate")

          assert [%{"value" => ^shown}] =
                   attrs(html, "#history-form [name='history[usable_battery_kwh]']")
        end
      end
    end

    test "a blank usable capacity is sent as nil to clear it, other blank fields are dropped",
         %{conn: conn} do
      with_mocks [history_mock(%{"usable_battery_kwh" => 80.0}, self())] do
        assert {:ok, view, _html} = live(conn, "/xpengmate")

        for {typed, sent} <- [{"", nil}, {"  ", nil}, {"67.8", "67.8"}] do
          view
          |> form("#history-form", history: %{usable_battery_kwh: typed})
          |> render_submit()

          assert_received {:history_config, payload}
          assert payload == %{"mode" => "api", "usable_battery_kwh" => sent}
        end
      end
    end

    test "a blank capacity does not clear the stored one when the history config never loaded",
         %{conn: conn} do
      test_pid = self()

      mock =
        {Client, [],
         [
           engine_status: fn -> {:error, "service unreachable"} end,
           history_status: fn -> {:error, "service unreachable"} end,
           exports_status: fn -> {:ok, %{"running" => false, "imports" => []}} end,
           dataact_status: fn -> {:error, :not_configured} end,
           put_history_config: fn payload ->
             send(test_pid, {:history_config, payload})
             {:ok, %{}}
           end
         ]}

      with_mocks [mock] do
        assert {:ok, view, _html} = live(conn, "/xpengmate")

        for {typed, expected} <- [{"", :error}, {"  ", :error}, {"67.8", {:ok, "67.8"}}] do
          view
          |> form("#history-form", history: %{usable_battery_kwh: typed})
          |> render_submit()

          assert_received {:history_config, payload}
          assert Map.fetch(payload, "usable_battery_kwh") == expected
        end
      end
    end

    test "fills the form from the history service once it answers after an unreachable start",
         %{conn: conn} do
      {:ok, status} = Agent.start_link(fn -> {:error, "service unreachable"} end)

      mock =
        {Client, [],
         [
           engine_status: fn -> {:error, "service unreachable"} end,
           history_status: fn -> Agent.get(status, & &1) end,
           exports_status: fn -> {:ok, %{"running" => false, "imports" => []}} end,
           dataact_status: fn -> {:error, :not_configured} end
         ]}

      with_mocks [mock] do
        assert {:ok, view, _html} = live(conn, "/xpengmate")

        Agent.update(status, fn _ ->
          {:ok, %{"configured" => false, "config" => %{"usable_battery_kwh" => 80.0}}}
        end)

        html = render_click(view, "refresh")

        assert [%{"value" => "80.0"}] =
                 attrs(html, "#history-form [name='history[usable_battery_kwh]']")
      end
    end

    test "shows the capacity the history service uses after a save", %{conn: conn} do
      # The service falls back to XPENG_USABLE_BATTERY_KWH once the stored value is cleared.
      {:ok, config} = Agent.start_link(fn -> %{"usable_battery_kwh" => 80.0} end)

      mock =
        {Client, [],
         [
           engine_status: fn -> {:error, "service unreachable"} end,
           history_status: fn ->
             {:ok, %{"configured" => false, "config" => Agent.get(config, & &1)}}
           end,
           exports_status: fn -> {:ok, %{"running" => false, "imports" => []}} end,
           dataact_status: fn -> {:error, :not_configured} end,
           put_history_config: fn _payload ->
             Agent.update(config, fn _ -> %{"usable_battery_kwh" => "75"} end)
             {:ok, %{}}
           end
         ]}

      with_mocks [mock] do
        assert {:ok, view, _html} = live(conn, "/xpengmate")

        view
        |> form("#history-form", history: %{usable_battery_kwh: ""})
        |> render_submit()

        send(view.pid, :reload)

        assert [%{"value" => "75"}] =
                 attrs(render(view), "#history-form [name='history[usable_battery_kwh]']")
      end
    end
  end

  defp refresh_timer(view), do: :sys.get_state(view.pid).socket.assigns.refresh_timer
end
