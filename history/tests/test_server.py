import asyncio
import contextlib
import hashlib
import io
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

import server
from test_repair_drive_gaps import _PsycopgStyleCursor, _SavepointConnection


def _stored() -> list[str]:
    directory = server.EXPORT_UPLOAD_DIR
    return sorted(os.listdir(directory)) if os.path.isdir(directory) else []


class _FakeProcess:
    returncode = 0

    async def communicate(self):
        return b"", None


def _export_zip(vin: str = "") -> bytes:
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("driving_operation_di.csv", f"timer,vin\n1772701200,{vin}\n")
    return content.getvalue()


EXPORT_ZIP = _export_zip()


class _ServerCase(unittest.IsolatedAsyncioTestCase):
    """Runs the real app on a loopback port with the config in a temp dir."""

    stored_config: dict = {}
    env: dict = {}
    token = ""
    upload_token = ""

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config_path = os.path.join(self.tmp.name, "history.json")
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump(self.stored_config, handle)
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for key in ("XPENG_VIN", "XPENG_USABLE_BATTERY_KWH", "XPENG_CAR_NAME"):
            os.environ.pop(key, None)
        os.environ.update(self.env)
        for name, value in {
            "CONFIG_PATH": config_path,
            "EXPORT_UPLOAD_DIR": os.path.join(self.tmp.name, "uploaded"),
            "EXPORT_LOG": os.path.join(self.tmp.name, "exports.log"),
            "EXPORT_LAST_RUN": os.path.join(self.tmp.name, "export_last_run.json"),
            "DATABASE_URL": "",
            "TOKEN": self.token,
            "UPLOAD_TOKEN": self.upload_token,
        }.items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.service = server.HistoryService()
        self.client = TestClient(TestServer(server.build_app(self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def upload(self, *names: str, content: bytes = EXPORT_ZIP):
        data = FormData()
        for name in names or ("export.zip",):
            data.add_field("file", content, filename=name)
        with mock.patch.object(
            server.asyncio, "create_subprocess_exec", return_value=_FakeProcess()
        ) as spawn:
            response = await self.client.post("/exports", data=data)
            if self.service._export_task is not None:
                await self.service._export_task
        return response, spawn

    async def start_slow_upload(self, release: asyncio.Event) -> "asyncio.Task":
        """Starts an upload of first.zip that holds its last bytes until `release` is set."""

        async def slow_body():
            yield (
                b"--B\r\nContent-Disposition: form-data; name=\"file\"; "
                b"filename=\"first.zip\"\r\n\r\n" + EXPORT_ZIP[:4]
            )
            await release.wait()
            yield EXPORT_ZIP[4:] + b"\r\n--B--\r\n"

        task = asyncio.create_task(
            self.client.post(
                "/exports",
                data=slow_body(),
                headers={"Content-Type": "multipart/form-data; boundary=B"},
            )
        )
        async with asyncio.timeout(5):
            while not _stored():
                await asyncio.sleep(0.01)
        return task


class UploadSeededFromEnvTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_vin_from_env_is_accepted_and_reaches_the_importer(self):
        response, spawn = await self.upload()
        self.assertEqual(response.status, 200)
        environment = spawn.call_args.kwargs["env"]
        self.assertEqual(environment["XPENG_VIN"], "TESTVIN0000000001")


class _WaitingProcess:
    async def wait(self):
        return 1


class ImportsWithoutCapacityTest(_ServerCase):
    stored_config = {"mode": "api", "api_url": "https://example.invalid", "api_key": "key"}

    async def spawned_environments(self):
        environments = []
        for patch in (
            mock.patch.object(server, "LAST_RUN_PATH", os.path.join(self.tmp.name, "last_run.json")),
            mock.patch.object(server, "LOG_PATH", os.path.join(self.tmp.name, "sync.log")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        response, spawn = await self.upload()
        self.assertEqual(response.status, 200)
        environments.append(spawn.call_args.kwargs["env"])
        with mock.patch.object(
            server.asyncio, "create_subprocess_exec", return_value=_WaitingProcess()
        ) as spawn:
            await self.service._run_import()
        environments.append(spawn.call_args.kwargs["env"])
        return environments

    async def test_an_unset_or_empty_capacity_reaches_no_importer_as_a_default(self):
        for value in (None, ""):
            with self.subTest(value=value):
                os.environ["XPENG_VIN"] = "TESTVIN0000000001"
                os.environ.pop("XPENG_USABLE_BATTERY_KWH", None)
                if value is not None:
                    os.environ["XPENG_USABLE_BATTERY_KWH"] = value
                for environment in await self.spawned_environments():
                    self.assertEqual(environment["XPENG_VIN"], "TESTVIN0000000001")
                    # The importer inherits the service environment and adds no capacity of its own.
                    self.assertEqual(environment.get("XPENG_USABLE_BATTERY_KWH"), value)


class ConfigShowsEnvDefaultsTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_get_config_returns_the_vin_that_only_the_environment_sets(self):
        response = await self.client.get("/config")
        self.assertEqual((await response.json())["vin"], "TESTVIN0000000001")


class UploadStoredValueWinsTest(_ServerCase):
    stored_config = {"vin": "TESTVIN0000000002"}
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_stored_values_win_over_env(self):
        response, spawn = await self.upload()
        self.assertEqual(response.status, 200)
        environment = spawn.call_args.kwargs["env"]
        self.assertEqual(environment["XPENG_VIN"], "TESTVIN0000000002")


class NewAddressTest(_ServerCase):
    stored_config = {
        "mode": "api",
        "api_url": "https://example.test",
        "api_key": "stored-key",
        "supabase_url": "https://example.supabase.test",
        "service_key": "stored-key",
    }

    async def test_a_new_address_needs_its_key_in_the_same_request(self):
        for url_key, secret_key in (("api_url", "api_key"), ("supabase_url", "service_key")):
            stranger = {url_key: "https://stranger.test"}
            with self.subTest(url_key):
                for body in (stranger, {**stranger, secret_key: " "}):
                    response = await self.client.put("/config", json=body)
                    self.assertEqual(response.status, 400)
                    self.assertIn("key", (await response.json())["error"])
                    self.assertEqual(self.service._config, self.stored_config)
                same = {url_key: self.stored_config[url_key] + "/"}
                self.assertEqual((await self.client.put("/config", json=same)).status, 200)
                response = await self.client.put("/config", json={**stranger, secret_key: "new"})
                self.assertEqual(response.status, 200)
                self.service._config = dict(self.stored_config)


class ClearCapacityTest(_ServerCase):
    stored_config = {"usable_battery_kwh": "80", "api_key": "secret"}

    def stored(self):
        with open(server.CONFIG_PATH, encoding="utf-8") as handle:
            return json.load(handle)

    async def test_a_blank_capacity_clears_it_and_a_blank_secret_keeps_it(self):
        for blank in (None, ""):
            with self.subTest(blank=blank):
                self.service._config["usable_battery_kwh"] = "80"
                response = await self.client.put(
                    "/config", json={"usable_battery_kwh": blank, "api_key": blank}
                )
                self.assertEqual(response.status, 200)
                self.assertEqual(self.stored(), {"api_key": "secret"})
                config = (await response.json())["config"]
                self.assertNotIn("usable_battery_kwh", config)
                self.assertTrue(config["api_key_set"])

    async def test_a_whitespace_capacity_clears_it(self):
        response = await self.client.put("/config", json={"usable_battery_kwh": "  "})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.stored(), {"api_key": "secret"})

    async def test_a_comma_decimal_capacity_is_stored_trimmed_and_read_as_a_number(self):
        response = await self.client.put("/config", json={"usable_battery_kwh": " 80,5 "})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.stored(), {"usable_battery_kwh": "80,5", "api_key": "secret"})
        self.assertEqual(server.split_charge_energy.parse_usable_kwh(self.stored()["usable_battery_kwh"]), 80.5)

    async def test_an_invalid_or_non_positive_capacity_is_refused_and_nothing_is_stored(self):
        for value in ("abc", "0", "-3", 0, True, False):
            with self.subTest(value=value):
                response = await self.client.put(
                    "/config", json={"usable_battery_kwh": value, "car_name": "G6"}
                )
                self.assertEqual(response.status, 400)
                self.assertIn("usable_battery_kwh", (await response.json())["error"])
                self.assertEqual(self.stored(), self.stored_config)
                self.assertEqual(self.service._config, self.stored_config)


class UploadWhileSyncRunsTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_upload_is_refused_while_a_sync_runs_and_stores_nothing(self):
        self.service._task = asyncio.create_task(asyncio.sleep(60))
        self.addCleanup(self.service._task.cancel)
        response, spawn = await self.upload()
        self.assertEqual(response.status, 409)
        self.assertEqual(await response.json(), {"error": "a sync is already running"})
        spawn.assert_not_called()
        self.assertEqual(_stored(), [])


class SyncWhileExportImportRunsTest(_ServerCase):
    stored_config = {"mode": "api", "api_url": "https://example.test", "api_key": "test-key"}

    async def test_sync_is_refused_while_an_export_import_runs(self):
        self.service._export_task = asyncio.create_task(asyncio.sleep(60))
        self.addCleanup(self.service._export_task.cancel)
        with mock.patch.object(server.HistoryService, "_run_import", mock.AsyncMock()) as run:
            response = await self.client.post("/sync")
        self.assertEqual(response.status, 409)
        self.assertEqual(await response.json(), {"error": "an import is already running"})
        run.assert_not_called()


class ParallelUploadTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_upload_that_starts_during_another_upload_is_refused(self):
        release = asyncio.Event()
        with mock.patch.object(
            server.asyncio, "create_subprocess_exec", return_value=_FakeProcess()
        ):
            first = await self.start_slow_upload(release)
            try:
                second, _ = await self.upload()
            finally:
                release.set()
            first_response = await first
            if self.service._export_task is not None:
                await self.service._export_task
        self.assertEqual(second.status, 409)
        self.assertEqual(first_response.status, 200)
        self.assertEqual(_stored(), ["first.zip"])


class SyncDuringUploadTest(_ServerCase):
    stored_config = {"mode": "api", "api_url": "https://example.test", "api_key": "test-key"}
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_sync_is_refused_while_an_upload_still_streams(self):
        release = asyncio.Event()
        with mock.patch.object(
            server.asyncio, "create_subprocess_exec", return_value=_FakeProcess()
        ), mock.patch.object(server.HistoryService, "_run_import", mock.AsyncMock()) as run:
            upload = await self.start_slow_upload(release)
            try:
                response = await self.client.post("/sync")
            finally:
                release.set()
            await upload
            if self.service._export_task is not None:
                await self.service._export_task
        self.assertEqual(response.status, 409)
        self.assertEqual(await response.json(), {"error": "an import is already running"})
        run.assert_not_called()


class MultiFileUploadTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_two_files_in_one_upload_are_both_stored_and_imported(self):
        response, spawn = await self.upload("first.zip", "second.zip")
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["files"], ["first.zip", "second.zip"])
        self.assertEqual(_stored(), ["first.zip", "second.zip"])
        importer = spawn.call_args_list[0].args
        self.assertEqual(importer[1], "export_import.py")
        self.assertEqual([os.path.basename(a) for a in importer[2:]], ["first.zip", "second.zip"])

    async def test_the_same_file_name_twice_is_refused_with_a_fixed_reply(self):
        response, spawn = await self.upload("same.zip", "same.zip")
        self.assertEqual(response.status, 400)
        self.assertEqual(await response.json(), {"error": "the upload holds the same file name twice"})
        spawn.assert_not_called()
        self.assertEqual(_stored(), [])


class UnusableUploadTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_a_zip_that_cannot_be_imported_is_refused_and_not_stored(self):
        damaged = bytearray(_export_zip("TESTVIN0000000001"))
        damaged[damaged.index(b"timer")] ^= 0xFF
        for name, content, word in (
            ("cut", EXPORT_ZIP[:40], "readable"),
            ("bit error", bytes(damaged), "damaged"),
            ("other car", _export_zip("TESTVIN0000000002"), "another car"),
        ):
            with self.subTest(name):
                response, spawn = await self.upload("good.zip", "bad.zip", content=content)
                self.assertEqual(response.status, 422)
                self.assertIn(word, (await response.json())["error"])
                spawn.assert_not_called()
                self.assertEqual(_stored(), [])

    async def test_a_zip_of_the_car_is_imported(self):
        response, spawn = await self.upload(content=_export_zip("testvin0000000001"))
        self.assertEqual(response.status, 200)
        spawn.assert_called()

    async def test_a_zip_above_the_limit_is_refused_and_not_stored(self):
        with mock.patch.object(server, "MAX_EXPORT_BYTES", len(EXPORT_ZIP) - 1):
            response, spawn = await self.upload()
        self.assertEqual(response.status, 413)
        spawn.assert_not_called()
        self.assertEqual(_stored(), [])


class PartialUploadTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def test_upload_cut_off_mid_stream_leaves_no_zip_behind(self):
        body = (
            b"--B\r\nContent-Disposition: form-data; name=\"file\"; "
            b"filename=\"cut.zip\"\r\n\r\nPK\x03\x04"
        )
        with mock.patch.object(
            server.asyncio, "create_subprocess_exec", return_value=_FakeProcess()
        ) as spawn:
            response = await self.client.post(
                "/exports",
                data=body,
                headers={"Content-Type": "multipart/form-data; boundary=B"},
            )
        self.assertEqual(response.status, 400)
        spawn.assert_not_called()
        self.assertEqual(_stored(), [])

    def test_readers_of_the_upload_dir_ignore_a_part_file(self):
        directory = server.EXPORT_UPLOAD_DIR
        os.makedirs(directory)
        for name in ("done.zip", "half.zip.part"):
            with open(os.path.join(directory, name), "wb") as handle:
                handle.write(EXPORT_ZIP)
        with mock.patch.object(server, "DATABASE_URL", "postgresql://test"), mock.patch.object(
            server.psycopg, "connect", side_effect=OSError
        ):
            pending = self.service._pending_export_zips()
        self.assertEqual([os.path.basename(path) for path in pending], ["done.zip"])
        self.assertEqual(
            [path.name for path in Path(directory).glob("*.zip")], ["done.zip"]
        )


class PendingExportZipsTest(_ServerCase):
    # copy.zip is current.zip uploaded again under another name.
    CONTENTS = {name: name.encode() + EXPORT_ZIP for name in ("old.zip", "current.zip", "new.zip")}
    CONTENTS["copy.zip"] = CONTENTS["current.zip"]

    def seed(self, columns, recorded):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(f"CREATE TABLE xpengmate_export_imports (filename TEXT PRIMARY KEY, sha256 TEXT{columns})")
        marks = ", ?" if columns else ""
        for name, *rest in recorded:
            sha = hashlib.sha256(self.CONTENTS[name]).hexdigest()
            db.execute(f"INSERT INTO xpengmate_export_imports VALUES (?, ?{marks})", (name, sha, *rest))
        os.makedirs(server.EXPORT_UPLOAD_DIR, exist_ok=True)
        for name, content in self.CONTENTS.items():
            Path(server.EXPORT_UPLOAD_DIR, name).write_bytes(content)
        for patcher in (
            mock.patch.object(server, "DATABASE_URL", "postgresql://test"),
            mock.patch.object(server.psycopg, "connect", return_value=_SqliteConnection(db)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return [os.path.basename(path) for path in self.service._pending_export_zips()]

    def test_a_zip_is_pending_when_its_content_is_unrecorded_or_recorded_under_older_energy_rules(self):
        current = server.export_enrich.ENERGY_RULES
        pending = self.seed(", energy_rules INTEGER", [("old.zip", current - 1), ("current.zip", current)])
        self.assertEqual(pending, ["new.zip", "old.zip"])

    def test_an_unusable_zip_is_left_out_with_a_warning_and_the_others_stay_pending(self):
        os.makedirs(os.path.join(server.EXPORT_UPLOAD_DIR, "broken.zip"))
        Path(server.EXPORT_UPLOAD_DIR, "cut.zip").write_bytes(EXPORT_ZIP[:40])
        with self.assertLogs("xpengmate", "WARNING") as logs:
            pending = self.seed(", energy_rules INTEGER", [("current.zip", server.export_enrich.ENERGY_RULES)])
        self.assertEqual(pending, ["new.zip", "old.zip"])
        self.assertEqual(len(logs.records), 2)
        self.assertIn("broken.zip", logs.output[0])
        self.assertIn("cut.zip", logs.output[1])

    def test_every_recorded_zip_is_pending_when_the_table_has_no_energy_rules_column(self):
        self.assertEqual(
            self.seed("", [("old.zip",), ("current.zip",)]), ["copy.zip", "current.zip", "new.zip", "old.zip"]
        )


class RefusedHomeAssistantTokenTest(_ServerCase):
    HA = {"XPENG_HA_URL": "http://ha.invalid", "XPENG_HA_TOKEN": "token"}

    async def backfill(self, exit_code=0):
        """Runs the temperature backfill and returns how many processes it started."""
        process = mock.Mock(wait=mock.AsyncMock(return_value=exit_code))
        with mock.patch.object(server.asyncio, "create_subprocess_exec", return_value=process) as spawn:
            await self.service._run_temperature_backfill(self.HA, io.StringIO())
        return spawn.call_count

    async def repair(self, *results):
        """Runs the repair loop until it ends and returns its number of passes."""
        with mock.patch.object(server, "DRIVE_REPAIR_INTERVAL", 0), \
                mock.patch.object(server.repair_drive_gaps, "run", side_effect=results) as run:
            async with asyncio.timeout(5):
                await self.service._repair_drive_gaps_forever({})
        return run.call_count

    async def test_a_token_refused_in_a_repair_is_not_sent_again(self):
        with self.assertLogs("xpengmate.history.server", "ERROR") as logs:
            passes = await self.repair([], server.repair_drive_gaps.TokenRefused())
            self.assertEqual((passes, await self.repair(), await self.backfill()), (2, 0, 0))
        self.assertEqual(len(logs.records), 1)

    async def price(self, *results):
        """Run the charge prices until the token is refused; returns the number of passes."""
        with mock.patch.object(server, "PRICE_INTERVAL", 0), mock.patch.object(server, "PRICE_START_DELAY", 0), \
                mock.patch.object(server.charge_prices, "run", side_effect=results) as run:
            async with asyncio.timeout(5):
                await self.service._price_charges_forever({})
        return run.call_count

    async def test_a_token_refused_for_the_charge_prices_is_not_sent_again(self):
        with self.assertLogs("xpengmate.history.server", "WARNING"):
            passes = await self.price(OSError("down"), 3, server.charge_prices.TokenRefused())
            self.assertEqual((passes, await self.price(), await self.repair()), (3, 0, 0))

    async def test_a_token_refused_in_the_temperature_backfill_is_not_sent_again(self):
        with self.assertLogs("xpengmate.history.server", "ERROR") as logs:
            started = await self.backfill(server.backfill_temperatures.TOKEN_REFUSED_EXIT)
            self.assertEqual((started, await self.backfill(), await self.repair()), (1, 0, 0))
        self.assertEqual(len(logs.records), 1)


class UploadTokenTest(_ServerCase):
    token = "test-token"
    upload_token = "upload-token"

    async def test_upload_token_reaches_only_the_exports_routes(self):
        headers = {"Authorization": "Bearer upload-token"}
        self.assertEqual((await self.client.get("/exports", headers=headers)).status, 200)
        self.assertNotEqual((await self.client.post("/exports", headers=headers)).status, 401)
        self.assertEqual((await self.client.get("/config", headers=headers)).status, 401)
        self.assertEqual((await self.client.post("/sync", headers=headers)).status, 401)

    async def test_main_token_still_reaches_every_route(self):
        response = await self.client.get("/config", headers={"Authorization": "Bearer test-token"})
        self.assertEqual(response.status, 200)


class EmptyUploadTokenTest(_ServerCase):
    token = "test-token"

    async def test_an_empty_bearer_is_refused_when_no_upload_token_is_set(self):
        for header in ("Bearer ", "Bearer"):
            with self.subTest(header=header):
                response = await self.client.get("/exports", headers={"Authorization": header})
                self.assertEqual(response.status, 401)


class UploadWithoutVinTest(_ServerCase):
    async def test_no_vin_anywhere_is_rejected(self):
        response, spawn = await self.upload()
        self.assertEqual(response.status, 409)
        spawn.assert_not_called()


class ExportsStatusVinTest(_ServerCase):
    async def test_exports_status_reports_whether_a_vin_is_set(self):
        self.assertIs((await (await self.client.get("/exports")).json())["vin_set"], False)
        await self.client.put("/config", json={"vin": "TESTVIN0000000001"})
        self.assertIs((await (await self.client.get("/exports")).json())["vin_set"], True)


class ExportsBacklogFieldsTest(_ServerCase):
    async def test_exports_status_without_a_database_has_null_backlog_fields(self):
        payload = await (await self.client.get("/exports")).json()
        self.assertEqual(
            (payload["drives_without_export"], payload["export_covered_until"]), (None, None)
        )


def _epoch(day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(2026, 3, day, hour, minute, tzinfo=timezone.utc).timestamp())


class ExportBacklogTest(unittest.TestCase):
    VIN = "TESTVIN0000000001"

    def setUp(self):
        self.db = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        self.db.executescript(
            """
            CREATE TABLE cars (id INTEGER PRIMARY KEY, vin TEXT);
            CREATE TABLE drives (
                id INTEGER PRIMARY KEY, car_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP);
            CREATE TABLE xpengmate_drive_energy (drive_id INTEGER PRIMARY KEY);
            CREATE TABLE xpengmate_export_imports (
                filename TEXT PRIMARY KEY, vin TEXT, timer_start INTEGER, timer_end INTEGER);
            INSERT INTO cars VALUES (1, 'TESTVIN0000000001'), (2, 'TESTVIN0000000002');
            """
        )
        self.cursor = _PsycopgStyleCursor(self.db.cursor())

    def imported(self, filename, vin, start, end):
        self.db.execute(
            "INSERT INTO xpengmate_export_imports VALUES (?, ?, ?, ?)", (filename, vin, start, end)
        )

    def drive(self, drive_id, start, end, car_id=1):
        self.db.execute("INSERT INTO drives VALUES (?, ?, ?, ?)", (drive_id, car_id, start, end))

    def test_counts_closed_drives_outside_every_window_since_the_first_export(self):
        self.imported("a.zip", self.VIN, _epoch(2, 8), _epoch(4, 8))
        self.imported("b.zip", self.VIN, _epoch(6, 8), _epoch(7, 8))
        self.imported("other.zip", "TESTVIN0000000002", _epoch(1, 8), _epoch(9, 8))
        for drive_id, start, end in (
            (1, datetime(2026, 3, 1, 10), datetime(2026, 3, 1, 11)),  # before the first export
            (2, datetime(2026, 3, 3, 10), datetime(2026, 3, 3, 11)),  # inside a.zip
            (3, datetime(2026, 3, 4, 7, 30), datetime(2026, 3, 4, 8, 30)),  # runs past a.zip
            (4, datetime(2026, 3, 5, 10), datetime(2026, 3, 5, 11)),  # between the exports
            (5, datetime(2026, 3, 6, 10), datetime(2026, 3, 6, 11)),  # inside b.zip
            (6, datetime(2026, 3, 8, 10), datetime(2026, 3, 8, 11)),  # after b.zip
            (7, datetime(2026, 3, 8, 12), datetime(2026, 3, 8, 13)),  # after, with energy
            (8, datetime(2026, 3, 8, 14), None),  # open
        ):
            self.drive(drive_id, start, end)
        self.drive(9, datetime(2026, 3, 8, 10), datetime(2026, 3, 8, 11), car_id=2)
        self.db.execute("INSERT INTO xpengmate_drive_energy VALUES (7)")
        self.assertEqual(server.export_backlog(self.cursor, self.VIN), (3, _epoch(7, 8)))

    def test_backlog_is_null_without_an_import_or_a_car_for_the_vin(self):
        self.imported("other.zip", "TESTVIN0000000002", _epoch(1, 8), _epoch(9, 8))
        self.drive(1, datetime(2026, 3, 8, 10), datetime(2026, 3, 8, 11))
        self.assertEqual(server.export_backlog(self.cursor, self.VIN), (None, None))
        self.imported("unknown.zip", "TESTVIN0000000003", _epoch(1, 8), _epoch(2, 8))
        self.assertEqual(
            server.export_backlog(self.cursor, "TESTVIN0000000003"), (None, _epoch(2, 8))
        )


class _MissingTableCursor(_PsycopgStyleCursor):
    """Raises psycopg's error for a missing table, as PostgreSQL does."""

    def execute(self, sql, params=()):
        try:
            super().execute(sql, params)
        except sqlite3.OperationalError as error:
            if str(error).startswith("no such table"):
                raise server.psycopg.errors.UndefinedTable(str(error)) from error
            if str(error).startswith("no such column"):
                raise server.psycopg.errors.UndefinedColumn(str(error)) from error
            raise


class _SqliteConnection:
    """Stands in for ``psycopg.connect`` over one SQLite database."""

    def __init__(self, db):
        self._db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def transaction(self):
        return _SavepointConnection(self._db).transaction()

    @contextlib.contextmanager
    def cursor(self):
        yield _MissingTableCursor(self._db.cursor())


class ExportsListWithBacklogTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db = sqlite3.connect(
            ":memory:", detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False
        )
        self.addCleanup(self.db.close)
        self.db.executescript(
            """
            CREATE TABLE cars (id INTEGER PRIMARY KEY, vin TEXT);
            CREATE TABLE drives (
                id INTEGER PRIMARY KEY, car_id INTEGER, start_date TIMESTAMP, end_date TIMESTAMP);
            CREATE TABLE xpengmate_drive_energy (drive_id INTEGER PRIMARY KEY);
            CREATE TABLE xpengmate_export_imports (
                filename TEXT PRIMARY KEY, vin TEXT, timer_start INTEGER, timer_end INTEGER,
                samples INTEGER, drives INTEGER, charges INTEGER, tyre_hours INTEGER,
                imported_at TIMESTAMP);
            INSERT INTO cars VALUES (1, 'TESTVIN0000000001'), (2, 'TESTVIN0000000002');
            """
        )
        for name, vin, start, end in (
            ("a.zip", "TESTVIN0000000001", _epoch(2, 8), _epoch(4, 8)),
            ("b.zip", "TESTVIN0000000002", _epoch(2, 8), _epoch(6, 8)),
        ):
            self.db.execute(
                "INSERT INTO xpengmate_export_imports VALUES (?, ?, ?, ?, 1, 1, 0, 0, ?)",
                (name, vin, start, end, datetime(2026, 3, 9, 12)),
            )
        for drive_id, car_id, day in ((1, 1, 5), (2, 1, 6), (3, 1, 3), (4, 2, 5), (5, 2, 7)):
            self.db.execute(
                "INSERT INTO drives VALUES (?, ?, ?, ?)",
                (drive_id, car_id, datetime(2026, 3, day, 10), datetime(2026, 3, day, 11)),
            )
        for patcher in (
            mock.patch.object(server, "DATABASE_URL", "postgresql://test"),
            mock.patch.object(server.psycopg, "connect", lambda *a, **k: _SqliteConnection(self.db)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_each_vin_gets_the_backlog_of_its_own_car(self):
        payload = await (await self.client.get("/exports")).json()
        self.assertEqual(
            (payload["drives_without_export"], payload["export_covered_until"]),
            (2, _epoch(4, 8)),
        )
        self.assertEqual(sorted(row["filename"] for row in payload["imports"]), ["a.zip", "b.zip"])
        await self.client.put("/config", json={"vin": "TESTVIN0000000002"})
        payload = await (await self.client.get("/exports")).json()
        self.assertEqual(
            (payload["drives_without_export"], payload["export_covered_until"]),
            (1, _epoch(6, 8)),
        )

    async def test_a_failing_count_keeps_the_imports_list(self):
        self.db.execute("DROP TABLE xpengmate_drive_energy")
        with self.assertLogs("xpengmate.history.server", "WARNING"):
            payload = await (await self.client.get("/exports")).json()
        self.assertEqual(sorted(row["filename"] for row in payload["imports"]), ["a.zip", "b.zip"])
        self.assertEqual(
            (payload["drives_without_export"], payload["export_covered_until"]), (None, None)
        )
        self.assertNotIn("error", payload)


class ExportsBusyTest(_ServerCase):
    async def test_busy_is_set_while_a_sync_an_upload_or_an_import_runs(self):
        async def busy() -> bool:
            return (await (await self.client.get("/exports")).json())["busy"]

        self.assertIs(await busy(), False)
        self.service._task = asyncio.create_task(asyncio.sleep(60))
        self.addCleanup(self.service._task.cancel)
        self.assertIs(await busy(), True)
        self.service._task.cancel()
        self.service._uploading = True
        self.assertIs(await busy(), True)
        self.service._uploading = False
        self.service._export_task = asyncio.create_task(asyncio.sleep(60))
        self.addCleanup(self.service._export_task.cancel)
        self.assertIs(await busy(), True)


class HealthzTest(_ServerCase):
    token = "test-token"

    async def test_healthz_needs_no_credentials_and_reveals_nothing(self):
        response = await self.client.get("/healthz")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True})

    async def test_status_still_requires_the_token(self):
        response = await self.client.get("/status")
        self.assertEqual(response.status, 401)


class OrphanCloserLoopTest(_ServerCase):
    async def test_runs_at_start_and_then_on_the_interval(self):
        runs = []
        with (
            mock.patch.object(server, "DATABASE_URL", "postgresql://test"),
            mock.patch.object(server, "ORPHAN_CLOSE_INTERVAL", 0.01),
            mock.patch.object(server.HistoryService, "_close_orphans", lambda self: runs.append(1)),
            mock.patch.object(server.HistoryService, "_keep_capacity", lambda self: None),
        ):
            await self.service.start()
            await asyncio.sleep(0.1)
            await self.service.stop()
        self.assertGreaterEqual(len(runs), 2)

    async def test_does_not_run_without_a_database(self):
        with mock.patch.object(server.HistoryService, "_close_orphans") as close:
            await self.service.start()
            await self.service.stop()
        close.assert_not_called()


def _capacity_db():
    """A car with positions, a charge and the capacity tables; the other car has a battery row."""
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.executescript(
        """
        CREATE TABLE cars (id INTEGER PRIMARY KEY, vin TEXT, efficiency REAL, updated_at TIMESTAMP);
        CREATE TABLE settings (preferred_range TEXT);
        CREATE TABLE xpengmate_battery (car_id INTEGER PRIMARY KEY, usable_kwh REAL NOT NULL,
                                        source TEXT NOT NULL DEFAULT 'setting',
                                        updated_at TIMESTAMP NOT NULL);
        CREATE TABLE xpengmate_capacity_now (car_id INTEGER, capacity_kwh REAL, drives INTEGER);
        CREATE TABLE positions (
            id INTEGER PRIMARY KEY, car_id INTEGER, date TIMESTAMP, battery_level INTEGER,
            rated_battery_range_km REAL, ideal_battery_range_km REAL);
        CREATE TABLE charging_processes (
            id INTEGER PRIMARY KEY, car_id INTEGER, end_date TIMESTAMP, charge_energy_added REAL,
            charge_energy_used REAL, start_battery_level INTEGER, end_battery_level INTEGER,
            start_date TIMESTAMP, start_rated_range_km REAL, start_ideal_range_km REAL);
        CREATE TABLE charges (charging_process_id INTEGER, date TIMESTAMP, charge_energy_added REAL);
        CREATE TABLE drives (car_id INTEGER, end_date TIMESTAMP);
        CREATE TABLE xpengmate_charge_energy_job (created_at TIMESTAMP NOT NULL);
        INSERT INTO cars VALUES (1, 'TESTVIN0000000001', 0.5, NULL), (2, 'TESTVIN0000000002', 0.5, NULL);
        INSERT INTO settings VALUES ('rated');
        INSERT INTO xpengmate_charge_energy_job VALUES ('2026-03-01 00:00:00');
        INSERT INTO charging_processes VALUES (1, 1, '2026-03-10 11:00:00', 26.6, 24.0, 40, 50, '2026-03-10 10:00:00', 180, 180);
        INSERT INTO xpengmate_battery VALUES (2, 70.0, 'setting', '2026-03-01 00:00:00');
        """
    )
    # Rated full ranges 420, 437.5, 440, 450 and 480 km: median 440 km.
    for level, rated in ((100, 420.0), (80, 350.0), (50, 220.0), (40, 180.0), (20, 96.0)):
        db.execute(
            "INSERT INTO positions (car_id, date, battery_level, rated_battery_range_km, ideal_battery_range_km)"
            " VALUES (1, '2026-03-10 12:00:00', ?, ?, ?)",
            (level, rated, rated),
        )
    return db


class SplitChargeEnergyLoopTest(unittest.TestCase):
    def setUp(self):
        self.db = _capacity_db()
        self.addCleanup(self.db.close)
        self.service = server.HistoryService()

    def split(self, usable, vin="TESTVIN0000000001"):
        self.service._config = {"vin": vin, "usable_battery_kwh": usable}
        self.service._split_charge_energy(_SqliteConnection(self.db))

    def battery_rows(self):
        return self.db.execute("SELECT car_id, usable_kwh, source FROM xpengmate_battery").fetchall()

    def measured_drives(self, count):
        self.db.execute("INSERT INTO xpengmate_capacity_now VALUES (1, 85.0, ?)", (count,))

    def efficiency(self):
        return self.db.execute("SELECT efficiency FROM cars WHERE id = 1").fetchone()[0]

    def charge(self):
        return self.db.execute(
            "SELECT charge_energy_added, charge_energy_used FROM charging_processes"
        ).fetchone()

    def test_the_capacity_is_stored_for_the_car_and_drives_the_split_and_the_factor(self):
        self.split("80")
        self.assertEqual(self.battery_rows(), [(1, 80.0, "setting")])
        self.assertEqual(self.charge(), (8.0, 26.6))
        self.assertEqual(self.efficiency(), 0.181818)  # 80 / 440

    def test_without_a_setting_the_measured_capacity_drives_the_split_and_the_factor(self):
        self.measured_drives(10)
        for unset in (None, ""):
            with self.subTest(unset=unset):
                self.split(unset)
                self.assertEqual(self.battery_rows(), [(1, 85.0, "measured")])
                self.assertEqual(self.charge(), (8.5, 26.6))
                self.assertEqual(self.efficiency(), 0.193182)  # 85 / 440

    def test_without_a_setting_and_measured_drives_the_split_is_off_with_one_warning(self):
        self.measured_drives(9)
        with self.assertLogs("xpengmate.history.server", "INFO") as logs:
            self.split(None)
            self.split("")
        self.assertEqual(
            logs.output,
            ["WARNING:xpengmate.history.server:no usable battery capacity: the charge energy split is off"
             " and drives without an export use the range energy; set XPENG_USABLE_BATTERY_KWH or the"
             " usable battery field of the history card, or import exports of 10 drives with a measured"
             " capacity"],
        )
        self.assertEqual(self.battery_rows(), [])
        self.assertEqual(self.charge(), (26.6, 24.0))
        self.assertEqual(self.efficiency(), 0.5)

    def test_a_charge_that_ends_while_no_capacity_applies_is_split_once_one_applies(self):
        self.db.execute("DELETE FROM xpengmate_charge_energy_job")
        self.split(None)
        (served_since,) = self.db.execute("SELECT created_at FROM xpengmate_charge_energy_job").fetchone()
        self.db.execute(
            "INSERT INTO charging_processes VALUES (2, 1, ?, 26.6, 24.0, 40, 50, ?, 180, 180)", (served_since, served_since)
        )
        self.split("80")
        self.assertEqual(
            self.db.execute(
                "SELECT charge_energy_added, charge_energy_used FROM charging_processes WHERE id = 2"
            ).fetchone(),
            (8.0, 26.6),
        )

    def test_an_invalid_capacity_deletes_the_row_and_writes_no_factor(self):
        self.split("80")
        self.db.execute("UPDATE cars SET efficiency = 0.5")
        self.split("abc")
        self.assertEqual(self.battery_rows(), [])
        self.assertEqual(self.efficiency(), 0.5)

    def test_without_the_battery_table_or_its_source_column_the_split_runs_and_one_line_is_logged(self):
        for missing in (
            "DROP TABLE xpengmate_battery",
            "ALTER TABLE xpengmate_battery DROP COLUMN source",
        ):
            with self.subTest(missing=missing):
                self.setUp()
                self.db.execute(missing)
                with self.assertLogs("xpengmate.history.server", "INFO") as logs:
                    self.split("80")
                    self.split("80")
                self.assertEqual(
                    logs.output,
                    ["WARNING:xpengmate.history.server:xpengmate_battery is not migrated yet:"
                     " waiting for the TeslaMate migration"],
                )
                self.assertEqual(self.charge(), (8.0, 26.6))
                self.assertEqual(self.efficiency(), 0.5)


    def test_a_setting_more_than_5_percent_from_the_measured_capacity_is_reported_once_per_car_and_value(self):
        self.measured_drives(9)
        with self.assertNoLogs("xpengmate.history.server", "WARNING"):
            self.split("80")
        self.db.execute("UPDATE xpengmate_capacity_now SET drives = 10")
        self.db.execute("INSERT INTO xpengmate_capacity_now VALUES (2, 85.0, 10)")
        self.db.execute(
            "INSERT INTO positions (car_id, date, battery_level, rated_battery_range_km, ideal_battery_range_km)"
            " SELECT 2, date, battery_level, rated_battery_range_km, ideal_battery_range_km FROM positions WHERE car_id = 1"
        )
        with self.assertLogs("xpengmate.history.server", "WARNING") as logs:
            for setting in ("80", "80", "81", "90", "90", "80"):
                self.split(setting)
            self.split("80", vin="TESTVIN0000000002")
        self.assertEqual(
            logs.output,
            [
                f"WARNING:xpengmate.history.server:the usable capacity setting of {setting} kWh differs by"
                f" more than 5% from the capacity measured from the exports, 85.0 kWh. Keep the setting"
                " when it is the capacity of the pack when new; a stored 87.5 kWh can come from an old"
                " default. To use the measured capacity, clear the usable battery field of the history"
                " card and remove XPENG_USABLE_BATTERY_KWH from .env"
                for setting in ("80.0", "90.0", "80.0", "80.0")
            ],
        )

    def test_each_one_line_warning_shows_again_when_its_condition_returns(self):
        for condition, clear, warning in (
            (
                "DELETE FROM xpengmate_capacity_now",
                "INSERT INTO xpengmate_capacity_now VALUES (1, 85.0, 10)",
                "no usable battery capacity",
            ),
            (
                "ALTER TABLE xpengmate_battery RENAME TO battery_aside",
                "ALTER TABLE battery_aside RENAME TO xpengmate_battery",
                "xpengmate_battery is not migrated yet",
            ),
            (
                "UPDATE positions SET battery_level = battery_level - 100",
                "UPDATE positions SET battery_level = battery_level + 100",
                "no observed range/SOC pairs",
            ),
        ):
            with self.subTest(warning=warning):
                self.setUp()
                self.measured_drives(10)
                with self.assertLogs("xpengmate.history.server", "WARNING") as logs:
                    for statement in (condition, None, clear, condition):
                        if statement:
                            self.db.execute(statement)
                        self.split(None)
                self.assertEqual(sum(warning in line for line in logs.output), 2, logs.output)


class CapacityUpkeepTimeoutTest(unittest.TestCase):
    def test_a_database_that_never_answers_fails_the_upkeep_within_the_connect_timeout(self):
        listener = socket.socket()
        self.addCleanup(listener.close)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        service = server.HistoryService()
        url = f"postgresql://test@127.0.0.1:{listener.getsockname()[1]}/test"
        with (
            mock.patch.object(server, "DATABASE_URL", url),
            self.assertLogs("xpengmate.history.server", "WARNING") as logs,
        ):
            upkeep = threading.Thread(target=service._keep_capacity, daemon=True)
            upkeep.start()
            upkeep.join(15)
            self.assertFalse(upkeep.is_alive())
        self.assertIn("capacity upkeep or charge energy split failed", logs.output[0])


class CapacityUpkeepTest(_ServerCase):
    """The capacity upkeep against a SQLite database, outside the orphan closer."""

    stored_config = {
        "vin": "TESTVIN0000000001",
        "usable_battery_kwh": "80",
        "mode": "api",
        "api_url": "https://example.invalid",
        "api_key": "key",
    }

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.db = _capacity_db()
        self.addCleanup(self.db.close)
        self.db.execute("DELETE FROM xpengmate_battery")
        for patcher in (
            mock.patch.object(server, "DATABASE_URL", "postgresql://test"),
            mock.patch.object(server.psycopg, "connect", lambda *a, **k: _SqliteConnection(self.db)),
            mock.patch.object(server, "LAST_RUN_PATH", os.path.join(self.tmp.name, "last_run.json")),
            mock.patch.object(server, "LOG_PATH", os.path.join(self.tmp.name, "sync.log")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def battery_rows(self):
        return self.db.execute("SELECT car_id, usable_kwh, source FROM xpengmate_battery ORDER BY car_id").fetchall()

    async def rows_at_backfill(self, run):
        """The battery rows when ``run`` starts the backfill."""
        seen = []

        class Process:
            returncode = 0

            async def communicate(self):
                return b"", None

            async def wait(self):
                return 0

        def spawn(*args, **kwargs):
            if "backfill_teslamate.py" in args:
                seen.append(self.battery_rows())
            return Process()

        with mock.patch.object(server.asyncio, "create_subprocess_exec", side_effect=spawn):
            await run()
        return seen

    async def test_an_export_import_and_a_sync_keep_the_capacity_before_the_backfill(self):
        async def upload():
            data = FormData()
            data.add_field("file", EXPORT_ZIP, filename="export.zip")
            response = await self.client.post("/exports", data=data)
            self.assertEqual(response.status, 200)
            await self.service._export_task

        for name, run in (("export import", upload), ("sync", self.service._run_import)):
            with self.subTest(name):
                self.db.execute("DELETE FROM xpengmate_battery")
                self.assertEqual(await self.rows_at_backfill(run), [[(1, 80.0, "setting")]])

    async def test_a_put_of_the_capacity_or_the_vin_keeps_the_capacity_at_once(self):
        await self.client.put("/config", json={"car_name": "G6"})
        self.assertEqual(self.battery_rows(), [])
        await self.client.put("/config", json={"usable_battery_kwh": "75"})
        self.assertEqual(self.battery_rows(), [(1, 75.0, "setting")])
        self.assertEqual(self.db.execute("SELECT efficiency FROM cars WHERE id = 1").fetchone(), (0.170455,))
        await self.client.put("/config", json={"vin": "TESTVIN0000000002"})
        self.assertEqual(self.battery_rows(), [(2, 75.0, "setting")])

    async def test_the_upkeep_runs_while_the_orphan_closer_is_off_or_fails(self):
        for interval in (0, 0.01):
            with self.subTest(orphan_interval=interval):
                self.db.execute("DELETE FROM xpengmate_battery")
                with (
                    mock.patch.object(server, "ORPHAN_CLOSE_INTERVAL", interval),
                    mock.patch.object(server, "close_orphans", side_effect=RuntimeError("orphans")),
                    self.assertLogs("xpengmate.history.server", "WARNING") if interval else contextlib.nullcontext(),
                ):
                    await self.service.start()
                    try:
                        async with asyncio.timeout(5):
                            while not self.battery_rows():
                                await asyncio.sleep(0.01)
                    finally:
                        await self.service.stop()
                self.assertEqual(self.battery_rows(), [(1, 80.0, "setting")])


class UploadReimportsOlderExportsTest(_ServerCase):
    env = {"XPENG_VIN": "TESTVIN0000000001"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        db = sqlite3.connect(":memory:", check_same_thread=False)
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE xpengmate_export_imports (filename TEXT PRIMARY KEY, sha256 TEXT, energy_rules INTEGER)"
        )
        current = server.export_enrich.ENERGY_RULES
        db.executemany(
            "INSERT INTO xpengmate_export_imports VALUES (?, ?, ?)",
            [("old.zip", "old-sha", current - 1), ("current.zip", "current-sha", current)],
        )
        os.makedirs(server.EXPORT_UPLOAD_DIR)
        for name in ("old.zip", "current.zip"):
            Path(server.EXPORT_UPLOAD_DIR, name).write_bytes(EXPORT_ZIP)
        for patcher in (
            mock.patch.object(server, "DATABASE_URL", "postgresql://test"),
            mock.patch.object(server.psycopg, "connect", lambda *a, **k: _SqliteConnection(db)),
            mock.patch.object(server.HistoryService, "_keep_capacity", lambda self: None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def imported(self, *names):
        response, spawn = await self.upload(*names)
        self.assertEqual(response.status, 200)
        importer = spawn.call_args_list[0].args
        self.assertEqual(importer[1], "export_import.py")
        return [os.path.basename(path) for path in importer[2:]]

    async def test_an_upload_also_imports_recorded_zips_under_older_energy_rules(self):
        self.assertEqual(await self.imported("new.zip"), ["new.zip", "old.zip"])

    async def test_an_uploaded_zip_that_is_also_pending_is_imported_once(self):
        self.assertEqual(await self.imported("old.zip"), ["old.zip"])


class SeedFromEnvTest(unittest.TestCase):
    def test_env_fills_only_missing_values_and_keeps_the_stored_config(self):
        stored = {"vin": "TESTVIN0000000002"}
        with mock.patch.dict(
            os.environ, {"XPENG_VIN": "TESTVIN0000000001", "XPENG_CAR_NAME": "Test Car"}
        ):
            seeded = server.seed_from_env(stored)
        self.assertEqual(seeded["vin"], "TESTVIN0000000002")
        self.assertEqual(seeded["car_name"], "Test Car")
        self.assertEqual(stored, {"vin": "TESTVIN0000000002"})


if __name__ == "__main__":
    unittest.main()
