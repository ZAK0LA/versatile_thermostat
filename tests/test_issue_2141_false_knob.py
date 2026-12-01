# pylint: disable=protected-access, unused-argument, redefined-outer-name, unused-import
"""Issue #2141 - a TRV answer to a VTherm command must never be taken as a knob change.

Overnight, a VTherm following its TRVs switched to preset NONE without any knob gesture:
- the TRV stores an off-grid regulated setpoint on the lower step of its grid (20.3 -> 20.0)
- the TRV answers late with the previous setpoint, or misses the last command
- the TRV comes back from unavailable holding an old setpoint
"""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from homeassistant.components.climate import HVACAction

from custom_components.versatile_thermostat.const import CONF_UNDERLYING_LIST
from custom_components.versatile_thermostat.underlyings import UnderlyingClimate
from custom_components.versatile_thermostat.vtherm_hvac_mode import VThermHvacMode_HEAT
from custom_components.versatile_thermostat.vtherm_preset import VThermPreset
from .commons import (
    DOMAIN,
    MockConfigEntry,
    PARTIAL_CLIMATE_NOT_REGULATED_CONFIG,
    create_and_register_mock_climate,
    create_thermostat,
    get_tz,
)
from .test_issue_2141 import knob_thermostat, report  # noqa: F401


@pytest.fixture
async def two_trv_thermostat(hass, skip_hass_states_is_state, skip_turn_on_off_heater, skip_send_event):
    """A heating over_climate VTherm following two TRVs with a 0.5 grid"""
    for name in ("trv1", "trv2"):
        await create_and_register_mock_climate(hass, name, name, {}, hvac_mode=VThermHvacMode_HEAT, hvac_action=HVACAction.OFF)
    data = PARTIAL_CLIMATE_NOT_REGULATED_CONFIG | {CONF_UNDERLYING_LIST: ["climate.trv1", "climate.trv2"]}
    entry = MockConfigEntry(domain=DOMAIN, title="TheOverClimateMockName", unique_id="uniqueId", data=data)
    entity = await create_thermostat(hass, entry, "climate.theoverclimatemockname")
    entity.set_follow_underlying_temp_change(True)
    await hass.async_block_till_done()
    entity._on_external_command_received()
    for under in entity._underlyings:
        under._last_off_sent_datetime = None
    entity._state_manager.current_state.set_hvac_mode(VThermHvacMode_HEAT)
    entity.requested_state.set_hvac_mode(VThermHvacMode_HEAT)
    entity._attr_target_temperature_step = 0.1
    with patch.object(UnderlyingClimate, "target_temperature_step", new_callable=PropertyMock, return_value=0.5):
        yield entity
    entity.remove_thermostat()


async def play(hass, entity, under, reported):
    """The TRV reports `reported` and holds it during the whole debounce. Returns the requested preset"""
    callbacks = []
    await report(hass, under, reported)
    with (
        patch("custom_components.versatile_thermostat.thermostat_climate.async_call_later", side_effect=lambda h, d, cb: (callbacks.append(cb), lambda: None)[1]),
        patch.object(entity, "update_states", new=AsyncMock()),
    ):
        entity._consider_underlying_temperature_candidate(under, reported)
        for cb in callbacks:
            await cb(None)
    return entity.requested_state.preset


def send(entity, under, *temperatures, at=None):
    """VTherm sends the setpoints to the TRV, at `at` (now by default)"""
    if at is not None:
        entity._set_now(at)
    for temperature in temperatures:
        under._remember_sent_temperature(temperature)


