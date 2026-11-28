"""OPC UA link to the CODESYS PLC.

Each exchange reads ``abDataToXbox`` (ARRAY[0..1] OF BOOL) from the PLC and
writes ``abDataFromXbox`` (ARRAY[0..13] OF BOOL) and ``afDataFromXbox``
(ARRAY[0..9] OF LREAL) in one write request; all three nodes are looked up by
their browse paths. The session logs in anonymously. It is opened on the first
exchange and re-opened after errors, at most once per ``retry_interval`` seconds.

Uses asyncua's blocking wrapper: every Client runs its own event-loop thread
until it is disconnected, so the gateway thread can call it like a normal API.
"""

import logging
from collections.abc import Sequence
from time import monotonic

from asyncua import ua
from asyncua.sync import Client

log = logging.getLogger(__name__)

# Array lengths of the PLC variables; CODESYS only accepts writes of the whole array.
AB_TO_XBOX_LEN = 2  # abDataToXbox: ARRAY[0..1] OF BOOL
AB_FROM_XBOX_LEN = 14  # abDataFromXbox: ARRAY[0..13] OF BOOL
AF_FROM_XBOX_LEN = 10  # afDataFromXbox: ARRAY[0..9] OF LREAL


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
        timeout: float = 2.0,
        retry_interval: float = 1.0,
    ) -> None:
        self.ip = ip
        self.port = port
        self.url = f"opc.tcp://{ip}:{port}"
        self.path_in_abDataToXbox = list(path_in_abDataToXbox)
        self.path_out_abDataFromXbox = list(path_out_abDataFromXbox)
        self.path_out_afDataFromXbox = list(path_out_afDataFromXbox)
        self.timeout = timeout  # seconds the PLC may take to answer one request
        self.retry_interval = retry_interval

        self._client: Client | None = None
        self._session_open = False  # connect() of the current client succeeded
        self._ab_to_xbox_node = None  # abDataToXbox: PLC -> Xbox
        self._ab_from_xbox_node = None  # abDataFromXbox: Xbox -> PLC
        self._af_from_xbox_node = None  # afDataFromXbox: Xbox -> PLC
        self._ab_to_xbox = [False] * AB_TO_XBOX_LEN  # last abDataToXbox read
        self._retry_at = 0.0  # monotonic time of the next allowed connect attempt
        self._link_down = False  # True once the current outage has been logged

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
        except Exception as e:  # noqa: BLE001  # any I/O error must not stop the gateway
            # Also closes the session if connect() worked but the browse failed.
            self._drop_link(e)
            return False
        self._link_down = False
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

        ``ab_from_xbox`` must hold 14 and ``af_from_xbox`` 10 values (raises
        ValueError otherwise). While the PLC is unreachable nothing is written
        and the last abDataToXbox read is returned.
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

        if self._client is None and (
            monotonic() < self._retry_at or not self.connect()
        ):
            return list(self._ab_to_xbox)
        try:
            ab_to_xbox = [bool(b) for b in self._ab_to_xbox_node.read_value()]
            if len(ab_to_xbox) != AB_TO_XBOX_LEN:
                raise ValueError(
                    f"abDataToXbox has {len(ab_to_xbox)} elements, "
                    f"expected {AB_TO_XBOX_LEN}"
                )
            self._ab_to_xbox = ab_to_xbox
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

    def _drop_link(self, error: Exception) -> None:
        """Close the session and schedule the next connect attempt; log only the first failure."""
        self.disconnect()
        self._retry_at = monotonic() + self.retry_interval
        if not self._link_down:
            self._link_down = True
            log.warning(
                "PLC at %s unreachable (%s), retrying every %.1f s",
                self.url,
                str(error) or type(error).__name__,  # asyncua errors often have no text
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
