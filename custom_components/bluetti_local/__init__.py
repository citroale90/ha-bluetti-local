"""Local edition of the official BLUETTI integration's push sensor model.

Copyright (c) 2025 Bluetti. Local modifications: see LICENSE and NOTICE.
"""
from __future__ import annotations

from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform, EVENT_HOMEASSISTANT_STOP
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, CONF_NAME, CONF_SERIAL, CONF_DEVICE_IP, CONF_LISTEN_HOST, CONF_LISTEN_PORT, CONF_DNS_PORT, DEFAULT_DNS_PORT
from .cloud import approved_broker
from .config_flow import parse_watchdog_delays
from .models import BluettiDevice
from .server import LocalReceiver, registered_device
from .network import RouterManager
from .netfilter import RouterRules
from .const import (SUPPORTED_MODELS, CONF_NETWORK_MODE, NETWORK_AUTOMATIC, NETWORK_MANUAL, NETWORK_DIRECT,
                    CONF_DNS_SOURCE, DNS_EXTERNAL, CONF_CLOUD_WATCHDOG)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]


@dataclass
class BluettiData:
    device: BluettiDevice
    receiver: LocalReceiver
    local_config: dict
    router: RouterManager | None = None


def local_config(config):
    return {k: v for k, v in config.items() if not k.startswith("cloud_") and k != "compact_history"}


async def async_setup_entry(hass, entry: ConfigEntry) -> bool:
    config = {**entry.data, **entry.options}
    device = BluettiDevice(config[CONF_SERIAL], config[CONF_NAME])
    device.compact_history = entry.options.get("compact_history") is True
    previous = registered_device(dr.async_get(hass), entry.entry_id, device.device_id)
    if previous and previous.model in SUPPORTED_MODELS:
        device.model = previous.model
    direct=config.get(CONF_NETWORK_MODE)==NETWORK_DIRECT
    receiver = LocalReceiver(hass, device, config[CONF_LISTEN_HOST], config[CONF_LISTEN_PORT], config[CONF_DEVICE_IP], config.get(CONF_DNS_PORT, DEFAULT_DNS_PORT),
                             entry_id=entry.entry_id, direct_dns=direct,external_dns=direct and config.get(CONF_DNS_SOURCE)==DNS_EXTERNAL)
    receiver.set_broker(
        approved_broker(entry.options),
        watchdog_delays=parse_watchdog_delays(entry.options.get(CONF_CLOUD_WATCHDOG, "")),
    )
    try:
        await receiver.start()
    except OSError as exc:
        raise ConfigEntryNotReady("Local receiver address or port unavailable") from exc
    entry.runtime_data = BluettiData(device, receiver, local_config(config))
    try:
        if config.get(CONF_NETWORK_MODE, NETWORK_MANUAL) == NETWORK_AUTOMATIC:
            manager = RouterManager(hass, entry.unique_id, config, device)
            entry.runtime_data.router = manager
            await manager.start()
            async def stop_router(event):
                await manager.stop(remove=True)
            entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, stop_router))
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        if entry.runtime_data.router:
            await entry.runtime_data.router.stop(remove=True)
        await receiver.stop()
        raise
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass, entry):
    manager = entry.runtime_data.router
    new = {**entry.data, **entry.options}
    # Toggle only the station socket, keeping verified router rules in place.
    if local_config(new) == entry.runtime_data.local_config:
        entry.runtime_data.receiver.set_broker(
            approved_broker(entry.options),
            watchdog_delays=parse_watchdog_delays(entry.options.get(CONF_CLOUD_WATCHDOG, "")),
        )
        device = entry.runtime_data.device
        compact = entry.options.get("compact_history") is True
        if compact != device.compact_history:
            device.compact_history = compact
            device.publish_updates()
        return
    entry.runtime_data.receiver.set_broker(None)
    if manager and (new.get(CONF_NETWORK_MODE, NETWORK_MANUAL) != NETWORK_AUTOMATIC or any(
            manager.rules.config.get(key) != new.get(key) for key in ("device_ip", "listen_host", "listen_port", "dns_port", "interface"))):
        await manager.stop(remove=True)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    entry.runtime_data.receiver.set_broker(None)
    if await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        if entry.runtime_data.router:
            await entry.runtime_data.router.stop(remove=True)
        await entry.runtime_data.receiver.stop()
        return True
    return False


async def async_remove_entry(hass, entry):
    config = {**entry.data, **entry.options}
    if config.get(CONF_NETWORK_MODE, NETWORK_MANUAL) == NETWORK_AUTOMATIC:
        await hass.async_add_executor_job(RouterRules(entry.unique_id, config).remove)
