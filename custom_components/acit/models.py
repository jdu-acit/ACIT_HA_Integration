"""ACIT device model definitions."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

_LOGGER = logging.getLogger(__name__)


class ACITModel(StrEnum):
    """Supported ACIT device models.

    The values are the identifiers announced by the firmware itself, in
    ``Thermostat.GetConfig`` (field ``model``), in the mDNS TXT record and in
    ``/api/v1/discovery`` (field ``deviceType``). They are matched exactly --
    see :func:`resolve_model`.
    """

    ACCU = "ACCU_ThermACEC"
    NOS = "NOS_ThermACEC"
    A2 = "A2_ThermACEC"
    EMS = "EMS_ThermACEC"
    GW = "GW_ThermACEC"
    ACCUBLOC = "AccuBloc_ThermACEC"
    PREHEATER = "PreHeater_ThermACEC"
    UNKNOWN = "Unknown"


class ACITFeature(StrEnum):
    """Features available on ACIT devices."""

    # Climate
    TEMPERATURE = "temperature"
    TARGET_TEMPERATURE = "target_temperature"
    HEATING = "heating"
    COOLING = "cooling"
    FAN = "fan"
    CORE_CHARGE = "core_charge"

    # Energy (EMS)
    POWER_MONITORING = "power_monitoring"
    ENERGY_IMPORT = "energy_import"
    ENERGY_EXPORT = "energy_export"
    BATTERY = "battery"
    SOLAR = "solar"

    # Control (EMS)
    RELAY_CONTROL = "relay_control"
    LOAD_SHEDDING = "load_shedding"

    # Gateway (GW): the Zigbee devices it coordinates
    ZIGBEE_DEVICES = "zigbee_devices"


@dataclass
class ACITModelConfig:
    """Configuration for an ACIT device model."""

    model: ACITModel
    name: str
    supports_climate: bool
    supports_energy: bool
    default_features: list[ACITFeature]
    icon: str

    # Features the hardware is known not to have. A device announcing one of
    # these is not believed: firmware feature lists get copied between products
    # and go stale, and an entity that reports a fan on a fanless device is
    # worse than a missing entity.
    unsupported_features: list[ACITFeature] = field(default_factory=list)

    # A gateway: its state is the list of Zigbee devices it coordinates
    # (Gateway.GetDevices), each one shown as a device of its own.
    supports_gateway: bool = False

    # Whether the device pushes its state over the WebSocket (NotifyStatus). One
    # that does not is polled: while the socket is open the coordinator polls only
    # every WS_STATE_MAX_AGE, so opening it on a silent device would leave every
    # value staler.
    pushes_state: bool = True


# Model configurations
#
# A profile must describe what the product physically has. Declaring a feature
# the hardware lacks creates entities that report nothing -- a fan speed on a
# convector, for instance.
MODEL_CONFIGS: dict[str, ACITModelConfig] = {
    # Heat-storage radiator: fan-assisted discharge of a storage core.
    ACITModel.ACCU: ACITModelConfig(
        model=ACITModel.ACCU,
        name="ACCU-ThermACEC",
        supports_climate=True,
        supports_energy=False,
        default_features=[
            ACITFeature.TEMPERATURE,
            ACITFeature.TARGET_TEMPERATURE,
            ACITFeature.HEATING,
            ACITFeature.FAN,
            ACITFeature.CORE_CHARGE,
        ],
        icon="mdi:radiator",
    ),
    # Convector: heating elements only. No fan, no storage core.
    ACITModel.NOS: ACITModelConfig(
        model=ACITModel.NOS,
        name="NOS-ThermACEC",
        supports_climate=True,
        supports_energy=False,
        default_features=[
            ACITFeature.TEMPERATURE,
            ACITFeature.TARGET_TEMPERATURE,
            ACITFeature.HEATING,
        ],
        icon="mdi:heat-wave",
        unsupported_features=[
            ACITFeature.FAN,
            ACITFeature.CORE_CHARGE,
            ACITFeature.COOLING,
        ],
    ),
    # Kincony KC868-A2 board: two relays, two digital inputs, RS485 and 1-Wire
    # (main/include/gpio_pins.h). No fan output, no core probe -- the firmware
    # descends from the ACCU one, the hardware does not.
    ACITModel.A2: ACITModelConfig(
        model=ACITModel.A2,
        name="A2-ThermACEC",
        supports_climate=True,
        supports_energy=False,
        default_features=[
            ACITFeature.TEMPERATURE,
            ACITFeature.TARGET_TEMPERATURE,
            ACITFeature.HEATING,
        ],
        icon="mdi:heat-wave",
        unsupported_features=[
            ACITFeature.FAN,
            ACITFeature.CORE_CHARGE,
            ACITFeature.COOLING,
        ],
    ),
    ACITModel.ACCUBLOC: ACITModelConfig(
        model=ACITModel.ACCUBLOC,
        name="AccuBloc-ThermACEC",
        supports_climate=True,
        supports_energy=False,
        default_features=[
            ACITFeature.TEMPERATURE,
            ACITFeature.TARGET_TEMPERATURE,
            ACITFeature.HEATING,
            ACITFeature.COOLING,
            ACITFeature.FAN,
        ],
        icon="mdi:thermostat-box",
    ),
    ACITModel.EMS: ACITModelConfig(
        model=ACITModel.EMS,
        name="EMS-ThermACEC",
        supports_climate=False,
        supports_energy=True,
        default_features=[
            ACITFeature.POWER_MONITORING,
            ACITFeature.ENERGY_IMPORT,
            ACITFeature.ENERGY_EXPORT,
            ACITFeature.RELAY_CONTROL,
        ],
        icon="mdi:lightning-bolt",
    ),
    # Zigbee gateway: no heating, no metering. What it brings are the sensors it
    # coordinates -- temperature probes, window contacts. It does not push its
    # state yet, so it is polled.
    ACITModel.GW: ACITModelConfig(
        model=ACITModel.GW,
        name="GW-ThermACEC",
        supports_climate=False,
        supports_energy=False,
        default_features=[ACITFeature.ZIGBEE_DEVICES],
        icon="mdi:zigbee",
        supports_gateway=True,
        pushes_state=False,
    ),
    # Unknown hardware: claim nothing beyond what every ACIT device reports.
    # Anything more would be a guess, and a guess is what produced ghost fan
    # and core-charge entities on convectors.
    ACITModel.UNKNOWN: ACITModelConfig(
        model=ACITModel.UNKNOWN,
        name="ThermACEC",
        supports_climate=True,
        supports_energy=False,
        default_features=[
            ACITFeature.TEMPERATURE,
            ACITFeature.TARGET_TEMPERATURE,
        ],
        icon="mdi:thermostat",
    ),
}


# Identifiers used before the firmware exposed a product prefix. Config entries
# created by earlier versions of this integration still carry them.
# "ThermACEC" was only ever served by the storage radiator.
_LEGACY_ALIASES: dict[str, ACITModel] = {
    "thermacec": ACITModel.ACCU,
    "accubloc": ACITModel.ACCUBLOC,
    "ems": ACITModel.EMS,
}


def _normalize(model_name: str) -> str:
    """Reduce an identifier to its comparable form (case and separators)."""
    return model_name.strip().lower().replace("-", "_")


def resolve_model(model_name: str | None) -> ACITModel:
    """Resolve a firmware model string to a known model.

    Matching is exact once case and separators are normalized. Partial matching
    is deliberately not used: "ThermACEC" is a substring of every product name,
    so it would map a convector onto the storage-radiator profile.

    An unrecognized identifier returns :attr:`ACITModel.UNKNOWN` and is logged.
    """
    if not model_name:
        _LOGGER.warning("No model reported by the device, using a minimal profile")
        return ACITModel.UNKNOWN

    normalized = _normalize(model_name)

    for model in ACITModel:
        if _normalize(model.value) == normalized:
            return model

    if (legacy := _LEGACY_ALIASES.get(normalized)) is not None:
        _LOGGER.debug("Legacy model identifier '%s' mapped to %s", model_name, legacy)
        return legacy

    _LOGGER.warning(
        "Unknown device model '%s', using a minimal profile. "
        "Supported models: %s",
        model_name,
        ", ".join(m.value for m in ACITModel if m is not ACITModel.UNKNOWN),
    )
    return ACITModel.UNKNOWN


def get_model_config(model_name: str | None) -> ACITModelConfig:
    """Get the configuration for a model.

    A model may be known to :class:`ACITModel` -- so the device is named
    correctly -- before its profile is written, as long as the product exists
    only on paper. Those fall back to the minimal profile instead of raising.
    """
    model = resolve_model(model_name)

    if (config := MODEL_CONFIGS.get(model)) is not None:
        return config

    _LOGGER.warning(
        "Model %s has no feature profile yet, using a minimal one", model.value
    )
    return MODEL_CONFIGS[ACITModel.UNKNOWN]


def get_model_name(model_name: str | None) -> str:
    """Human-readable product name, for the device registry and forms.

    A recognized model without a profile still gets its own name: the firmware
    derives ``PRODUCT_LABEL`` from the machine identifier the same way, and
    showing "ThermACEC" for a device we did identify would be a regression.
    """
    model = resolve_model(model_name)

    if (config := MODEL_CONFIGS.get(model)) is not None:
        return config.name

    return model.value.replace("_", "-")


def device_display_name(model_name: str | None, mac: str | None) -> str | None:
    """Name a device the way the range writes it: ``ACIT-ACCU-ThermACEC-206ef109787c``.

    The product part keeps the casing the firmware announces (``ACCU_ThermACEC``),
    with dashes for underscores; the MAC stays in lower case, as in the device's own
    hostname and ``device_name``. Returns None when either part is missing or the MAC
    is not one, so the caller keeps its own fallback.

    Deriving the name from the hostname with ``str.title()`` turned it into
    "Acit-Accu-Thermacec-206Ef109787C": title() capitalizes every letter that follows
    a dash or a digit.
    """
    if not model_name or (mac_hex := _mac_digits(mac)) is None:
        return None
    return f"ACIT-{model_name.strip().replace('_', '-')}-{mac_hex}"


def _mac_digits(mac: str | None) -> str | None:
    """The twelve lower-case hex digits of a MAC address, or None if it is not one."""
    if not mac:
        return None
    digits = mac.replace(":", "").replace("-", "").strip().lower()
    if len(digits) != 12 or any(c not in "0123456789abcdef" for c in digits):
        return None
    return digits


def normalize_mac(mac: str | None) -> str | None:
    """A MAC in the form config entries carry as unique ID: ``20:6e:f1:09:78:5c``.

    It is the form ``Thermostat.GetConfig`` reports (lower case, colons), which the
    pairing step has always stored as is: entries created so far match it without
    any migration. Returns None when ``mac`` is not a MAC address.
    """
    if (digits := _mac_digits(mac)) is None:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))


def mac_from_hostname(hostname: str | None) -> str | None:
    """The MAC an ACIT device carries in its mDNS hostname, normalized.

    The firmware names itself ``<prefix>-<mac>`` after its Wi-Fi station MAC, the
    very one ``Thermostat.GetConfig`` reports::

        acit-accu-thermacec-206ef109785c.local.  ->  20:6e:f1:09:78:5c

    Earlier prefixes (``acit-thermacec-``, ``thermacec-``) carry the full MAC too.
    The first firmwares announced ``Thermacec-<last three bytes>``, which is not a
    MAC: None is returned then, as for any hostname without one, so that the caller
    keeps its own fallback.
    """
    if not hostname:
        return None
    label = hostname.strip().split(".", 1)[0]
    return normalize_mac(label.rsplit("-", 1)[-1])


def legacy_display_name(name: str) -> str:
    """The name earlier versions derived for the same device (hostname + title()).

    Used to recognize an entry still carrying the generated name -- as opposed to
    one the user typed -- so that only the former is renamed.
    """
    return name.lower().title()


def get_supported_features(device_info: dict[str, Any]) -> list[ACITFeature]:
    """Determine the features supported by a device."""
    model_config = get_model_config(device_info.get("model", ""))

    # Start with the model's default features
    features = list(model_config.default_features)

    # Add features declared by the device. A device may legitimately gain
    # capabilities the integration does not know about yet -- except those its
    # profile rules out.
    device_features = device_info.get("features", [])
    for feature in device_features:
        try:
            acit_feature = ACITFeature(feature)
        except ValueError:
            # Unknown feature, skip
            continue

        if acit_feature in model_config.unsupported_features:
            _LOGGER.warning(
                "Device %s announces feature '%s', which this model does not have. "
                "Ignoring it -- the firmware feature list is likely inherited from "
                "another product.",
                model_config.name,
                acit_feature,
            )
            continue

        if acit_feature not in features:
            features.append(acit_feature)

    return features
