"""Read-only clients for Shelly meters.

Each client asks one device over its local HTTP RPC interface and
returns voltage, frequency and how long the answer took. Nothing here
changes the device, stores data or talks to Telegram.
"""

from __future__ import annotations

import math
import time

import requests
from requests.auth import HTTPDigestAuth

from app_config import Config


class ShellyClient:
    """Local HTTP RPC client for Shelly Pro EM-50."""

    def __init__(
        self,
        cfg: Config,
        host: str | None = None,
        em1_id: int | None = None,
        user: str | None = None,
        password: str | None = None,
    ) -> None:
        """Create a read-only Shelly client for one device."""
        self.cfg = cfg
        self.host = host or cfg.shelly_host
        self.em1_id = cfg.em1_id if em1_id is None else em1_id
        self.user = cfg.shelly_user if user is None else user
        self.password = cfg.shelly_password if password is None else password
        self.session = requests.Session()
        # Keep one Digest object for the client's whole life. It remembers
        # the nonce from the last challenge, so later requests are signed
        # at once instead of first getting a 401 reply and repeating.
        self.digest_auth = (
            HTTPDigestAuth(self.user, self.password) if self.password else None
        )

    def auth(self) -> HTTPDigestAuth | None:
        """Return Shelly Digest auth only when a password is configured."""

        return self.digest_auth

    def base_url(self) -> str:
        """Return the Shelly address with an explicit http:// scheme."""

        host = self.host.rstrip("/")
        if not host.startswith(("http://", "https://")):
            host = f"http://{host}"
        return host

    def rpc(self, method: str, params: dict | None = None) -> dict:
        """Call one read-only Shelly RPC endpoint."""

        response = self.session.get(
            f"{self.base_url()}/rpc/{method}",
            params=params,
            auth=self.auth(),
            timeout=self.cfg.shelly_timeout,
        )
        response.raise_for_status()
        return response.json()

    def device_health(self) -> dict[str, object]:
        """Read device health without changing Shelly configuration."""

        info = self.rpc("Shelly.GetDeviceInfo")
        status = self.rpc("Sys.GetStatus")
        unix = status.get("unixtime")
        skew = None if unix is None else float(unix) - time.time()
        return {
            "model": info.get("model"),
            "firmware": info.get("ver"),
            "mac": info.get("mac"),
            "uptime": status.get("uptime"),
            "time_skew_sec": skew,
        }

    def read(self) -> tuple[float, float, float]:
        """Read voltage/frequency and return RPC latency in milliseconds."""

        started = time.perf_counter()
        payload = self.rpc("EM1.GetStatus", {"id": self.em1_id})
        faults = em_status_errors(payload)
        if faults:
            raise RuntimeError(
                "EM1.GetStatus meter errors: " + ", ".join(faults)
            )
        rpc_ms = (time.perf_counter() - started) * 1000
        voltage, frequency = validated_meter_numbers(
            payload["voltage"], payload["freq"]
        )
        return voltage, frequency, rpc_ms


def validated_meter_numbers(
    voltage: object, frequency: object
) -> tuple[float, float]:
    """Reject invalid RPC numbers without echoing untrusted data."""

    if isinstance(voltage, bool) or isinstance(frequency, bool):
        raise RuntimeError("invalid Shelly numeric measurement")
    try:
        values = (float(voltage), float(frequency))
    except (TypeError, ValueError, OverflowError):
        raise RuntimeError("invalid Shelly numeric measurement") from None
    if not all(math.isfinite(value) for value in values):
        raise RuntimeError("non-finite Shelly measurement")
    if any(value < 0 for value in values):
        raise RuntimeError("negative Shelly measurement")
    measured_voltage, measured_frequency = values
    if measured_voltage >= 500 or measured_frequency > 70:
        raise RuntimeError("out-of-range Shelly measurement")
    if measured_frequency < 40 and not (
        measured_voltage == 0 and measured_frequency == 0
    ):
        raise RuntimeError("out-of-range Shelly measurement")
    return values


class RpcMeterClient(ShellyClient):
    """Read voltage/frequency through a selected read-only component RPC."""

    def __init__(self, cfg: Config, rpc_method: str) -> None:
        """Create a single-phase client for one read-only RPC method."""
        super().__init__(cfg)
        self.rpc_method = rpc_method

    def read(self) -> tuple[float, float, float]:
        """Read one single-phase status component."""

        started = time.perf_counter()
        payload = self.rpc(self.rpc_method, {"id": self.em1_id})
        faults = em_status_errors(payload)
        if faults:
            raise RuntimeError(
                f"{self.rpc_method} meter errors: " + ", ".join(faults)
            )
        rpc_ms = (time.perf_counter() - started) * 1000
        voltage = payload.get("voltage")
        frequency = payload.get("freq")
        if voltage is None or frequency is None:
            raise RuntimeError(
                f"{self.rpc_method} returned no voltage/frequency"
            )
        valid_voltage, valid_frequency = validated_meter_numbers(
            voltage, frequency
        )
        return valid_voltage, valid_frequency, rpc_ms


EM_ERROR_FIELDS = (
    "errors",
    "a_errors",
    "b_errors",
    "c_errors",
    "n_errors",
    "total_errors",
)
KNOWN_EM_ERRORS = frozenset(
    {
        "power_meter_failure",
        "phase_sequence",
        "ct_type_not_set",
        "out_of_range:active_power",
        "out_of_range:apparent_power",
        "out_of_range:voltage",
        "out_of_range:current",
    }
)


def em_status_errors(payload: dict) -> list[str]:
    """Describe reported meter faults without exposing arbitrary RPC data."""

    faults = []
    for field in EM_ERROR_FIELDS:
        if field not in payload:
            continue
        values = payload[field]
        if not isinstance(values, list):
            faults.append(f"{field}:invalid_format")
            continue
        for value in values[:8]:
            code = value if isinstance(value, str) else ""
            safe_code = code if code in KNOWN_EM_ERRORS else "unknown_error"
            faults.append(f"{field}:{safe_code}")
        if len(values) > 8:
            faults.append(f"{field}:additional_errors")
    return faults


class Pro3EMClient(ShellyClient):
    """Read all three phases from Shelly Pro 3EM in triphase profile."""

    def read_phases(self) -> dict[str, tuple[float, float, float]]:
        """Read phase A/B/C using one EM.GetStatus request."""

        started = time.perf_counter()
        payload = self.rpc("EM.GetStatus", {"id": 0})
        if not isinstance(payload, dict):
            raise RuntimeError("EM.GetStatus returned invalid status")
        faults = em_status_errors(payload)
        if faults:
            raise RuntimeError(
                "EM.GetStatus meter errors: " + ", ".join(faults)
            )
        rpc_ms = (time.perf_counter() - started) * 1000
        result = {}
        for phase, prefix in (("L1", "a"), ("L2", "b"), ("L3", "c")):
            voltage = payload.get(f"{prefix}_voltage")
            frequency = payload.get(f"{prefix}_freq")
            if voltage is None or frequency is None:
                continue
            valid_voltage, valid_frequency = validated_meter_numbers(
                voltage, frequency
            )
            result[phase] = (valid_voltage, valid_frequency, rpc_ms)
        return result
