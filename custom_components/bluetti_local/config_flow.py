"""Local setup replacing the official BLUETTI OAuth2 config flow."""
from __future__ import annotations

import ipaddress
import math
import re
import socket

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (DOMAIN, MODEL, SUPPORTED_MODELS, DEFAULT_PORT, DEFAULT_DNS_PORT, CONF_DNS_PORT,
                    CONF_DEVICE_IP, CONF_LISTEN_HOST, CONF_LISTEN_PORT, CONF_NAME, CONF_SERIAL,
                    CONF_NETWORK_MODE, CONF_INTERFACE, NETWORK_MANUAL, NETWORK_AUTOMATIC,
                    NETWORK_DIRECT, CONF_DNS_SOURCE, DNS_BUILTIN, DNS_EXTERNAL, CONF_CLOUD_WATCHDOG)
from .cloud import BROKERS, CONSENT, approved_broker
from .netfilter import NetworkError, RouterRules, capabilities


def parse_watchdog_delays(raw: str | None) -> tuple[float, ...]:
    """Parse Z2M-style comma-separated minutes into seconds; empty or 0 disables."""
    text = str(raw or "").strip()
    if not text:
        return ()
    parts = [part.strip() for part in text.split(",")]
    if any(not part for part in parts):
        raise ValueError("Invalid watchdog interval list")
    minutes = [float(part) for part in parts]
    if any(not math.isfinite(val) or val < 0 for val in minutes):
        raise ValueError("Negative or non-finite watchdog interval")
    if len(minutes) == 1 and minutes[0] == 0:
        return ()
    if any(val == 0 for val in minutes):
        raise ValueError("Zero cannot be combined with other intervals")
    if any(val < 0.05 for val in minutes):
        raise ValueError("Watchdog interval too small (minimum 0.05 min)")
    return tuple(round(val * 60, 3) for val in minutes)


def validate_config(data):
    result = dict(data)
    for key in (CONF_DEVICE_IP, CONF_LISTEN_HOST):
        address = ipaddress.IPv4Address(str(result[key]).strip())
        if not address.is_private or address.is_unspecified or address.is_multicast or address.is_link_local:
            raise ValueError("A local unicast IPv4 address is required")
        result[key] = str(address)
    serial = str(result[CONF_SERIAL]).strip()
    # A pasted label and a numeric serial must lead to the same entry.
    # Only the station's own messages determine its model.
    for prefix in SUPPORTED_MODELS:
        if serial.upper().startswith(prefix):
            serial = serial[len(prefix):].strip()
            break
    if not re.fullmatch(r"[0-9]{6,24}", serial):
        raise ValueError("Invalid device serial")
    result[CONF_SERIAL] = serial
    name = str(result[CONF_NAME]).strip()
    if not name or len(name) > 80:
        raise ValueError("Invalid device name")
    result[CONF_NAME] = name
    port = int(result[CONF_LISTEN_PORT])
    if not 1024 <= port <= 65535:
        raise ValueError("Receiver port outside supported range")
    result[CONF_LISTEN_PORT] = port
    dns_port = int(result.get(CONF_DNS_PORT, DEFAULT_DNS_PORT))
    mode=result.get(CONF_NETWORK_MODE, NETWORK_MANUAL)
    if not (1024 <= dns_port <= 65535 or (mode==NETWORK_DIRECT and dns_port==53)) or dns_port == port:
        raise ValueError("Invalid or conflicting local DNS port")
    result[CONF_DNS_PORT] = dns_port
    if mode not in (NETWORK_MANUAL, NETWORK_AUTOMATIC, NETWORK_DIRECT):
        raise ValueError("Unsupported network mode")
    if mode==NETWORK_DIRECT and port!=DEFAULT_PORT:
        raise ValueError("Direct MQTT requires the firmware's port 18760")
    return result


def receiver_ports(data):
    ports={data[CONF_LISTEN_PORT]}
    if not (data.get(CONF_NETWORK_MODE)==NETWORK_DIRECT and data.get(CONF_DNS_SOURCE)==DNS_EXTERNAL):
        ports.add(data.get(CONF_DNS_PORT,DEFAULT_DNS_PORT))
    return ports


def conflicting_entry(flow,data):
    current=getattr(flow,'config_entry',None)
    for entry in flow.hass.config_entries.async_entries(DOMAIN):
        if current and entry.entry_id==current.entry_id:continue
        other={**entry.data,**entry.options}
        if other[CONF_LISTEN_HOST]==data[CONF_LISTEN_HOST] and receiver_ports(other)&receiver_ports(data):return True
    return False


