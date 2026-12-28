"""EV outage hold consumes the Sigenergy plant poll, not estimated grid power."""
from types import SimpleNamespace

import pytest

from test_shared_loadpoint_action_guard import _Entry, _Hass


def test_sigenergy_outage_requires_a_terminal_plant_reading():
    from power_sync.automations.ev_grid_outage import ev_grid_outage_active

    hass, entry = _Hass(), _Entry()
    site = hass.data['power_sync'][entry.entry_id]
    site['tesla_coordinator'] = SimpleNamespace(data={'grid_status': 'Inactive'})
    assert not ev_grid_outage_active(hass, entry)
    plant = SimpleNamespace(last_update_success=True, data={'grid_power': 0, 'grid_sensor_connected': False})
    site['sigenergy_coordinator'] = plant
    assert not ev_grid_outage_active(hass, entry)
    for value in (True, '1', 6, None):
        plant.data['on_off_grid_status'] = value
        assert not ev_grid_outage_active(hass, entry)
    for code in (1, 2):
        plant.data['on_off_grid_status'] = code
        assert ev_grid_outage_active(hass, entry)
        plant.data['on_off_grid_status'] = None
        assert ev_grid_outage_active(hass, entry)
        plant.data['on_off_grid_status'] = 0
        plant.last_update_success = False
        assert ev_grid_outage_active(hass, entry)
        plant.last_update_success = True
        assert not ev_grid_outage_active(hass, entry)
    plant.data['on_off_grid_status'] = 2
    entry.options = {**entry.options, 'ev_pause_during_grid_outage': False}
    assert not ev_grid_outage_active(hass, entry)
    entry.options['ev_pause_during_grid_outage'] = True
    assert ev_grid_outage_active(hass, entry)
    site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={})
    assert not ev_grid_outage_active(hass, entry)


@pytest.mark.parametrize('backend', ['generic', 'sigenergy', 'evdc', 'tesla'])
@pytest.mark.parametrize('owner', ['scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus',
                                   'manual', 'manual_solar_surplus', 'solar_surplus', 'boost', 'external'])
def test_outage_only_covers_supported_automatic_modes(backend, owner):
    from power_sync.automations.ev_grid_outage import ev_outage_blocks_automatic_control

    hass, entry = _Hass(), _Entry()
    site = hass.data['power_sync'][entry.entry_id]
    site['sigenergy_coordinator'] = SimpleNamespace(last_update_success=True, data={'on_off_grid_status': 1})
    params = {'charger_type': 'sigenergy' if backend == 'evdc' else backend, 'owner_mode': owner}
    if backend == 'evdc':
        params['sigenergy_charger_type'] = 'evdc'
    assert ev_outage_blocks_automatic_control(hass, entry, params) == (
        backend in {'generic', 'sigenergy'} and owner in {'scheduled', 'price_level_recovery', 'smart_schedule_solar_surplus'}
    )
