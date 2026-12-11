"""Constants for the ACIT ThermACEC integration."""
from typing import Final

# Integration domain
DOMAIN: Final = "acit"

# Default configuration
DEFAULT_NAME: Final = "ACIT ThermACEC"
DEFAULT_PORT: Final = 80
DEFAULT_SCAN_INTERVAL: Final = 30

# mDNS/Zeroconf
MDNS_SERVICE_TYPE: Final = "_acit._tcp.local."
MDNS_HOSTNAME_PREFIX: Final = "acit-thermacec-"

# HTTP RPC
RPC_ENDPOINT: Final = "/rpc"
RPC_TIMEOUT: Final = 10

# WebSocket
WS_ENDPOINT: Final = "/ws"
# Wait before reopening a lost socket: doubled after each attempt that fails, up
# to the maximum, and back to the first value after a session that lasted.
WS_RECONNECT_DELAY: Final = 5
WS_RECONNECT_MAX_DELAY: Final = 300
# After this much silence an empty PING is written to the socket. No PONG is
# expected: /ws takes the control frames itself and has no PING branch, so the
# firmware never answers one (rpc_notify.c) and a heartbeat would close every
# healthy socket. The point is the write: a device that restarted no longer knows
# the connection and answers with a TCP reset, which ends the session at once.
WS_PING_INTERVAL: Final = 30
# A notification received on a socket at least this old proves that the device
# carries a registered client and pushes to it without restarting. Until one has,
# a session that ends within WS_SUSPECT_WINDOW is not reopened: the EMS restarts
# while sending its first notification (ACIT_EMS_ThermACEC#16), and reopening
# would restart it again, in a loop.
WS_TRUST_AGE: Final = 60
WS_SUSPECT_WINDOW: Final = 600
# With the socket open, the state is still read by RPC once it is this old:
# notifications only follow changes, so a silent socket proves nothing.
WS_STATE_MAX_AGE: Final = 120

# JSON-RPC Methods
RPC_METHOD_GET_STATUS: Final = "Thermostat.GetStatus"
RPC_METHOD_GET_CONFIG: Final = "Thermostat.GetConfig"
RPC_METHOD_SET_TARGET_TEMP: Final = "Thermostat.SetTargetTemp"
RPC_METHOD_SET_MODE: Final = "Thermostat.SetMode"
RPC_METHOD_SYSTEM_REBOOT: Final = "System.Reboot"
RPC_METHOD_REQUEST_TOKEN: Final = "System.RequestToken"
# State of an energy manager (the EMS): it has no thermostat, so it answers this
# one instead of Thermostat.GetStatus, which it rejects with -32601.
RPC_METHOD_ENERGY_GET_STATUS: Final = "Energy.GetStatus"

# The Zigbee devices of a gateway (the GW), read-only. A field the gateway does not
# know is absent: a contact not heard since the gateway started is not "closed".
RPC_METHOD_GATEWAY_GET_DEVICES: Final = "Gateway.GetDevices"

# JSON-RPC Methods - OTA
RPC_METHOD_CHECK_UPDATE: Final = "System.CheckUpdate"
RPC_METHOD_START_OTA: Final = "System.StartOTA"
RPC_METHOD_GET_OTA_STATUS: Final = "System.GetOTAStatus"

# WebSocket Notifications
WS_NOTIFY_STATUS: Final = "NotifyStatus"

# Temperature limits
MIN_TEMP: Final = 5.0
MAX_TEMP: Final = 35.0
TEMP_STEP: Final = 0.1

# Modes HVAC
HVAC_MODE_OFF: Final = "off"
HVAC_MODE_HEAT: Final = "heat"
HVAC_MODE_COOL: Final = "cool"
HVAC_MODE_AUTO: Final = "auto"

# Update interval (seconds) - used as fallback if WebSocket fails
UPDATE_INTERVAL: Final = 30

# Availability timeout (seconds)
AVAILABILITY_TIMEOUT: Final = 60