@pytest.mark.parametrize(
    "sent,reported",
    [
        (20.3, 20.0),  # the TRV truncates to its 0.5 grid
        (20.4, 20.0),
        (20.25, 20.0),
        (20.8, 20.5),
        (23.6, 23.5),
        (20.3, 20.5),  # the TRV rounds to nearest
    ],
)
async def test_off_grid_setpoint_stored_on_trv_grid_is_an_echo(hass, knob_thermostat, sent, reported):
    """VTherm sends an off-grid regulated setpoint, the TRV stores a step of its grid"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    entity.requested_state.set_preset(VThermPreset.ECO)
    send(entity, under, sent)
    assert await play(hass, entity, under, reported) == VThermPreset.ECO
    assert entity._underlying_temperature_status[under.entity_id] == "echo_possible"


@pytest.mark.parametrize("sent,reported", [(21.0, 21.5), (21.0, 20.5), (20.3, 21.0)])
async def test_one_full_step_is_still_a_knob_change(hass, knob_thermostat, sent, reported):
    """A knob step is still adopted, from a setpoint on the grid or not"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    entity.requested_state.set_preset(VThermPreset.ECO)
    send(entity, under, sent)
    assert await play(hass, entity, under, reported) == VThermPreset.NONE
    assert entity._underlying_temperature_status[under.entity_id] == "accepted"


async def test_late_answer_to_previous_command_is_an_echo(hass, knob_thermostat):
    """VTherm sends 19.0 then 19.5; the TRV reports 19.0 late (or missed 19.5)"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    entity.requested_state.set_preset(VThermPreset.ECO)
    now = datetime.now(tz=get_tz(hass))
    send(entity, under, 19.0, at=now)
    send(entity, under, 19.5, at=now + timedelta(seconds=40))
    entity._set_now(now + timedelta(seconds=90))
    assert under.recent_sent_temperatures == [19.0, 19.5]
    assert await play(hass, entity, under, 19.0) == VThermPreset.ECO
    assert entity._underlying_temperature_status[under.entity_id] == "echo_possible"


async def test_old_sent_setpoint_is_forgotten(hass, knob_thermostat):
    """A setpoint sent more than 2 minutes ago is no longer an echo: going back to it is a knob change"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    entity.requested_state.set_preset(VThermPreset.ECO)
    now = datetime.now(tz=get_tz(hass))
    send(entity, under, 19.0, at=now)
    send(entity, under, 19.5, at=now + timedelta(seconds=30))
    entity._set_now(now + timedelta(minutes=3))
    assert under.recent_sent_temperatures == []
    assert await play(hass, entity, under, 19.0) == VThermPreset.NONE


async def test_recent_sent_history_is_bounded(hass, knob_thermostat):
    """Only the 5 last setpoints are kept"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    send(entity, under, 18.0, 18.5, 19.0, 19.5, 20.0, 20.5, 21.0, at=datetime.now(tz=get_tz(hass)))
    assert under.recent_sent_temperatures == [19.0, 19.5, 20.0, 20.5, 21.0]
    assert under.last_sent_temperature == 21.0


async def test_back_from_unavailable_with_old_setpoint_resyncs(hass, knob_thermostat):
    """Zigbee drop / Z2M restart: the TRV comes back holding an old setpoint, VTherm sends its own again"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    entity.requested_state.set_preset(VThermPreset.ECO)
    send(entity, under, 19.5, at=datetime.now(tz=get_tz(hass)) - timedelta(minutes=10))
    entity._set_now(datetime.now(tz=get_tz(hass)))
    with (
        patch("custom_components.versatile_thermostat.thermostat_climate.async_call_later") as call_later,
        patch.object(entity, "update_states", new=AsyncMock()),
        patch.object(under, "set_temperature", new=AsyncMock()) as set_temperature,
    ):
        hass.states.async_set(under.entity_id, "unavailable", {})
        await hass.async_block_till_done()
        hass.states.async_set(under.entity_id, "heat", {"temperature": 18.0})
        await hass.async_block_till_done()
    call_later.assert_not_called()
    set_temperature.assert_awaited_once()
    assert set_temperature.await_args.args[0] == 19.5
    assert entity._underlying_temperature_status[under.entity_id] == "resync"
    assert entity.requested_state.preset == VThermPreset.ECO


