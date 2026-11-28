"""OPC UA link to the CODESYS PLC.

Each exchange reads ``abDataToXbox`` (ARRAY[0..7] OF BOOL) from the PLC and
writes ``abDataFromXbox`` (ARRAY[0..15] OF BOOL) and ``afDataFromXbox``
(ARRAY[0..7] OF LREAL) in one write request; all three nodes are looked up by
their browse paths. The session logs in anonymously. It is opened on the first
exchange and re-opened after errors, at most once per ``retry_interval`` seconds.
On each connect the sizes of the two written arrays are checked, so a PLC
program with other sizes is reported by name instead of as BadOutOfRange.
A failure is logged once per outage (and again if its reason changes), the
recovery once.

With ``toggle_index`` set, that abDataFromXbox element flips every
TOGGLE_PERIOD_S in each write: a watchdog for the PLC, which can go to a safe
state when the bit stops changing (gateway stopped, link down, Pi hung).

Uses asyncua's blocking wrapper: every Client runs its own event-loop thread
until it is disconnected, so the gateway thread can call it like a normal API.
"""

import logging
from collections.abc import Callable, Sequence
from time import monotonic

from asyncua import ua
from asyncua.sync import Client

log = logging.getLogger(__name__)

# Array lengths of the PLC variables; CODESYS only accepts writes of the whole array.
AB_TO_XBOX_LEN = 8  # abDataToXbox: ARRAY[0..7] OF BOOL
AB_FROM_XBOX_LEN = 16  # abDataFromXbox: ARRAY[0..15] OF BOOL
AF_FROM_XBOX_LEN = 8  # afDataFromXbox: ARRAY[0..7] OF LREAL

TOGGLE_PERIOD_S = 0.5  # the toggle bit flips this often


def _check_size(value: object, name: str, expected: int) -> None:
    """Raise ValueError unless ``value``, as read from the PLC, has ``expected`` elements."""
    if not isinstance(value, list):
        raise ValueError(
            f"{name} on the PLC is a {type(value).__name__}, expected {expected} elements"
        )
    if len(value) != expected:
        raise ValueError(f"{name} on the PLC has {len(value)} elements, expected {expected}")


