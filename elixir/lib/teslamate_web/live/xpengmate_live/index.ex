defmodule TeslaMateWeb.XpengMateLive.Index do
  @moduledoc """
  Settings for the XpengMate half of the stack: which live source the engine
  uses, the XPENG credentials when it authenticates itself, and the EVConduit
  history feed with how old the imported data is.

  Everything here talks to the local services over the compose network; no
  secret is ever rendered back - the engine reports only whether one is set.
  """

  use TeslaMateWeb, :live_view

  alias TeslaMate.XpengMate.Client

  use Gettext, backend: TeslaMateWeb.Gettext

  on_mount {TeslaMateWeb.InitAssigns, :locale}

  @upload_keys [:ca_chain, :client_cert, :client_key, :tenant, :tokens]

  @impl true
  def mount(_params, session, socket) do
    socket =
      socket
      |> assign(
        page_title: gettext("XpengMate"),
        over_https: session["over_https"],
        loading: true,
        hydrating: false,
        pending_save: false,
        history_loaded: false,
        engine: nil,
        history: nil,
        exports: nil,
        dataact: nil,
        refresh_timer: nil,
        test_result: nil,
        active_section: "source"
      )
      |> assign(source_form: to_form(source_params(%{}), as: :source))
      |> assign(credentials_form: to_form(%{"vin" => ""}, as: :credentials))
      |> assign(history_form: to_form(history_params(%{}), as: :history))
      |> allow_upload(:ca_chain, accept: :any, max_entries: 1, max_file_size: 2_000_000)
      |> allow_upload(:client_cert, accept: :any, max_entries: 1, max_file_size: 2_000_000)
      |> allow_upload(:client_key, accept: :any, max_entries: 1, max_file_size: 2_000_000)
      |> allow_upload(:tenant, accept: :any, max_entries: 1, max_file_size: 2_000_000)
      |> allow_upload(:tokens, accept: :any, max_entries: 1, max_file_size: 2_000_000)

    # Fetched for the static render too: the services are on the compose
    # network, and a settings page that paints its status in the first frame is
    # worth a few milliseconds of render time.
    {:ok, assign_status(socket)}
  end

  # -- load / refresh ----------------------------------------

  @impl true
  def handle_info(:reload, socket) do
    {:noreply, assign_status(socket)}
  end

  # The services are on the compose network, so these calls are fast. Doing
  # them in the LiveView process (rather than start_async) keeps the first
  # rendered frame complete instead of showing a placeholder that fills in.
  defp assign_status(socket) do
    engine = fetch_engine()
    history = fetch_history()
    exports = fetch_exports()
    dataact = fetch_dataact()

    socket
    |> assign(
      loading: false,
      engine: engine,
      history: history,
      exports: exports,
      dataact: dataact
    )
    |> maybe_hydrate()
    |> schedule_refresh(history, exports, dataact)
  end

  # First paint hydrates the forms; after a save the persisted values must win
  # over what the user typed, which is how the page proves the change stuck.
  defp maybe_hydrate(%{assigns: %{hydrating: false}} = socket), do: hydrate_forms(socket)
  defp maybe_hydrate(%{assigns: %{pending_save: true}} = socket), do: hydrate_forms(socket)
  # The history service was unreachable when the forms were filled.
  defp maybe_hydrate(%{assigns: %{history_loaded: false}} = socket), do: hydrate_history(socket)
  defp maybe_hydrate(socket), do: socket

  # One poll chain: a manual refresh or a save reload while the timer is pending
  # must not start a second one.
  defp schedule_refresh(socket, history, exports, dataact) do
    history_running = match?(%{"running" => true}, history)
    exports_running = match?(%{"running" => true}, exports)
    dataact_running = match?(%{"state" => "running"}, dataact)

    if (history_running or exports_running or dataact_running) and
         not timer_pending?(socket.assigns.refresh_timer) do
      assign(socket, refresh_timer: Process.send_after(self(), :reload, 5_000))
    else
      socket
    end
  end

  defp timer_pending?(nil), do: false
  defp timer_pending?(timer), do: Process.read_timer(timer) != false

  @impl true
  def handle_event("refresh", _params, socket) do
    {:noreply, assign_status(socket)}
  end

  # -- source ------------------------------------------------

  def handle_event("validate_source", %{"source" => params}, socket) do
    {:noreply, assign(socket, source_form: to_form(params, as: :source))}
  end

  def handle_event("save_source", %{"source" => params}, socket) do
    payload =
      %{
        "source" => params["source"],
        "vin" => params["vin"],
        "provider_url" => params["provider_url"],
        "provider_token" => params["provider_token"],
        "ha_url" => params["ha_url"],
        "ha_token" => params["ha_token"],
        "ha_entity_prefix" => params["ha_entity_prefix"]
      }
      |> Enum.reject(fn {_key, value} -> value in [nil, ""] end)
      |> Map.new()

    case Client.put_engine_config(payload) do
      {:ok, _} ->
        # The engine exits and compose restarts it; poll briefly so the form
        # re-hydrates from what was actually persisted.
        Process.send_after(self(), :reload, 2_500)
        Process.send_after(self(), :reload, 7_000)

        {:noreply,
         socket
         |> assign(source_form: to_form(params, as: :source), pending_save: true)
         |> put_flash(
           :info,
           gettext("Saved. The engine is restarting on the new source.")
         )}

      {:error, reason} ->
        {:noreply, put_flash(socket, :error, reason)}
    end
  end

  def handle_event("test_source", params, socket) do
    params = Map.merge(socket.assigns.source_form.params, Map.drop(params, ["value", "_target"]))

    payload =
      %{
        "source" => params["source"],
        "provider_url" => params["provider_url"],
        "provider_token" => params["provider_token"],
        "ha_url" => params["ha_url"],
        "ha_token" => params["ha_token"],
        "ha_entity_prefix" => params["ha_entity_prefix"]
      }
      |> Enum.reject(fn {_key, value} -> value in [nil, ""] end)
      |> Map.new()

    case Client.test_source(payload) do
      {:ok, result} ->
        {:noreply, assign(socket, test_result: result)}

      {:error, reason} ->
        {:noreply, assign(socket, test_result: %{"ok" => false, "error" => reason})}
    end
  end

  # -- credentials -------------------------------------------

  def handle_event("validate_uploads", _params, socket) do
    # LiveView tracks the selected files itself; this handler only exists so the
    # upload form has a change event.
    {:noreply, socket}
  end

  def handle_event("save_credentials", %{"credentials" => params}, socket) do
    uploads = Map.new(@upload_keys, fn key -> {key, read_upload(socket, key)} end)
    missing = for {key, value} <- uploads, value in [nil, ""], do: key

    if missing == [] do
      payload = %{
        "ca_chain" => uploads[:ca_chain],
        "client_cert" => uploads[:client_cert],
        "client_key" => uploads[:client_key],
        "tenant" => uploads[:tenant],
        "tokens" => uploads[:tokens],
        "vin" => params["vin"]
      }

      case Client.install_credentials(payload) do
        {:ok, _} ->
          Process.send_after(self(), :reload, 2_500)
          Process.send_after(self(), :reload, 7_000)

          {:noreply,
           socket
           |> assign(pending_save: true)
           |> put_flash(
             :info,
             gettext("Credentials installed. The engine is restarting with them.")
           )}

        {:error, reason} ->
          {:noreply, put_flash(socket, :error, reason)}
      end
    else
      {:noreply,
       put_flash(
         socket,
         :error,
         gettext("Every file is required: %{keys}", keys: Enum.join(missing, ", "))
       )}
    end
  end

  def handle_event("cancel_upload", params, socket) do
    atom = safe_upload_key(params["key"] || "")
    ref = params["ref"] || :all
    {:noreply, cancel_upload(socket, atom, ref)}
  end

  # -- history -----------------------------------------------

  def handle_event("validate_history", %{"history" => params}, socket) do
    {:noreply, assign(socket, history_form: to_form(params, as: :history))}
  end

  def handle_event("save_history", %{"history" => params}, socket) do
    payload =
      %{
        "mode" => params["mode"],
        "supabase_url" => params["supabase_url"],
        "service_key" => params["service_key"],
        "api_url" => params["api_url"],
        "api_key" => params["api_key"],
        "vin" => params["vin"],
        "export_zip" => params["export_zip"],
        "car_name" => params["car_name"]
      }
      |> Enum.reject(fn {_key, value} -> value in [nil, ""] end)
      |> Map.new()

    # A blank secret keeps the stored one; a blank capacity (nil) clears it,
    # but only in a form filled from the stored config.
    payload =
      case {String.trim(params["usable_battery_kwh"] || ""), socket.assigns.history_loaded} do
        {"", false} -> payload
        {"", true} -> Map.put(payload, "usable_battery_kwh", nil)
        {usable_kwh, _loaded} -> Map.put(payload, "usable_battery_kwh", usable_kwh)
      end

    case Client.put_history_config(payload) do
      {:ok, _} ->
        Process.send_after(self(), :reload, 1_500)

        {:noreply,
         socket
         |> assign(history_form: to_form(params, as: :history), pending_save: true)
         |> put_flash(:info, gettext("History source saved."))}

      {:error, reason} ->
        {:noreply, put_flash(socket, :error, reason)}
    end
  end

  def handle_event("sync_history", _params, socket) do
    case Client.sync_history() do
      {:ok, _} ->
        Process.send_after(self(), :reload, 3_000)

        {:noreply,
         put_flash(socket, :info, gettext("History sync started; this page refreshes itself."))}

      {:error, reason} ->
        {:noreply, put_flash(socket, :error, reason)}
    end
  end

  # -- helpers -----------------------------------------------

  defp fetch_engine do
    case Client.engine_status() do
      {:ok, status} -> status
      {:error, reason} -> {:error, reason}
    end
  end

  defp fetch_history do
    case Client.history_status() do
      {:ok, status} -> status
      {:error, reason} -> {:error, reason}
    end
  end

  defp fetch_exports do
    case Client.exports_status() do
      {:ok, status} -> status
      {:error, reason} -> {:error, reason}
    end
  end

  # nil when the export request is not configured: the page hides the form.
  defp fetch_dataact do
    case Client.dataact_status() do
      {:ok, status} -> status
      {:error, :not_configured} -> nil
      {:error, reason} -> {:error, reason}
    end
  end

  defp hydrate_forms(socket) do
    source =
      case socket.assigns.engine do
        %{"config" => config} when is_map(config) ->
          %{
            "source" => config["source"] || "provider",
            "vin" => config["vin"] || "",
            "provider_url" => config["provider_url"] || "",
            "provider_token" => "",
            "ha_url" => config["ha_url"] || "",
            "ha_token" => "",
            "ha_entity_prefix" => config["ha_entity_prefix"] || "",
            "outside_temp_entity" => config["outside_temp_entity"] || ""
          }

        _ ->
          nil
      end

    socket
    |> then(fn socket ->
      if source, do: assign(socket, source_form: to_form(source, as: :source)), else: socket
    end)
    |> hydrate_history()
    |> assign(hydrating: true, pending_save: false)
  end

  defp hydrate_history(socket) do
    history =
      case socket.assigns.history do
        %{"config" => config} when is_map(config) ->
          %{
            "mode" => config["mode"] || "api",
            "supabase_url" => config["supabase_url"] || "",
            "service_key" => "",
            "api_url" => config["api_url"] || "",
            "api_key" => "",
            "vin" => config["vin"] || "",
            "export_zip" => config["export_zip"] || "",
            "usable_battery_kwh" => to_string(config["usable_battery_kwh"]),
            "car_name" => config["car_name"] || ""
          }

        _ ->
          nil
      end

    if history,
      do: assign(socket, history_form: to_form(history, as: :history), history_loaded: true),
      else: socket
  end

  defp source_params(params) do
    Map.merge(
      %{
        "source" => "ha",
        "vin" => "",
        "provider_url" => "",
        "provider_token" => "",
        "ha_url" => "",
        "ha_token" => "",
        "ha_entity_prefix" => ""
      },
      params
    )
  end

  defp history_params(params) do
    Map.merge(
      %{
        "mode" => "supabase",
        "supabase_url" => "",
        "service_key" => "",
        "api_url" => "",
        "api_key" => "",
        "vin" => "",
        "export_zip" => "",
        "usable_battery_kwh" => "",
        "car_name" => ""
      },
      params
    )
  end

  defp read_upload(socket, key) do
    case consume_uploaded_entries(socket, key, fn %{path: path}, _entry ->
           {:ok, File.read!(path)}
         end) do
      [content | _] -> content
      _ -> nil
    end
  end

  defp safe_upload_key(key) do
    Enum.find(@upload_keys, :ca_chain, &(Atom.to_string(&1) == key))
  end

  defp epoch_text(nil), do: "—"

  defp epoch_text(seconds) when is_integer(seconds) do
    case DateTime.from_unix(seconds) do
      {:ok, value} -> Calendar.strftime(value, "%Y-%m-%d %H:%M")
      _ -> "—"
    end
  end

  defp epoch_text(_), do: "—"

  defp age_text(nil), do: gettext("never")

  defp age_text(hours) when is_number(hours) and hours < 1 do
    gettext("%{minutes} min ago", minutes: max(1, round(hours * 60)))
  end

  defp age_text(hours) when is_number(hours) and hours < 48 do
    gettext("%{hours} h ago", hours: round(hours))
  end

  defp age_text(hours) when is_number(hours) do
    gettext("%{days} days ago", days: round(hours / 24))
  end

  defp age_text(other), do: to_string(other)

  defp fmt(value) when value in [nil, ""], do: "—"
  defp fmt(value) when is_binary(value), do: value
  defp fmt(value), do: to_string(value)

  defp source_label("provider"), do: gettext("Home Assistant provider (xpengtoolkit 0.6.16+)")
  defp source_label("ha"), do: gettext("Home Assistant entities (fallback)")
  defp source_label("xpeng"), do: gettext("XPENG cloud (native engine)")
  defp source_label(other), do: to_string(other)
end