def schema(defaults=None, include_serial=True):
    defaults = defaults or {}
    fields = {
        vol.Required(CONF_NAME, default=defaults.get(CONF_NAME, "BLUETTI V2")): str,
        vol.Required(CONF_DEVICE_IP, description={"suggested_value": defaults.get(CONF_DEVICE_IP, "")}): str,
        vol.Required(CONF_LISTEN_HOST, description={"suggested_value": defaults.get(CONF_LISTEN_HOST, "")}): str,
        vol.Required(CONF_LISTEN_PORT, default=defaults.get(CONF_LISTEN_PORT, DEFAULT_PORT)): vol.All(vol.Coerce(int), vol.Range(min=1024, max=65535)),
        vol.Required(CONF_DNS_PORT, default=defaults.get(CONF_DNS_PORT, DEFAULT_DNS_PORT)): vol.Any(53,vol.All(vol.Coerce(int),vol.Range(min=1024,max=65535))),
        vol.Optional(CONF_NETWORK_MODE, default=defaults.get(CONF_NETWORK_MODE, NETWORK_MANUAL)): selector.SelectSelector(
            selector.SelectSelectorConfig(options=[NETWORK_MANUAL, NETWORK_AUTOMATIC, NETWORK_DIRECT], translation_key="network_mode")),
    }
    if include_serial:
        fields[vol.Required(CONF_SERIAL, description={"suggested_value": defaults.get(CONF_SERIAL, "")})] = str
    return vol.Schema(fields)


class BluettiConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    MINOR_VERSION = 1

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                data = validate_config(user_input)
            except (ValueError, TypeError, KeyError):
                errors["base"] = "invalid_config"
            else:
                await self.async_set_unique_id(f"{MODEL}_{data[CONF_SERIAL]}")
                self._abort_if_unique_id_configured()
                if data.get(CONF_NETWORK_MODE)==NETWORK_DIRECT:
                    self._pending=data
                    return await self.async_step_direct_dns()
                if conflicting_entry(self,data):errors['base']='port_already_configured'
                if not errors:
                    if data.get(CONF_NETWORK_MODE) == NETWORK_AUTOMATIC:
                        self._pending = data
                        return await self.async_step_network()
                    return self.async_create_entry(title=data[CONF_NAME], data=data)
        return self.async_show_form(step_id="user", data_schema=schema(user_input), errors=errors)

    async def async_step_network(self, user_input=None):
        return await network_step(self, user_input, options=False)

    async def async_step_direct_dns(self,user_input=None):
        return await direct_dns_step(self,user_input,options=False)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return BluettiOptionsFlow()


class BluettiOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        return self.async_show_menu(step_id="init", menu_options=["local", "history", "app"])

    async def async_step_history(self, user_input=None):
        options = dict(self.config_entry.options)
        if user_input is not None:
            options["compact_history"] = user_input.get("compact_history") is True
            return self.async_create_entry(title="", data=options)
        return self.async_show_form(step_id="history", data_schema=vol.Schema({
            vol.Required("compact_history", default=options.get("compact_history") is True): bool,
        }))

    async def async_step_app(self, user_input=None):
        current = approved_broker(self.config_entry.options)
        if user_input is not None:
            if user_input.get("cloud_proxy") is False:
                return self._save_app(None)
            if user_input.get("cloud_proxy") is True:
                return await self.async_step_consent()
        return self.async_show_form(step_id="app", data_schema=vol.Schema({
            vol.Required("cloud_proxy", default=current is not None): bool,
        }))

    async def async_step_consent(self, user_input=None):
        errors = {}
        saved_broker = self.config_entry.options.get("cloud_broker")
        default_broker = saved_broker if saved_broker in BROKERS else BROKERS[0]
        saved_watchdog = str(self.config_entry.options.get(CONF_CLOUD_WATCHDOG, ""))
        if user_input is not None:
            host = user_input.get("cloud_broker")
            raw_watchdog = str(user_input.get(CONF_CLOUD_WATCHDOG, "")).strip()
            try:
                parse_watchdog_delays(raw_watchdog)
            except ValueError:
                errors["base"] = "invalid_watchdog"
            else:
                if user_input.get("allow_remote") is True and host in BROKERS:
                    return self._save_app(host, raw_watchdog)
                errors["base"] = "consent_required"
        return self.async_show_form(step_id="consent", data_schema=vol.Schema({
            vol.Required("cloud_broker", default=(user_input or {}).get("cloud_broker", default_broker)): selector.SelectSelector(selector.SelectSelectorConfig(
                options=list(BROKERS), mode=selector.SelectSelectorMode.DROPDOWN)),
            vol.Optional(CONF_CLOUD_WATCHDOG, default=(user_input or {}).get(CONF_CLOUD_WATCHDOG, saved_watchdog)): str,
            vol.Required("allow_remote", default=False): bool,
        }), errors=errors, description_placeholders={
            "device_ip": self.config_entry.options.get(CONF_DEVICE_IP, self.config_entry.data[CONF_DEVICE_IP])
        })

    def _save_app(self, host, watchdog: str | None = None):
        options = dict(self.config_entry.options)
        for key in ("cloud_proxy", "cloud_broker", "cloud_consent"):
            options.pop(key, None)
        if watchdog is not None:
            if watchdog:
                options[CONF_CLOUD_WATCHDOG] = watchdog
            else:
                options.pop(CONF_CLOUD_WATCHDOG, None)
        if host is not None:
            options.update(cloud_proxy=True, cloud_broker=host, cloud_consent=CONSENT)
        return self.async_create_entry(title="", data=options)

    async def async_step_local(self, user_input=None):
        # A network edit may select a different station. Require fresh consent.
        current = {k: v for k, v in {**self.config_entry.data, **self.config_entry.options}.items()
                   if not k.startswith("cloud_") or k == CONF_CLOUD_WATCHDOG}
        errors = {}
        if user_input is not None:
            try:
                data = validate_config({**current, **user_input})
            except (ValueError, TypeError, KeyError):
                errors["base"] = "invalid_config"
            else:
                if data.get(CONF_NETWORK_MODE)==NETWORK_DIRECT:
                    self._pending=data
                    return await self.async_step_direct_dns()
                if conflicting_entry(self,data):errors['base']='port_already_configured'
                if not errors:
                    if data.get(CONF_NETWORK_MODE) == NETWORK_AUTOMATIC:
                        self._pending = data
                        return await self.async_step_network()
                    return self.async_create_entry(title="", data={k: v for k, v in data.items() if k != CONF_SERIAL})
        return self.async_show_form(step_id="local", data_schema=schema({**current, **(user_input or {})}, include_serial=False), errors=errors)

    async def async_step_network(self, user_input=None):
        return await network_step(self, user_input, options=True)

    async def async_step_direct_dns(self,user_input=None):
        return await direct_dns_step(self,user_input,options=True)


