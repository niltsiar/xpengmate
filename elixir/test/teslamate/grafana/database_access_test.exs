defmodule TeslaMate.Grafana.DatabaseAccessTest do
  use TeslaMate.DataCase, async: false

  alias TeslaMate.{Release, Repo}

  setup do
    assert {:ok, :ok} = Release.grant_grafana_access(Repo, "it's a password")
    :ok
  end

  test "the role of Grafana reads the tables and views of the dashboards" do
    Repo.query!("CREATE TABLE public.created_later (id int)")
    as_grafana()

    for relation <- ~w(cars positions xpengmate_drive_kwh created_later) do
      assert {:ok, _} = query("SELECT count(*) FROM #{relation}")
    end
  end

  test "the role of Grafana cannot read the tokens, write or run programs" do
    as_grafana()

    for sql <- [
          "SELECT * FROM private.tokens",
          "UPDATE settings SET base_url = 'x'",
          "CREATE TABLE public.mine (id int)",
          "COPY (SELECT 1) TO PROGRAM 'true'",
          "SELECT pg_read_file('/etc/passwd')",
          "ALTER ROLE xpengmate_grafana SUPERUSER"
        ] do
      assert {:error, %Postgrex.Error{postgres: %{code: :insufficient_privilege}}} = query(sql),
             sql
    end
  end

  test "a restart with another password changes the password of the role" do
    assert [true, false, before] = role()
    assert {:ok, :ok} = Release.grant_grafana_access(Repo, "another")
    assert [true, false, changed] = role()
    assert is_binary(before) and is_binary(changed) and before != changed
  end

  defp role do
    %{rows: [row]} =
      Repo.query!(
        "SELECT rolcanlogin, rolsuper, rolpassword FROM pg_authid WHERE rolname = 'xpengmate_grafana'"
      )

    row
  end

  defp as_grafana, do: Repo.query!("SET LOCAL ROLE xpengmate_grafana")
  defp query(sql), do: Repo.query(sql, [], mode: :savepoint)
end
