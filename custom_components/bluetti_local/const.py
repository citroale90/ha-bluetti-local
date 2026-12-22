"""Constants for the local edition derived from BLUETTI 1.0.5."""

DOMAIN = "bluetti_local"
INTEGRATION_NAME = "BLUETTI Local Wi-Fi"
# Retain the original prefix for existing config entry IDs and router rules.
MODEL = "EL30V2"
SUPPORTED_MODELS = (MODEL, "PR30V2")
DEFAULT_PORT = 18760
DEFAULT_DNS_PORT = 25354
STALE_SECONDS = 90
CONF_DEVICE_IP = "device_ip"
CONF_SERIAL = "serial"
CONF_LISTEN_HOST = "listen_host"
CONF_LISTEN_PORT = "listen_port"
CONF_DNS_PORT = "dns_port"
CONF_NAME = "name"
CONF_NETWORK_MODE = "network_mode"
CONF_INTERFACE = "interface"
NETWORK_MANUAL = "manual"
NETWORK_AUTOMATIC = "automatic"
NETWORK_DIRECT = "direct_dns"
CONF_DNS_SOURCE = "dns_source"
DNS_BUILTIN = "builtin"
DNS_EXTERNAL = "external"
CONF_CLOUD_WATCHDOG = "cloud_watchdog"

# Function codes are kept from the official entity model where applicable.
SENSORS = (
    ("SOC", "battery_pct", "SensorDeviceClass.BATTERY"),
    ("ACLoadAllTotalPower", "ac_output_w", "SensorDeviceClass.POWER"),
    ("DCLoadAllTotalPower", "dc_output_w", "SensorDeviceClass.POWER"),
    ("PVAllTotalPower", "dc_input_w", "SensorDeviceClass.POWER"),
    ("GridAllTotalPower", "grid_input_w", "SensorDeviceClass.POWER"),
    ("GridInputVoltage", "grid_voltage_v", "SensorDeviceClass.VOLTAGE"),
    ("TotalOutputPower", "total_output_w", "SensorDeviceClass.POWER"),
    ("TotalInputPower", "total_input_w", "SensorDeviceClass.POWER"),
)
