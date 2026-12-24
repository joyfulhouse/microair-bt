"""Scheduling and connection ownership over actual MicroAir transactions."""

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import timedelta

import pytest
from bleak.backends.device import BLEDevice
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.microair_bt.coordinator import MicroAirCoordinator
from custom_components.microair_bt.writes import async_write, scpt_request

from .conftest import (
    DOWNSTAIRS,
    EEPROM,
    LIVE,
    UPSTAIRS,
    BluetoothHarness,
    chunks,
    make_entry,
)


@pytest.fixture
async def coordinator(
    hass: HomeAssistant, ble: BluetoothHarness, monkeypatch: pytest.MonkeyPatch
) -> MicroAirCoordinator:
    monkeypatch.setattr(
        "custom_components.microair_bt.coordinator.monotonic", lambda: ble.now
    )
    entry = make_entry()
    entry.add_to_hass(hass)
    return MicroAirCoordinator(hass, entry)


@pytest.mark.parametrize("source", ["proxy", "local"])
async def test_fresh_route_after_lock(
    coordinator: MicroAirCoordinator, ble: BluetoothHarness, source: str
) -> None:
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    await coordinator.lock.acquire()
    task = asyncio.create_task(coordinator.async_refresh())
    await asyncio.sleep(0)
    assert not ble.resolutions
    replacement = BLEDevice(UPSTAIRS, "EasyStart_88CD", {"source": source})
    ble.routes[UPSTAIRS] = replacement
    coordinator.lock.release()
    await task
    assert ble.connected == [replacement]
    assert ble.resolutions == [(UPSTAIRS, True)]
    assert ble.attempts == [1]
    assert coordinator.data is not None
    assert coordinator.data.live.current_a == 9.2
    assert not ble.clients[0].is_connected


async def test_advertisement_elapsed_gate_and_no_overlap(
    coordinator: MicroAirCoordinator, ble: BluetoothHarness, hass: HomeAssistant
) -> None:
    ble.replies = [chunks(LIVE), chunks(EEPROM), chunks(LIVE)]
    await coordinator.async_start()
    for _ in range(5):
        ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 1
    ble.now += 30
    ble.block = "connect"
    ble.advertise()
    await ble.entered.wait()
    for _ in range(5):
        ble.advertise()
    await asyncio.sleep(0)
    assert len(ble.clients) == 2
    ble.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 2
    assert all(not client.is_connected for client in ble.clients)
    await coordinator.async_shutdown()


