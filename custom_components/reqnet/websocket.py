# Copyright 2026 Przemysław Szczerbak (@pszczerbak)
# SPDX-License-Identifier: Apache-2.0

"""Read-only live samples, independent of recorded sensor state."""
from time import time_ns

import probatio
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv, entity_registry as er

from .const import DOMAIN
from .coordinator import ReqnetCoordinator

WORK_CHANNELS = (
    ("supply_airflow", "supply_fan_output", 3, 65),
    ("extract_airflow", "extract_fan_output", 4, 66),
)


def matches_sensor(row, entry, unique_id):
    """Check that the current registry row is the expected enabled entity."""
    return (row is not None and row.domain == "sensor" and row.platform == DOMAIN and
            row.config_entry_id == entry.entry_id and row.unique_id == unique_id and row.disabled_by is None)


@websocket_api.websocket_command({
    probatio.Required("type"): f"{DOMAIN}/subscribe_work_samples",
    probatio.Required("entity_id"): cv.entity_domain("sensor"),
})
@callback
def subscribe_work_samples(hass, connection, message):
    """Subscribe to the work samples backing one registered airflow sensor."""
    registry = er.async_get(hass)
    entity_id = message["entity_id"]
    msg_id = message["id"]
    row = registry.async_get(entity_id)
    config_entry = hass.config_entries.async_get_entry(row.config_entry_id) if row is not None and row.config_entry_id else None
    coordinator = getattr(config_entry, "runtime_data", None)
    if (config_entry is None or config_entry.domain != DOMAIN or config_entry.state is not ConfigEntryState.LOADED or
            not isinstance(coordinator, ReqnetCoordinator) or coordinator.entry is not config_entry):
        connection.send_error(msg_id, "not_found", "Airflow sensor not found")
        return
    channel = next((item for item in WORK_CHANNELS if matches_sensor(
        row, config_entry, f"{coordinator.serial}_{item[0]}")), None)
    if channel is None:
        connection.send_error(msg_id, "not_found", "Airflow sensor not found")
        return
    airflow_key, fan_key, airflow_index, fan_index = channel
    airflow_unique = f"{coordinator.serial}_{airflow_key}"
    fan_unique = f"{coordinator.serial}_{fan_key}"
    fan_id = registry.async_get_entity_id("sensor", DOMAIN, fan_unique)

    def can_read():
        return connection.user.is_active and all(connection.user.permissions.check_entity(
            target, POLICY_READ) for target in (entity_id, fan_id))

    def entities_match():
        return (config_entry.state is ConfigEntryState.LOADED and config_entry.runtime_data is coordinator and
                matches_sensor(registry.async_get(entity_id), config_entry, airflow_unique) and fan_id is not None and
                matches_sensor(registry.async_get(fan_id), config_entry, fan_unique))

    if not entities_match():
        connection.send_error(msg_id, "not_found", "Paired sensor not found")
        return
    if not can_read():
        connection.send_error(msg_id, "unauthorized", "Insufficient permission for work samples")
        return

    previous = object()
    timer = None
    closed = False

    @callback
    def unsubscribe():
        nonlocal closed
        if closed:
            return
        closed = True
        if timer is not None:
            timer.cancel()
        remove_listener()
        coordinator.work_subscriptions.discard(terminate)

    @callback
    def terminate():
        if connection.subscriptions.get(msg_id) is unsubscribe:
            connection.subscriptions.pop(msg_id)
        unsubscribe()

    @callback
    def publish_sample():
        nonlocal previous, timer
        if closed:
            return
        if timer is not None:
            timer.cancel()
            timer = None
        if not entities_match() or not can_read():
            terminate()
            return
        sample = coordinator.animation_sample(airflow_index, fan_index)
        if sample != previous:
            previous = sample
            connection.send_event(msg_id, {"sample": sample, "sent_at_ms": time_ns() // 1_000_000})
        if sample is not None:
            timer = hass.loop.call_later(max(0.001, coordinator.work_sample_expires_in()), publish_sample)

    remove_listener = coordinator.async_add_listener(publish_sample)
    connection.subscriptions[msg_id] = unsubscribe
    coordinator.work_subscriptions.add(terminate)
    connection.send_result(msg_id)
    publish_sample()
