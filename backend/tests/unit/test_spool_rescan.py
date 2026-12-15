"""Every AMS spool is re-read between prints, and dispatch waits for it (Airtho fork).

The rescan is judged by what the AMS reports, not by the printer accepting the
command, so these tests drive a real ``BambuMQTTClient`` against a small AMS
that answers ``ams_get_rfid`` at once and reports the read afterwards.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import backend.app.models  # noqa: F401 - populate Base.metadata
from backend.app.core.database import Base
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.services import spool_rescan, usage_tracker
from backend.app.services.bambu_mqtt import BambuMQTTClient
from backend.app.services.print_scheduler import PrintScheduler
from backend.app.services.printer_manager import PrinterManager
from backend.app.services.spool_rescan import SpoolRescanService, occupied_slots

PID = 1
IDLE, READING, ASSIST = 0, 2 << 8, 3 << 8


class FakeAms:
    """A P1S with one AMS. ``exist`` is tray_exist_bits; ``stuck`` slots never start reading."""

    def __init__(self, exist="f", stuck=(), tray_now="255"):
        self.read: list[int] = []
        self.unloads = 0
        self.stuck = set(stuck)
        self.refuse = False
        self.reports_status = True
        self.client = BambuMQTTClient(ip_address="10.0.0.1", serial_number="P1S", access_code="c", model="P1S")
        self.client._client = MagicMock()
        self.client._client.publish.side_effect = self._publish
        self.client.state.connected = True
        self.client.state.state = "FINISH"
        trays = [{"id": str(i), "tray_type": "PETG", "tray_info_idx": "GFG00"} for i in range(4)]
        self.push(ams={"ams": [{"id": "0", "tray": trays}], "tray_exist_bits": exist, "tray_now": tray_now})

    def push(self, **fields):
        self.client._process_message({"print": {"command": "push_status", **fields}})

    def _publish(self, _topic, body, **_kw):
        command = json.loads(body).get("print", {})
        if command.get("command") == "ams_get_rfid":
            result = {"result": "FAIL", "reason": "BUSY"} if self.refuse else {"result": "SUCCESS"}
            self.client._process_message({"print": {**command, **result}})
            if not self.refuse and command["slot_id"] not in self.stuck:
                asyncio.get_running_loop().create_task(self._read(command["slot_id"]))
        elif command.get("command") == "ams_change_filament":
            self.unloads += 1
            asyncio.get_running_loop().call_later(0.02, lambda: self.push(ams={"tray_now": "255"}))

    async def _read(self, slot):
        await asyncio.sleep(0.02)
        self.push(
            **({"ams_status": READING} if self.reports_status else {"ams": {"tray_reading_bits": f"{1 << slot:x}"}})
        )
        await asyncio.sleep(0.02)
        self.read.append(slot)
        self.push(**({"ams_status": IDLE} if self.reports_status else {"ams": {"tray_reading_bits": "0"}}))


class RecordedP1S(FakeAms):
    """Answers a re-read with what 3DP 2 sent on 2026-12-15 (P1S, firmware 01.10.00.00).

    ``ams_status`` never appears, the slot's data goes blank during the read, and
    ``tray_now`` names slots although nothing is loaded. Seconds are from the command.
    """

    SPEED = 400

    async def _read(self, slot):
        tray = {"id": str(slot), "tray_type": "PETG", "tray_info_idx": "GFG00"}
        blank = {"ams": [{"id": "0", "tray": [{"id": str(slot)}]}]}
        elapsed = 0.0
        for at, ams in (
            (2.6, blank),
            (6.6, {"tray_pre": str(slot), "tray_reading_bits": f"{1 << slot:x}"}),
            (8.6, {"tray_now": "2", "tray_pre": "2"}),
            (10.6, {"tray_now": "255", "tray_pre": "255"}),
            (12.6, {**blank, "tray_now": str(slot), "tray_pre": str(slot)}),
            (24.7, {"ams": [{"id": "0", "tray": [tray]}], "tray_read_done_bits": "c"}),
            (28.8, {"tray_now": "255", "tray_pre": "255"}),
            (32.8, {"tray_reading_bits": "0"}),
        ):
            await asyncio.sleep((at - elapsed) / self.SPEED)
            elapsed = at
            self.push(ams=ams)
        self.read.append(slot)


@pytest.fixture
def rig(monkeypatch):
    """A manager and service over a FakeAms, with short timeouts and the flag raised."""

    def build(ams: FakeAms):
        manager = PrinterManager()
        manager._clients[PID] = ams.client
        ams.client.check_staleness = lambda: True
        manager.set_needs_spool_rescan(PID, True)
        monkeypatch.setattr(spool_rescan, "printer_manager", manager)
        service = SpoolRescanService()
        service.enabled = True
        service.read_start_timeout = service.read_timeout = service.unload_timeout = 0.2
        service.settle_time, service.poll_interval = 0.03, 0.005
        return manager, service

    reapply = AsyncMock()
    monkeypatch.setattr("backend.app.api.routes.printers._apply_pa_after_refresh", reapply)
    build.reapply = reapply
    return build


async def _run(service):
    service.start(PID)
    await service._tasks[PID]


class TestRescan:
    async def test_reads_every_occupied_slot_then_releases(self, rig):
        ams = FakeAms(exist="b")  # slot 3 of 4 is empty
        manager, service = rig(ams)

        await _run(service)

        assert ams.read == [0, 1, 3]
        assert not manager.needs_spool_rescan(PID)
        assert not service.blocks_dispatch(PID)
        assert [c.args for c in rig.reapply.await_args_list] == [(PID, 0, 0), (PID, 0, 1), (PID, 0, 3)]

    async def test_held_while_running(self, rig):
        manager, service = rig(FakeAms())
        service.start(PID)
        await asyncio.sleep(0.03)
        assert service.blocks_dispatch(PID)
        assert service.hold_reason(PID, "3DP") == "Busy: 3DP (rescanning spools)"
        await service._tasks[PID]
        assert service.hold_reason(PID, "3DP") is None

    async def test_read_seen_through_tray_reading_bits(self, rig):
        ams = FakeAms()
        ams.reports_status = False
        manager, service = rig(ams)
        await _run(service)
        assert ams.read == [0, 1, 2, 3]
        assert not manager.needs_spool_rescan(PID)

    async def test_sequence_recorded_from_a_p1s(self, rig):
        ams = RecordedP1S(exist="c")
        manager, service = rig(ams)
        service.read_start_timeout = service.read_timeout = 1.0
        await _run(service)
        assert ams.read == [2, 3]
        assert ams.client._client.publish.call_count == 2  # one command per slot, no retries
        assert ams.unloads == 0
        assert not manager.needs_spool_rescan(PID)

    async def test_assist_status_is_not_a_read(self, rig):
        """ams_status rests at 768 (assist) on some printers; only main 2 is a read."""
        ams = FakeAms(stuck=[0])
        ams.push(ams_status=ASSIST)
        manager, service = rig(ams)
        await _run(service)
        assert manager.needs_spool_rescan(PID)

    async def test_accepted_but_never_read_keeps_the_hold(self, rig):
        ams = FakeAms(stuck=[2])
        manager, service = rig(ams)
        await _run(service)
        assert manager.needs_spool_rescan(PID)
        reason = service.hold_reason(PID, "3DP")
        assert reason.startswith("Spool rescan failed on 3DP: AMS-A slot 3: the AMS did not start reading")
        assert not PrintScheduler._is_busy_only(reason)

    async def test_refusal_keeps_the_hold_and_is_retried_later(self, rig):
        ams = FakeAms()
        ams.refuse = True
        manager, service = rig(ams)
        await _run(service)
        assert manager.needs_spool_rescan(PID)
        assert not service.is_due(PID)

        service.retry_after = 0
        assert service.is_due(PID)
        ams.refuse = False
        await _run(service)
        assert not manager.needs_spool_rescan(PID)

    async def test_loaded_filament_is_unloaded_first(self, rig):
        ams = FakeAms(tray_now="1")
        manager, service = rig(ams)
        await _run(service)
        assert ams.unloads == 1
        assert ams.read == [0, 1, 2, 3]
        assert not manager.needs_spool_rescan(PID)

    async def test_print_started_meanwhile_stops_without_failing(self, rig):
        ams = FakeAms(stuck=[0])
        manager, service = rig(ams)
        service.start(PID)
        await asyncio.sleep(0.03)
        ams.client.state.state = "RUNNING"
        await service._tasks[PID]
        assert manager.needs_spool_rescan(PID)
        assert service._failures == {}
        assert service.hold_reason(PID, "3DP") is None  # the print holds it

    async def test_disconnect_keeps_the_hold(self, rig):
        ams = FakeAms(stuck=[0])
        manager, service = rig(ams)
        service.start(PID)
        await asyncio.sleep(0.03)
        ams.client.state.connected = False
        await service._tasks[PID]
        assert manager.needs_spool_rescan(PID)
        assert "disconnected" in service._failures[PID][1]

    async def test_no_ams_has_nothing_to_read(self, rig):
        ams = FakeAms()
        ams.client.state.raw_data["ams"] = []
        manager, service = rig(ams)
        await _run(service)
        assert not manager.needs_spool_rescan(PID)

    async def test_waits_for_the_first_ams_report(self, rig):
        ams = FakeAms()
        _manager, service = rig(ams)
        assert service.is_due(PID)
        del ams.client.state.raw_data["ams"]
        assert not service.is_due(PID)
        assert service.blocks_dispatch(PID)

    async def test_setting_off_never_blocks(self, rig):
        _manager, service = rig(FakeAms())
        service.enabled = False
        assert not service.blocks_dispatch(PID)
        assert not service.is_due(PID)


def test_slot_without_presence_bit_is_judged_by_its_filament():
    trays = [{"id": 0, "tray_type": "PLA"}, {"id": 1, "tray_type": ""}, {"id": 2, "tray_type": "", "exists": True}]
    assert occupied_slots([{"id": 0, "tray": trays}]) == [(0, 0), (0, 2)]
    assert occupied_slots(None) == []


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Printer(id=PID, name="3DP", serial_number="S", ip_address="10.0.0.1", access_code="x", model="P1S"))
        db.add(Settings(key="rescan_spools_between_prints", value="true"))
        await db.commit()
    yield maker
    await engine.dispose()


class TestPersistence:
    async def test_flag_survives_a_restart(self, sessions):
        with patch("backend.app.core.database.async_session", sessions):
            manager = PrinterManager()
            manager.set_needs_spool_rescan(PID, True)
            await manager._persist_needs_spool_rescan(PID)

            restarted = PrinterManager()
            await restarted.load_needs_spool_rescan_from_db()
            assert restarted.needs_spool_rescan(PID)

            restarted.set_needs_spool_rescan(PID, False)
            await restarted._persist_needs_spool_rescan(PID)
            again = PrinterManager()
            await again.load_needs_spool_rescan_from_db()
            assert not again.needs_spool_rescan(PID)


class TestSchedulerGate:
    @pytest.fixture
    def scheduler(self, rig, monkeypatch):
        manager, service = rig(FakeAms())
        service.start = MagicMock()
        monkeypatch.setattr("backend.app.services.print_scheduler.printer_manager", manager)
        monkeypatch.setattr("backend.app.services.print_scheduler.spool_rescan_service", service)
        return SimpleNamespace(it=PrintScheduler(), manager=manager, service=service)

    async def test_idle_only_after_the_rescan(self, scheduler):
        assert not scheduler.it._is_printer_idle(PID)
        assert scheduler.it._is_printer_idle(PID, ignore_spool_rescan=True)
        assert scheduler.it._pinned_hold_reason(PID, "3DP", False) == "Busy: 3DP (rescanning spools)"
        scheduler.manager.set_needs_spool_rescan(PID, False)
        assert scheduler.it._is_printer_idle(PID)

    async def test_pass_starts_the_rescan_with_an_empty_queue(self, scheduler, sessions):
        async with sessions() as db:
            await scheduler.it._start_spool_rescans(db)
        scheduler.service.start.assert_called_once_with(PID)

    async def test_setting_is_read_every_pass(self, scheduler, sessions):
        async with sessions() as db:
            (await db.get(Settings, 1)).value = "false"
            await db.commit()
            await scheduler.it._start_spool_rescans(db)
        scheduler.service.start.assert_not_called()
        assert scheduler.it._is_printer_idle(PID)

    async def test_waits_for_usage_to_be_booked(self, scheduler, sessions, monkeypatch):
        monkeypatch.setattr(usage_tracker, "_completing", {PID})
        async with sessions() as db:
            await scheduler.it._start_spool_rescans(db)
        scheduler.service.start.assert_not_called()

    async def test_not_while_a_queue_item_is_printing(self, scheduler, sessions):
        async with sessions() as db:
            db.add(PrintQueueItem(printer_id=PID, status="printing", position=1))
            await db.commit()
            await scheduler.it._start_spool_rescans(db)
        scheduler.service.start.assert_not_called()

    async def test_not_before_the_plate_is_confirmed_clear(self, scheduler, sessions):
        scheduler.manager.set_awaiting_plate_clear(PID, True)
        async with sessions() as db:
            await scheduler.it._start_spool_rescans(db)
        scheduler.service.start.assert_not_called()
        assert "plate" in scheduler.it._pinned_hold_reason(PID, "3DP", False)

    async def test_model_job_names_the_rescan(self, scheduler, sessions):
        async with sessions() as db:
            assert await scheduler.it._find_idle_printer_for_model(db, "P1S", set()) == (
                None,
                "Busy: 3DP (rescanning spools)",
            )
            scheduler.service._failures[PID] = (0.0, "AMS-A slot 1: BUSY")
            _pid, reason = await scheduler.it._find_idle_printer_for_model(db, "P1S", set())
        assert reason.startswith("Spool rescan failed on 3DP: AMS-A slot 1: BUSY")
