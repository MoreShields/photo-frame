"""Wi-Fi control for the frame through the iwd daemon on the system D-Bus.

iwd does the scan, the connection and the storage of passwords. This module
only asks iwd. A password goes to iwd and is not kept or logged here.
"""
import logging
import os
import threading
import time

try:
    import jeepney
    from jeepney.io.blocking import open_dbus_connection
except ImportError:  # A development computer can be without jeepney.
    jeepney = None

log = logging.getLogger("photoframe.wifi")

IWD = "net.connman.iwd"
STATION, NETWORK, KNOWN = IWD + ".Station", IWD + ".Network", IWD + ".KnownNetwork"
SYSTEM_BUS = "unix:path=/run/dbus/system_bus_socket"
# Object path on which iwd asks this process for a password.
AGENT_PATH = "/photoframe/wifi"
# Network types the settings page can join. Enterprise (8021x) networks are not listed.
SECURITIES = ("open", "psk")
CALL_TIMEOUT, CONNECT_TIMEOUT = 5, 45
MAX_NETWORKS = 30
# Lowest signal level in dBm for 4, 3 and 2 bars.
BAR_LEVELS = (-55, -67, -78)
UNAVAILABLE = {"state": "unavailable", "ssid": None, "scanning": False, "networks": []}


class WifiError(Exception):
    """Only local, owner-facing text is allowed in this exception."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class BusError(Exception):
    """An iwd call failed. `name` is the D-Bus error name, "timeout" or "unavailable"."""

    def __init__(self, name):
        super().__init__(name)
        self.name = name


class IwdBus:
    """One connection to iwd on the system bus. Use it as a context manager."""

    def __init__(self):
        if jeepney is None:
            raise BusError("unavailable")
        try:
            self.conn = open_dbus_connection(os.environ.get("DBUS_SYSTEM_BUS_ADDRESS") or SYSTEM_BUS)
        except (OSError, RuntimeError, ValueError):
            raise BusError("unavailable") from None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.conn.close()

    @staticmethod
    def _body(reply):
        if reply.header.message_type == jeepney.MessageType.error:
            raise BusError(reply.header.fields.get(jeepney.HeaderFields.error_name, ""))
        return reply.body

    def _call(self, path, interface, method, signature=None, body=()):
        message = jeepney.new_method_call(jeepney.DBusAddress(path, IWD, interface), method, signature, body)
        try:
            return self._body(self.conn.send_and_get_reply(message, timeout=CALL_TIMEOUT))
        except TimeoutError:
            raise BusError("timeout") from None
        except OSError:
            raise BusError("unavailable") from None

    def objects(self):
        """All iwd objects as {path: {interface: {property: value}}}."""
        (tree,) = self._call("/", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")
        return {path: {interface: {name: value[1] for name, value in properties.items()}
                       for interface, properties in interfaces.items()}
                for path, interfaces in tree.items()}

    def ordered_networks(self, station):
        """Networks in range as [(path, signal in 1/100 dBm)], in the display order of iwd."""
        return self._call(station, STATION, "GetOrderedNetworks")[0]

    def call(self, path, interface, method):
        self._call(path, interface, method)

    def connect(self, network, password):
        """Connect to a network and wait for the result.

        iwd asks for the password only when it has none saved for the network.
        """
        self._call("/net/connman/iwd", IWD + ".AgentManager", "RegisterAgent", "o", (AGENT_PATH,))
        fields, types = jeepney.HeaderFields, jeepney.MessageType
        serial = next(self.conn.outgoing_serial)
        deadline = time.monotonic() + CONNECT_TIMEOUT
        try:
            self.conn.send(jeepney.new_method_call(jeepney.DBusAddress(network, IWD, NETWORK), "Connect"),
                           serial=serial)
            while True:
                message = self.conn.receive(timeout=max(0, deadline - time.monotonic()))
                header = message.header
                if header.fields.get(fields.reply_serial) == serial:
                    self._body(message)
                    return
                if header.message_type != types.method_call or header.fields.get(fields.path) != AGENT_PATH:
                    continue
                member = header.fields.get(fields.member)
                if member == "RequestPassphrase" and password is not None:
                    answer = jeepney.new_method_return(message, "s", (password,))
                elif member in ("Cancel", "Release"):
                    answer = jeepney.new_method_return(message)
                else:
                    answer = jeepney.new_error(message, IWD + ".Agent.Error.Canceled")
                if not header.flags & jeepney.MessageFlag.no_reply_expected:
                    self.conn.send(answer)
        except TimeoutError:
            raise BusError("timeout") from None
        except OSError:
            raise BusError("unavailable") from None


def signal_bars(signal):
    """Signal strength as 1 to 4 bars, from the iwd value in 1/100 dBm."""
    return 4 - sum(signal / 100 < level for level in BAR_LEVELS)


def _check_network(ssid, security):
    if (not isinstance(ssid, str) or not 1 <= len(ssid.encode("utf-8", "replace")) <= 32
            or security not in SECURITIES):
        raise WifiError(400, "Select a Wi-Fi network from the list.")


class Wifi:
    """Wi-Fi status and actions for the settings page.

    `bus` opens a connection to iwd. Tests give a stand-in.
    """

    def __init__(self, bus=IwdBus):
        self.bus = bus
        self._change = threading.Lock()  # one connect or forget at a time

    @staticmethod
    def _read(bus):
        """Station state and the networks in range, with the iwd object paths."""
        objects = bus.objects()
        station = next((path for path in sorted(objects) if STATION in objects[path]), None)
        if station is None:
            raise BusError("unavailable")
        networks = []
        for path, signal in bus.ordered_networks(station):
            properties = objects.get(path, {}).get(NETWORK)
            if properties and properties.get("Type") in SECURITIES and properties.get("Name"):
                networks.append({"path": path, "ssid": properties["Name"], "security": properties["Type"],
                                 "signal": signal_bars(signal), "known": "KnownNetwork" in properties,
                                 "connected": properties.get("Connected") is True})
        return objects, station, networks

    def _status(self, bus):
        objects, station, networks = self._read(bus)
        properties = objects[station][STATION]
        state = {"connected": "connected", "roaming": "connected",
                 "connecting": "connecting"}.get(properties.get("State"), "disconnected")
        current = objects.get(properties.get("ConnectedNetwork"), {}).get(NETWORK, {})
        return {"state": state,
                "ssid": current.get("Name") if state != "disconnected" else None,
                "scanning": properties.get("Scanning") is True,
                "networks": [{key: network[key] for key in ("ssid", "security", "signal", "known", "connected")}
                             for network in networks[:MAX_NETWORKS]]}

    def _action(self, name, action):
        """Run an action that needs iwd, and give the new status."""
        try:
            with self.bus() as bus:
                action(bus)
                return self._status(bus)
        except BusError as exc:
            log.warning("Wi-Fi %s failed: %s", name, exc.name)
            if exc.name == "unavailable":
                raise WifiError(503, "Wi-Fi is not available on this frame.") from None
            raise WifiError(502, "The frame couldn’t change the Wi-Fi connection.") from None

    def _exclusive(self, name, action):
        if not self._change.acquire(blocking=False):
            raise WifiError(409, "The frame is busy with another Wi-Fi change.")
        try:
            return self._action(name, action)
        finally:
            self._change.release()

    def status(self):
        try:
            with self.bus() as bus:
                return self._status(bus)
        except BusError:
            return dict(UNAVAILABLE)

    def scan(self):
        def scan(bus):
            _, station, _ = self._read(bus)
            try:
                bus.call(station, STATION, "Scan")
            except BusError as exc:
                if exc.name != IWD + ".Busy":  # A scan is already in progress.
                    raise
        return self._action("scan", scan)

    def connect(self, ssid, security, password=None):
        _check_network(ssid, security)
        if password is not None and (security != "psk" or not isinstance(password, str)
                                     or not 8 <= len(password) <= 63
                                     or any(not " " <= c <= "~" for c in password)):
            raise WifiError(400, "A Wi-Fi password has 8 to 63 characters.")

        def connect(bus):
            _, _, networks = self._read(bus)
            network = next((n for n in networks if (n["ssid"], n["security"]) == (ssid, security)), None)
            if network is None:
                raise WifiError(404, "That network is not in range now.")
            if security == "psk" and not network["known"] and password is None:
                raise WifiError(400, "Enter the Wi-Fi password.")
            try:
                bus.connect(network["path"], password)
            except BusError as exc:
                if exc.name == "unavailable":
                    raise
                log.warning("Wi-Fi connect failed: %s", exc.name)
                if exc.name == "timeout":
                    raise WifiError(504, "The network didn’t answer. Try again.") from None
                if security == "open":
                    raise WifiError(502, "Couldn’t connect to this network.") from None
                if network["known"]:
                    raise WifiError(502, "Couldn’t connect. If the password changed, forget this network "
                                         "and connect again.") from None
                raise WifiError(400, "Couldn’t connect. Check the password and try again.") from None
        return self._exclusive("connect", connect)

    def forget(self, ssid, security):
        _check_network(ssid, security)

        def forget(bus):
            for path, interfaces in bus.objects().items():
                saved = interfaces.get(KNOWN)
                if saved and (saved.get("Name"), saved.get("Type")) == (ssid, security):
                    return bus.call(path, KNOWN, "Forget")
            raise WifiError(404, "That network is not saved on this frame.")
        return self._exclusive("forget", forget)