async def direct_dns_step(flow,user_input,*,options):
    errors={}
    if user_input is not None:
        source=user_input.get(CONF_DNS_SOURCE)
        if source not in (DNS_BUILTIN,DNS_EXTERNAL):errors['base']='invalid_config'
        elif user_input.get('confirm_dns') is not True:errors['base']='direct_dns_confirmation_required'
        else:
            data={**flow._pending,CONF_DNS_SOURCE:source,CONF_DNS_PORT:53 if source==DNS_BUILTIN else DEFAULT_DNS_PORT}
            if conflicting_entry(flow,data):errors['base']='port_already_configured'
            else:
                return flow.async_create_entry(title='' if options else data[CONF_NAME],data={k:v for k,v in data.items() if not options or k!=CONF_SERIAL})
    defaults={**flow._pending,**(user_input or {})}
    fields=vol.Schema({
        vol.Required(CONF_DNS_SOURCE,default=defaults.get(CONF_DNS_SOURCE,DNS_EXTERNAL)):selector.SelectSelector(selector.SelectSelectorConfig(options=[DNS_EXTERNAL,DNS_BUILTIN],translation_key='dns_source')),
        vol.Required('confirm_dns',default=False):bool,
    })
    return flow.async_show_form(step_id='direct_dns',data_schema=fields,errors=errors,
        description_placeholders={'device_ip':flow._pending[CONF_DEVICE_IP],'receiver_ip':flow._pending[CONF_LISTEN_HOST]})


async def network_step(flow, user_input, *, options):
    """Explicit scope/privilege check before any firewall modification."""
    status = await flow.hass.async_add_executor_job(capabilities)
    errors = {}
    if not status["supported"]:
        errors["base"] = status["reason"]
    if user_input is not None and not errors:
        if user_input.get("confirm") is not True:
            errors["base"] = "network_confirmation_required"
        else:
            data = {**flow._pending, CONF_INTERFACE: user_input.get(CONF_INTERFACE, "")}
            try:
                rules = RouterRules(f"{MODEL}_{data[CONF_SERIAL]}", data)
                await flow.hass.async_add_executor_job(rules.plan)
            except (ValueError, OSError, UnicodeError, NetworkError):
                errors["base"] = "invalid_router_network"
            else:
                if options:
                    return flow.async_create_entry(title="", data={k: v for k, v in data.items() if k != CONF_SERIAL})
                return flow.async_create_entry(title=data[CONF_NAME], data=data)
    interfaces = [name for _, name in socket.if_nameindex() if name != "lo"]
    fields = vol.Schema({
        vol.Required(CONF_INTERFACE, default=flow._pending.get(CONF_INTERFACE, interfaces[0] if interfaces else "")): selector.SelectSelector(
            selector.SelectSelectorConfig(options=interfaces, mode=selector.SelectSelectorMode.DROPDOWN)),
        vol.Required("confirm", default=False): bool,
    })
    return flow.async_show_form(step_id="network", data_schema=fields, errors=errors,
                               description_placeholders={"device_ip": flow._pending[CONF_DEVICE_IP], "receiver_ip": flow._pending[CONF_LISTEN_HOST]})