async def test_back_from_unavailable_with_vtherm_setpoint_sends_nothing(hass, knob_thermostat):
    """The TRV comes back holding the VTherm setpoint: nothing to send"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    entity.requested_state.set_preset(VThermPreset.ECO)
    send(entity, under, 19.5)
    with (
        patch("custom_components.versatile_thermostat.thermostat_climate.async_call_later") as call_later,
        patch.object(entity, "update_states", new=AsyncMock()),
        patch.object(under, "set_temperature", new=AsyncMock()) as set_temperature,
    ):
        hass.states.async_set(under.entity_id, "unavailable", {})
        await hass.async_block_till_done()
        hass.states.async_set(under.entity_id, "heat", {"temperature": 19.5})
        await hass.async_block_till_done()
    call_later.assert_not_called()
    set_temperature.assert_not_awaited()
    assert entity.requested_state.preset == VThermPreset.ECO


async def test_two_trvs_answer_differently_then_knob(hass, two_trv_thermostat):
    """Two TRVs: one stores the regulated setpoint on its grid, the other answers late.
    Neither is a knob change. A real knob change on one of them is still adopted."""
    entity = two_trv_thermostat
    trv1, trv2 = entity._underlyings
    entity.requested_state.set_preset(VThermPreset.ECO)
    now = datetime.now(tz=get_tz(hass))
    for under in (trv1, trv2):
        send(entity, under, 22.5, at=now)
        send(entity, under, 23.6, at=now + timedelta(seconds=60))
    assert await play(hass, entity, trv1, 23.5) == VThermPreset.ECO
    assert await play(hass, entity, trv2, 22.5) == VThermPreset.ECO
    assert entity._underlying_temperature_status == {trv1.entity_id: "echo_possible", trv2.entity_id: "echo_possible"}

    assert await play(hass, entity, trv1, 24.5) == VThermPreset.NONE
    assert entity.requested_state.target_temperature == 24.5
    assert trv1.last_sent_temperature == 24.5


async def test_diagnostics_expose_recent_sent_temperatures(hass, knob_thermostat):
    """The tracking diagnostics show the recent setpoints of each TRV"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    send(entity, under, 19.0, 19.5, at=datetime.now(tz=get_tz(hass)))
    entity.update_custom_attributes()
    tracking = entity.extra_state_attributes["vtherm_over_climate"]["underlying_temperature_tracking"]
    assert tracking["underlyings"][under.entity_id]["recent_sent_temperatures"] == [19.0, 19.5]


async def test_knob_back_to_a_recent_setpoint_once_the_trv_applied_the_last_one(hass, knob_thermostat):
    """VTherm sends 22.0 (eco) then 23.0; the TRV reports 23.0: the last command is applied.
    Turning the knob back to 22.0 within 2 minutes is a knob change, not a late answer."""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    entity.requested_state.set_preset(VThermPreset.ECO)
    now = datetime.now(tz=get_tz(hass))
    send(entity, under, 22.0, at=now)
    send(entity, under, 23.0, at=now + timedelta(seconds=20))
    assert await play(hass, entity, under, 23.0) == VThermPreset.ECO
    assert under.recent_sent_temperatures == [23.0]

    entity._set_now(now + timedelta(seconds=40))
    assert await play(hass, entity, under, 22.0) == VThermPreset.NONE
    assert entity._underlying_temperature_status[under.entity_id] == "accepted"
    assert entity.requested_state.target_temperature == 22.0


async def test_same_knob_change_twice_within_two_minutes(hass, knob_thermostat):
    """Knob 23.0 -> 22.0 adopted, VTherm set back to 23.0, the TRV applies it, knob 23.0 -> 22.0 again"""
    entity = knob_thermostat
    under = entity.underlying_entity(0)
    now = datetime.now(tz=get_tz(hass))
    send(entity, under, 23.0, at=now)
    assert await play(hass, entity, under, 22.0) == VThermPreset.NONE
    assert under.recent_sent_temperatures == [22.0]

    send(entity, under, 23.0, at=now + timedelta(seconds=20))
    entity.requested_state.set_target_temperature(23.0)
    assert await play(hass, entity, under, 23.0) == VThermPreset.NONE
    assert entity._underlying_temperature_status[under.entity_id] == "echo_possible"

    entity._set_now(now + timedelta(seconds=40))
    assert await play(hass, entity, under, 22.0) == VThermPreset.NONE
    assert entity._underlying_temperature_status[under.entity_id] == "accepted"
    assert entity.requested_state.target_temperature == 22.0
