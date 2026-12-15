"""Re-read every AMS spool between prints, and hold dispatch until it is done.

Airtho fork (docs/airtho/features.md, "Rescan spools between prints").

``printer_manager`` keeps a persisted per-printer flag that says "a print has run
since the spools were last read". It is raised when a print starts and again when
it ends. While the ``rescan_spools_between_prints`` setting is on, the scheduler
treats a flagged printer as not idle, and starts :meth:`SpoolRescanService.start`
for it as soon as the printer is otherwise free. The flag drops only when every
occupied slot was seen being read, so a failed rescan keeps the queue held and is
tried again every ``retry_after`` seconds.

"Seen being read" is the printer's own report (``ams_status`` main = 2, or a bit in
``tray_reading_bits``), not its acceptance of the command: ``ams_get_rfid`` is
acknowledged before the AMS moves anything. A spool without an RFID tag counts as
read once the AMS has finished trying.
"""

import asyncio
import logging
import time
from collections.abc import Callable

from backend.app.core.tasks import spawn_background_task
from backend.app.services.ams_slot_presence import spool_present
from backend.app.services.printer_manager import printer_manager
from backend.app.utils.tray_ids import unit_label

logger = logging.getLogger(__name__)

_IDLE_STATES = ("IDLE", "FINISH", "FAILED")


class _RescanFailed(Exception):
    """A slot could not be re-read; the message is shown on the waiting queue items."""


class _PrintStarted(Exception):
    """A print started on the printer during the rescan; its end raises the flag again."""


def occupied_slots(ams_units: object) -> list[tuple[int, int]]:
    """``(ams_id, slot)`` of every AMS slot that holds a spool."""
    slots: list[tuple[int, int]] = []
    for unit in ams_units if isinstance(ams_units, list) else []:
        for tray in unit.get("tray") or []:
            present = spool_present(tray)
            if present is None:
                present = bool(tray.get("tray_type"))
            if present:
                slots.append((int(unit["id"]), int(tray["id"])))
    return slots