async def test_offline_start_and_recovery(
    coordinator: MicroAirCoordinator,
    ble: BluetoothHarness,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ble.present.clear()
    await coordinator.async_start()
    assert not ble.clients
    assert not coordinator.last_update_success
    assert not coordinator.powered
    assert "not advertising" in caplog.text
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.powered
    assert coordinator.last_update_success
    assert coordinator.data is not None
    ble.disappear()
    assert not coordinator.powered
    assert not coordinator.last_update_success
    await coordinator.async_shutdown()
    assert not ble.callbacks
    assert not ble.unavailable_callbacks


async def test_no_route_never_connects(
    coordinator: MicroAirCoordinator,
    ble: BluetoothHarness,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ble.routes.clear()
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert not ble.clients
    assert "No connectable" in caplog.text


async def test_busy_backoff_and_recovery(
    coordinator: MicroAirCoordinator,
    ble: BluetoothHarness,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ble.error_at = "notify"
    await coordinator.async_start()
    assert not coordinator.last_update_success
    assert not ble.clients[0].is_connected
    assert "busy or unavailable" in caplog.text
    ble.now += 30
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 1
    ble.now += 30
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    ble.error_at = None
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 2
    assert coordinator.last_update_success
    await coordinator.async_shutdown()


async def test_polling_pause_persisted_and_independent(
    hass: HomeAssistant, ble: BluetoothHarness
) -> None:
    entry = make_entry(polling_enabled=False)
    entry.add_to_hass(hass)
    coordinator = MicroAirCoordinator(hass, entry)
    await coordinator.async_start()
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not ble.clients
    other = MicroAirCoordinator(hass, make_entry(DOWNSTAIRS))
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    await other.async_refresh()
    assert ble.connected[0].address == DOWNSTAIRS
    assert other.lock is not coordinator.lock
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    await coordinator.async_set_polling(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.polling_enabled
    await coordinator.async_set_polling(False)
    assert entry.options["polling_enabled"] is False
    await coordinator.async_shutdown()
    restarted = MicroAirCoordinator(hass, entry)
    await restarted.async_start()
    assert not restarted.polling_enabled
    assert len(ble.clients) == 2
    await restarted.async_shutdown()
    await other.async_shutdown()


async def test_shutdown_cancels_transaction_and_callbacks(
    coordinator: MicroAirCoordinator, ble: BluetoothHarness, hass: HomeAssistant
) -> None:
    ble.present.clear()
    await coordinator.async_start()
    ble.block = "write"
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    ble.advertise()
    await ble.entered.wait()
    await coordinator.async_shutdown()
    assert not ble.clients[0].is_connected
    assert not ble.callbacks
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 1


async def test_short_eeprom_keeps_live_then_backfills(
    coordinator: MicroAirCoordinator,
    ble: BluetoothHarness,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Bootstrap: live read succeeds, the EEPROM image is short twice (one
    # retry on a fresh connection). The poll still succeeds with live data.
    ble.replies = [chunks(LIVE), chunks(EEPROM[:-3]), chunks(EEPROM[:-3])]
    await coordinator.async_start()
    assert coordinator.last_update_success
    assert coordinator.data is not None
    assert coordinator.data.live.current_a == 9.2
    assert coordinator.data.eeprom is None
    assert len(ble.clients) == 2
    assert all(not client.is_connected for client in ble.clients)
    assert "not readable yet" in caplog.text
    # The next poll tries the image again and backfills it.
    ble.now += 60
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data is not None and coordinator.data.eeprom is not None
    assert coordinator.data.eeprom.model == "398ULBT"
    await coordinator.async_shutdown()


async def test_steady_state_polls_live_only_and_keeps_cached_eeprom(
    coordinator: MicroAirCoordinator, ble: BluetoothHarness, hass: HomeAssistant
) -> None:
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    await coordinator.async_start()
    assert coordinator.data is not None and coordinator.data.eeprom is not None
    cached = coordinator.data.eeprom
    # Within the refresh interval only the small ReadLive request is sent.
    ble.now += 60
    ble.replies = [chunks(LIVE)]
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [payload for _, payload, _ in ble.clients[-1].writes] == [
        b'{"Cmd": ReadLive}'
    ]
    assert coordinator.data is not None and coordinator.data.eeprom is cached
    # A failed refresh once the image is due keeps the cached copy.
    ble.now += 3600
    ble.replies = [chunks(LIVE), chunks(EEPROM[:-3])]
    ble.advertise()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.last_update_success
    assert coordinator.data is not None and coordinator.data.eeprom is cached
    assert len(ble.clients) == 3
    await coordinator.async_shutdown()


@pytest.mark.parametrize("first_read_fails", [False, True])
async def test_unchanged_advertisements_keep_polling(
    coordinator: MicroAirCoordinator,
    ble: BluetoothHarness,
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    first_read_fails: bool,
) -> None:
    from unittest.mock import MagicMock

    from habluetooth.manager import BluetoothManager
    from habluetooth.models import BluetoothServiceInfoBleak
    from homeassistant.components import bluetooth

    class Manager(BluetoothManager):
        def __init__(self) -> None:
            self.deliveries = 0
            super().__init__(bluetooth_adapters=MagicMock(), slot_manager=MagicMock())

        def _discover_service_info(self, info: BluetoothServiceInfoBleak) -> None:
            self.deliveries += 1
            for _, callback in ble.callbacks:
                callback(info, bluetooth.BluetoothChange.ADVERTISEMENT)

    manager = Manager()
    manager.scanner_adv_received(ble.info())
    monkeypatch.setattr(
        bluetooth,
        "async_address_present",
        lambda hass, address, connectable=True: manager.async_address_present(
            address, connectable
        ),
    )
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    if first_read_fails:
        ble.error_at = "notify"
    await coordinator.async_start()
    remove_listener = coordinator.async_add_listener(lambda: None)
    delay = 61 if first_read_fails else 31
    ble.now += delay
    manager.scanner_adv_received(ble.info())
    assert manager.deliveries == 1  # HA suppresses this unchanged advertisement.
    ble.error_at = None
    ble.replies = [chunks(LIVE), chunks(EEPROM)] if first_read_fails else [chunks(LIVE)]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=delay))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 2
    assert coordinator.last_update_success
    assert all(not client.is_connected for client in ble.clients)
    # Pausing while still advertising must prevent any timed connection.
    await coordinator.async_set_polling(False)
    ble.now += 90
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=150))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 2
    remove_listener()
    await coordinator.async_shutdown()


async def test_live_mode_holds_one_connection_and_streams(
    hass: HomeAssistant, ble: BluetoothHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = make_entry(live_mode=True, live_interval=2)
    entry.add_to_hass(hass)
    coordinator = MicroAirCoordinator(hass, entry)

    # Deterministic, fast cadence: end the held session after two live pushes
    # instead of waiting on the real interval timer.
    pushes = 0

    async def fake_sleep(seconds: float) -> None:
        nonlocal pushes
        pushes += 1
        if pushes >= 2:
            coordinator.stopping = True

    monkeypatch.setattr(coordinator, "_sleep", fake_sleep)
    # One EEPROM bootstrap read, then two ReadLive reads over the same link.
    ble.replies = [chunks(EEPROM), chunks(LIVE), chunks(LIVE)]
    await coordinator.async_start()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert coordinator.data is not None
    assert coordinator.data.live.current_a == 9.2
    assert coordinator.data.eeprom is not None
    assert coordinator.data.eeprom.model == "398ULBT"
    # A single connection carried the whole session (not connect-per-read).
    assert len(ble.clients) == 1
    writes = [payload for _, payload, _ in ble.clients[0].writes]
    assert writes == [
        b'{"Cmd": ReadEEP}',
        b'{"Cmd": ReadLive}',
        b'{"Cmd": ReadLive}',
    ]
    assert not ble.clients[0].is_connected
    await coordinator.async_shutdown()


async def test_leaving_live_mode_resumes_polling(
    hass: HomeAssistant, ble: BluetoothHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HA suppresses unchanged advertisements, so the poll must restart itself."""
    monkeypatch.setattr(
        "custom_components.microair_bt.coordinator.monotonic", lambda: ble.now
    )
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    entry = make_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator: MicroAirCoordinator = entry.runtime_data

    streaming = asyncio.Event()
    unsubscribe = coordinator.async_add_listener(
        lambda: streaming.set() if len(ble.clients) == 2 else None
    )
    ble.replies = [chunks(LIVE)]
    hass.config_entries.async_update_entry(entry, options={"live_mode": True})
    async with asyncio.timeout(5):
        await streaming.wait()

    # No advertisement and no clock advance: only the mode change happens. The
    # last connect-per-poll read is still inside its polling interval.
    ble.replies = [chunks(LIVE)]
    hass.config_entries.async_update_entry(entry, options={"live_mode": False})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == 3
    assert all(not client.is_connected for client in ble.clients)
    assert coordinator.last_update_success
    assert coordinator.update_interval is not None
    unsubscribe()


async def test_resuming_polling_discards_the_old_settings(
    coordinator: MicroAirCoordinator, ble: BluetoothHarness, hass: HomeAssistant
) -> None:
    """The OEM app may have changed settings while polling was paused for it."""
    ble.replies = [chunks(LIVE), chunks(EEPROM)]
    await coordinator.async_start()
    assert coordinator.data is not None and coordinator.data.eeprom is not None
    await coordinator.async_set_polling(False)
    changed = bytearray(EEPROM)
    changed[908] = 7
    ble.replies = [chunks(LIVE), chunks(bytes(changed))]
    ble.block = "connect"
    await coordinator.async_set_polling(True)
    await ble.entered.wait()
    # Nothing old is on show while the first read is still under way.
    assert coordinator.data.eeprom is None
    ble.release.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.data.eeprom is not None
    assert coordinator.data.eeprom.scpt_minutes == 7
    await coordinator.async_shutdown()


@pytest.fixture
async def live(
    hass: HomeAssistant, ble: BluetoothHarness, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[MicroAirCoordinator]:
    """A held live session, idle after its first read. Its interval never elapses."""
    monkeypatch.setattr(
        "custom_components.microair_bt.coordinator.monotonic", lambda: ble.now
    )
    ble.replies = [chunks(EEPROM), chunks(LIVE)]
    entry = make_entry(live_mode=True, live_interval=3600)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    coordinator: MicroAirCoordinator = entry.runtime_data
    await wait_for(lambda: coordinator.data is not None)
    yield coordinator
    ble.release.set()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def wait_for(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0)


@pytest.mark.parametrize("link_fails", [False, True])
async def test_leaving_live_mode_during_a_read_takes_effect_at_once(
    hass: HomeAssistant,
    ble: BluetoothHarness,
    live: MicroAirCoordinator,
    link_fails: bool,
) -> None:
    ble.block = "write"
    ble.replies = [chunks(LIVE), chunks(LIVE)]
    ble.advertise()  # wakes the session into its next read
    await ble.entered.wait()
    hass.config_entries.async_update_entry(
        live.entry, options={**live.entry.options, "live_mode": False}
    )
    ble.block = None
    if link_fails:
        ble.replies = [[b'{"Sts": Fail}'], chunks(LIVE)]
    ble.release.set()
    # Neither the 1 h live interval nor the backoff may delay the switch.
    await wait_for(lambda: len(ble.clients) == 2 and live.update_interval is not None)
    assert live.last_update_success
    assert not ble.clients[0].is_connected


async def test_live_reads_keep_entities_available_without_advertisements(
    hass: HomeAssistant, ble: BluetoothHarness, live: MicroAirCoordinator
) -> None:
    ble.replies = [chunks(LIVE)]
    ble.disappear()
    assert not live.powered
    await wait_for(lambda: live.last_update_success)
    assert live.powered
    assert len(ble.clients) == 1 and ble.clients[0].is_connected
    current = hass.states.get("sensor.easystart_88cd_current")
    assert current is not None and current.state == "9.2"


async def test_enabling_polling_twice_does_not_wait_for_the_live_session(
    ble: BluetoothHarness, live: MicroAirCoordinator
) -> None:
    ble.replies = [chunks(LIVE)]
    async with asyncio.timeout(5):
        await live.async_set_polling(True)
    assert ble.clients[0].is_connected
    # Already on: there was no pause, so the settings are still trusted.
    assert live.data is not None and live.data.eeprom is not None


async def test_manual_refresh_keeps_a_lost_live_link_unavailable(
    ble: BluetoothHarness, live: MicroAirCoordinator
) -> None:
    ble.replies = [[b'{"Sts": Fail}']]
    ble.advertise()
    await wait_for(lambda: not live.last_update_success)
    await live.async_refresh()
    assert not live.last_update_success


async def test_powered_goes_off_when_a_read_failed_first(
    hass: HomeAssistant, ble: BluetoothHarness, loaded: MockConfigEntry
) -> None:
    """The usual end of a cooling call: a read fails, then the adverts expire."""
    coordinator: MicroAirCoordinator = loaded.runtime_data
    ble.advertise()
    ble.error_at = "notify"
    coordinator._next_poll = 0.0
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    powered = hass.states.get("binary_sensor.easystart_88cd_powered")
    assert powered is not None and powered.state == "on"
    ble.disappear()
    powered = hass.states.get("binary_sensor.easystart_88cd_powered")
    assert powered is not None and powered.state == "off"


@pytest.mark.parametrize("change", ["option", "pause"])
async def test_polling_continues_after_a_write(
    hass: HomeAssistant,
    ble: BluetoothHarness,
    loaded: MockConfigEntry,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """HA suppresses unchanged advertisements, so only the timer can poll again."""
    coordinator: MicroAirCoordinator = loaded.runtime_data
    monkeypatch.setattr(
        "custom_components.microair_bt.coordinator.monotonic", lambda: ble.now
    )
    coordinator._next_poll = ble.now + 30
    coordinator._eeprom_at = ble.now
    idle = LIVE[:4] + bytes(2) + LIVE[6:]
    ble.replies = [
        chunks(idle),
        chunks(EEPROM),
        [b'{"Sts": Success}'],
        chunks(EEPROM),
    ]
    if change == "option":
        hass.config_entries.async_update_entry(loaded, options={"allow_running": True})
        await hass.async_block_till_done()
        await async_write(coordinator, scpt_request(EEPROM[908]))
    else:
        ble.block = "write"
        write = asyncio.create_task(async_write(coordinator, scpt_request(EEPROM[908])))
        await ble.entered.wait()
        pause = asyncio.create_task(coordinator.async_set_polling(False))
        await wait_for(lambda: not coordinator.polling_enabled)
        await coordinator.async_set_polling(True)
        ble.block = None
        ble.release.set()
        await asyncio.gather(write, pause)
    await hass.async_block_till_done(wait_background_tasks=True)

    connections = len(ble.clients)
    ble.now += 31
    ble.replies = [chunks(LIVE)]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=31))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(ble.clients) == connections + 1
    assert coordinator.data is not None
    assert coordinator.data.live.current_a == 9.2