class CodesysOpcUa:
    """Exchanges the Xbox I/O arrays with the PLC over OPC UA.

    The browse paths have no defaults: pass them from the [plc] section of
    config.toml, whose keys the parameter names match.
    in = read from the PLC (PLC -> Xbox), out = written to the PLC (Xbox -> PLC).
    """

    def __init__(
        self,
        ip: str = "127.0.0.1",
        port: int = 4840,
        *,
        path_in_abDataToXbox: Sequence[str],
        path_out_abDataFromXbox: Sequence[str],
        path_out_afDataFromXbox: Sequence[str],
        toggle_index: int | None = None,
        timeout: float = 2.0,
        retry_interval: float = 1.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if toggle_index is not None and not 0 <= toggle_index < AB_FROM_XBOX_LEN:
            raise ValueError(
                f"toggle_index must be 0..{AB_FROM_XBOX_LEN - 1}, got {toggle_index}"
            )
        self.ip = ip
        self.port = port
        self.url = f"opc.tcp://{ip}:{port}"
        self.path_in_abDataToXbox = list(path_in_abDataToXbox)
        self.path_out_abDataFromXbox = list(path_out_abDataFromXbox)
        self.path_out_afDataFromXbox = list(path_out_afDataFromXbox)
        self.toggle_index = toggle_index  # abDataFromXbox element that flips every TOGGLE_PERIOD_S
        self.timeout = timeout  # seconds the PLC may take to answer one request
        self.retry_interval = retry_interval
        self._clock = clock

        self._client: Client | None = None
        self._session_open = False  # connect() of the current client succeeded
        self._ab_to_xbox_node = None  # abDataToXbox: PLC -> Xbox
        self._ab_from_xbox_node = None  # abDataFromXbox: Xbox -> PLC
        self._af_from_xbox_node = None  # afDataFromXbox: Xbox -> PLC
        self._ab_to_xbox = [False] * AB_TO_XBOX_LEN  # last abDataToXbox read
        self._retry_at = 0.0  # monotonic time of the next allowed connect attempt
        self._failure: str | None = None  # reason of the current outage as logged; None = link works

    @property
    def connected(self) -> bool:
        """True while an OPC UA session is open."""
        return self._client is not None

    def connect(self) -> bool:
        """Open a session and look up the I/O nodes. Returns True on success."""
        self._client = Client(self.url, timeout=self.timeout)
        try:
            self._client.connect()
            self._session_open = True
            root = self._client.get_root_node()
            self._ab_to_xbox_node = root.get_child(self.path_in_abDataToXbox)
            self._ab_from_xbox_node = root.get_child(self.path_out_abDataFromXbox)
            self._af_from_xbox_node = root.get_child(self.path_out_afDataFromXbox)
            # CODESYS rejects a write of another size with BadOutOfRange, which
            # doesn't say which array is wrong; check them once per session instead.
            _check_size(self._ab_from_xbox_node.read_value(), "abDataFromXbox", AB_FROM_XBOX_LEN)
            _check_size(self._af_from_xbox_node.read_value(), "afDataFromXbox", AF_FROM_XBOX_LEN)
        except Exception as e:  # noqa: BLE001  # any I/O error must not stop the gateway
            # Also closes the session if connect() worked but the browse or check failed.
            self._drop_link(e)
            return False
        if self._failure is None:  # during an outage, exchange() logs the recovery
            log.info("Connected to PLC at %s", self.url)
        return True

    def disconnect(self) -> None:
        """Close the session, if any, and stop the client's thread. Never raises."""
        client, self._client = self._client, None
        session_open, self._session_open = self._session_open, False
        self._ab_to_xbox_node = None
        self._ab_from_xbox_node = self._af_from_xbox_node = None
        if client is not None:
            try:
                if session_open:
                    client.disconnect()
                else:
                    # A failed connect() cleans up after itself; disconnect() would only
                    # log a warning on every retry, so just stop the client's thread.
                    client.disconnect_socket()
            except Exception as e:  # noqa: BLE001  # the link may already be dead
                log.debug("Ignoring error while disconnecting from PLC: %s", e)

    def exchange(
        self, ab_from_xbox: Sequence[bool], af_from_xbox: Sequence[float]
    ) -> list[bool]:
        """Write abDataFromXbox and afDataFromXbox, and return abDataToXbox.

        ``ab_from_xbox`` must hold AB_FROM_XBOX_LEN and ``af_from_xbox``
        AF_FROM_XBOX_LEN values (raises ValueError otherwise); the toggle
        element, if any, is overwritten. While no
        exchange works (PLC unreachable, array sizes on the PLC wrong, ...)
        nothing is written and the last abDataToXbox read is returned.
        """
        ab_from_xbox = [bool(b) for b in ab_from_xbox]
        af_from_xbox = [float(f) for f in af_from_xbox]
        if len(ab_from_xbox) != AB_FROM_XBOX_LEN:
            raise ValueError(
                f"abDataFromXbox needs {AB_FROM_XBOX_LEN} values, got {len(ab_from_xbox)}"
            )
        if len(af_from_xbox) != AF_FROM_XBOX_LEN:
            raise ValueError(
                f"afDataFromXbox needs {AF_FROM_XBOX_LEN} values, got {len(af_from_xbox)}"
            )
        if self.toggle_index is not None:
            # From the clock, not per write, so a slow or irregular cycle can't stall it.
            ab_from_xbox[self.toggle_index] = int(self._clock() // TOGGLE_PERIOD_S) % 2 == 1

        if self._client is None and (
            self._clock() < self._retry_at or not self.connect()
        ):
            return list(self._ab_to_xbox)
        try:
            value = self._ab_to_xbox_node.read_value()
            _check_size(value, "abDataToXbox", AB_TO_XBOX_LEN)
            ab_to_xbox = [bool(b) for b in value]
            # Both arrays in one write request, so the PLC sees them in the same cycle.
            self._client.write_values(
                [self._ab_from_xbox_node, self._af_from_xbox_node],
                [
                    ua.Variant(ab_from_xbox, ua.VariantType.Boolean),
                    ua.Variant(af_from_xbox, ua.VariantType.Double),  # LREAL
                ],
            )
        except Exception as e:  # noqa: BLE001  # any I/O error must not stop the gateway
            self._drop_link(e)
            return list(self._ab_to_xbox)
        self._ab_to_xbox = ab_to_xbox
        if self._failure is not None:
            self._failure = None
            log.info("Exchange with PLC at %s works again", self.url)
        return list(self._ab_to_xbox)

    def _drop_link(self, error: Exception) -> None:
        """Close the session and schedule the next connect attempt. Logs the first
        failure of an outage and every change of its reason, not every retry."""
        self.disconnect()
        self._retry_at = self._clock() + self.retry_interval
        reason = str(error) or type(error).__name__  # asyncua errors often have no text
        if reason != self._failure:
            self._failure = reason
            log.warning(
                "Exchange with PLC at %s failed (%s), retrying every %.1f s",
                self.url,
                reason,
                self.retry_interval,
            )


if __name__ == "__main__":
    # Manual smoke test: one exchange with the PLC from config.toml, writing random values.
    import random
    import sys

    from models import Settings, default_config_path

    logging.basicConfig(level=logging.INFO)
    plc_settings = Settings.from_toml(default_config_path()).plc
    plc = CodesysOpcUa(
        ip=plc_settings.ip,
        port=plc_settings.port,
        path_in_abDataToXbox=plc_settings.path_in_abDataToXbox,
        path_out_abDataFromXbox=plc_settings.path_out_abDataFromXbox,
        path_out_afDataFromXbox=plc_settings.path_out_afDataFromXbox,
    )
    ab_from_xbox = [random.random() < 0.5 for _ in range(AB_FROM_XBOX_LEN)]
    af_from_xbox = [
        round(random.uniform(-1.0, 1.0), 3) for _ in range(AF_FROM_XBOX_LEN)
    ]
    ab_to_xbox = plc.exchange(ab_from_xbox, af_from_xbox)
    # exchange() never raises on I/O errors; a failed exchange closes the session.
    ok = plc.connected
    plc.disconnect()
    if not ok:
        sys.exit("Exchange with the PLC failed, nothing written (see warning above).")
    print("abDataFromXbox written =", ab_from_xbox)
    print("afDataFromXbox written =", af_from_xbox)
    print("abDataToXbox read      =", ab_to_xbox)