class SpoolRescanService:
    # How long to wait for the AMS to begin a read, and then to finish it.
    read_start_timeout = 30.0
    read_timeout = 120.0
    # The AMS must report no read for this long before a slot counts as done.
    settle_time = 2.0
    # Unloading heats the nozzle first.
    unload_timeout = 300.0
    attempts_per_slot = 2
    retry_after = 300.0
    poll_interval = 0.25

    def __init__(self) -> None:
        # The setting, refreshed by the scheduler on every pass.
        self.enabled = False
        self._tasks: dict[int, asyncio.Task] = {}
        # printer_id -> (time.monotonic() of the failure, what went wrong)
        self._failures: dict[int, tuple[float, str]] = {}

    @property
    def running(self) -> bool:
        return bool(self._tasks)

    def blocks_dispatch(self, printer_id: int) -> bool:
        return self.enabled and printer_manager.needs_spool_rescan(printer_id)

    def is_due(self, printer_id: int) -> bool:
        """Should a rescan start, as far as this service knows?"""
        if not self.blocks_dispatch(printer_id) or printer_id in self._tasks:
            return False
        failure = self._failures.get(printer_id)
        if failure is not None and time.monotonic() - failure[0] < self.retry_after:
            return False
        # No "ams" key: the printer has not reported its AMS yet (a reconnect).
        status = printer_manager.get_status(printer_id)
        return status is not None and "ams" in status.raw_data

    def hold_reason(self, printer_id: int, printer_name: str) -> str | None:
        """Why the rescan keeps this printer from a job, for the queue row.

        ``Busy:`` marks a reason that resolves itself and notifies nobody. None
        when something else holds the printer, such as a running print.
        """
        if not self.blocks_dispatch(printer_id):
            return None
        status = printer_manager.get_status(printer_id)
        if status is None or status.state not in _IDLE_STATES:
            return None
        failure = self._failures.get(printer_id)
        if failure is not None and printer_id not in self._tasks:
            return f"Spool rescan failed on {printer_name}: {failure[1]}. Trying again every {self.retry_after / 60:.0f} min"
        return f"Busy: {printer_name} (rescanning spools)"

    def start(self, printer_id: int) -> None:
        if printer_id not in self._tasks:
            self._tasks[printer_id] = spawn_background_task(self._run(printer_id), name=f"spool-rescan-{printer_id}")

    def forget_printer(self, printer_id: int) -> None:
        self._failures.pop(printer_id, None)
        task = self._tasks.pop(printer_id, None)
        if task is not None:
            task.cancel()

    async def _run(self, printer_id: int) -> None:
        try:
            await self._rescan(printer_id)
        except _PrintStarted:
            logger.info("Printer %d: spool rescan stopped, a print started", printer_id)
            self._failures.pop(printer_id, None)
        except _RescanFailed as e:
            logger.warning("Printer %d: spool rescan failed, dispatch stays held: %s", printer_id, e)
            self._failures[printer_id] = (time.monotonic(), str(e))
        except Exception as e:
            logger.exception("Printer %d: spool rescan crashed, dispatch stays held", printer_id)
            self._failures[printer_id] = (time.monotonic(), f"unexpected error ({type(e).__name__})")
        else:
            self._failures.pop(printer_id, None)
            printer_manager.set_needs_spool_rescan(printer_id, False)
        finally:
            if self._tasks.get(printer_id) is asyncio.current_task():
                del self._tasks[printer_id]

    async def _rescan(self, printer_id: int) -> None:
        client = printer_manager.get_client(printer_id)
        if client is None:
            raise _RescanFailed("the printer is not connected")
        state = client.state
        slots = occupied_slots(state.raw_data.get("ams"))
        logger.info("Printer %d: rescanning %d spool(s) before the next print: %s", printer_id, len(slots), slots)
        if not slots:
            return

        # The AMS cannot turn a spool whose filament is in the toolhead. A finished
        # print unloads it; a cancelled one may not.
        if state.tray_now == 254:
            raise _RescanFailed("the external spool is loaded, unload it first")
        if state.tray_now != 255:
            logger.info("Printer %d: unloading tray %s for the spool rescan", printer_id, state.tray_now)
            if not client.ams_unload_filament() or not await self._wait_for(
                client, lambda: state.tray_now == 255, self.unload_timeout
            ):
                raise _RescanFailed("the loaded filament could not be unloaded")

        for ams_id, slot in slots:
            await self._read_slot(client, ams_id, slot)

        # A re-read resets the slot's K profile, as after a manual one. Finish that
        # before dispatch is released, so the next print starts with the right one.
        from backend.app.api.routes.printers import _apply_pa_after_refresh

        await asyncio.gather(*(_apply_pa_after_refresh(printer_id, ams_id, slot) for ams_id, slot in slots))
        logger.info("Printer %d: all %d spool(s) rescanned", printer_id, len(slots))

    async def _read_slot(self, client, ams_id: int, slot: int) -> None:
        state = client.state
        label = f"{unit_label(ams_id, client.tray_layout.ams_type(ams_id))} slot {slot + 1}"
        problem = ""
        for _attempt in range(self.attempts_per_slot):
            # A read already under way (a spool just inserted) has to end first.
            await self._wait_for(client, lambda: not state.ams_reading_rfid, self.read_timeout, self.settle_time)
            asked_at = time.monotonic()
            accepted, message = await client.ams_refresh_tray(ams_id, slot)
            if not accepted:
                problem = message
            elif not await self._wait_for(
                client, lambda asked=asked_at: state.ams_rfid_seen_at >= asked, self.read_start_timeout
            ):
                problem = "the AMS did not start reading"
            elif not await self._wait_for(
                client, lambda: not state.ams_reading_rfid, self.read_timeout, self.settle_time
            ):
                problem = "the AMS did not finish reading"
            else:
                return
            # ams_status goes in the log because it is what the decision rests on.
            logger.warning("%s: %s (ams_status=%s)", label, problem, state.ams_status)
        raise _RescanFailed(f"{label}: {problem}")

    async def _wait_for(self, client, condition: Callable[[], bool], timeout: float, hold: float = 0.0) -> bool:
        """Wait until ``condition`` has been true for ``hold`` seconds; False on timeout."""
        deadline = time.monotonic() + timeout
        true_since: float | None = None
        while True:
            if not client.state.connected:
                raise _RescanFailed("the printer disconnected")
            if client.state.state not in _IDLE_STATES:
                raise _PrintStarted
            now = time.monotonic()
            if condition():
                true_since = now if true_since is None else true_since
                if now - true_since >= hold:
                    return True
            else:
                true_since = None
            if now >= deadline:
                return False
            await asyncio.sleep(self.poll_interval)


spool_rescan_service = SpoolRescanService()
