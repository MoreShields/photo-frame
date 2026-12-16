"""Wi-Fi status and actions against a stand-in for the iwd bus, and the HTTP routes."""
import http.client
import json
import unittest
from itertools import count

from helpers import TempDirTestCase, start_server
from photoframe import wifi
from photoframe.wifi import IWD, KNOWN, NETWORK, STATION, BusError, IwdBus, Wifi, WifiError
from server import FrameApp

DEVICE = "/net/connman/iwd/0/3"
HOME, CAFE, WORK, FAR = (DEVICE + "/" + name for name in ("home_psk", "cafe_open", "work_8021x", "far_psk"))
SAVED_HOME = "/net/connman/iwd/home_psk"


class FakeBus:
    """Stand-in for IwdBus: one station, with Home (saved, connected), Cafe, Work and Far in range."""

    def __init__(self):
        self.calls = []
        self.connect_error = None
        self.tree = {
            "/net/connman/iwd": {IWD + ".AgentManager": {}},
            DEVICE: {STATION: {"State": "connected", "ConnectedNetwork": HOME, "Scanning": False}},
            HOME: {NETWORK: {"Name": "Home", "Type": "psk", "Connected": True, "KnownNetwork": SAVED_HOME}},
            CAFE: {NETWORK: {"Name": "Cafe", "Type": "open", "Connected": False}},
            WORK: {NETWORK: {"Name": "Work", "Type": "8021x", "Connected": False}},
            FAR: {NETWORK: {"Name": "Far", "Type": "psk", "Connected": False}},
            SAVED_HOME: {KNOWN: {"Name": "Home", "Type": "psk"}},
        }

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def objects(self):
        return self.tree

    def ordered_networks(self, station):
        return [(HOME, -4800), (CAFE, -6000), (WORK, -6100), (FAR, -8500), (DEVICE + "/gone_psk", -9000)]

    def call(self, path, interface, method):
        self.calls.append((path, method))

    def connect(self, network, password):
        self.calls.append((network, "Connect", password))
        if self.connect_error:
            raise BusError(self.connect_error)


def no_bus():
    raise BusError("unavailable")


class WifiTests(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus()
        self.wifi = Wifi(self.bus)

    def failure(self, *args):
        with self.assertRaises(WifiError) as raised:
            self.wifi.connect(*args)
        return raised.exception.status

    def test_status_lists_only_networks_the_page_can_join(self):
        status = self.wifi.status()
        self.assertEqual((status["state"], status["ssid"], status["scanning"]), ("connected", "Home", False))
        self.assertEqual(status["networks"], [
            {"ssid": "Home", "security": "psk", "signal": 4, "known": True, "connected": True},
            {"ssid": "Cafe", "security": "open", "signal": 3, "known": False, "connected": False},
            {"ssid": "Far", "security": "psk", "signal": 1, "known": False, "connected": False}])
        self.assertNotIn("/net/connman", json.dumps(status))

    def test_no_iwd_is_unavailable(self):
        offline = Wifi(no_bus)
        self.assertEqual(offline.status(), wifi.UNAVAILABLE)
        with self.assertRaises(WifiError) as raised:
            offline.scan()
        self.assertEqual(raised.exception.status, 503)
        self.bus.tree.pop(DEVICE)  # iwd runs, but there is no Wi-Fi adapter
        self.assertEqual(self.wifi.status()["state"], "unavailable")

    def test_scan(self):
        self.wifi.scan()
        self.assertEqual(self.bus.calls, [(DEVICE, "Scan")])

    def test_connect_gives_the_password_to_iwd(self):
        self.wifi.connect("Far", "psk", "correct horse")
        self.wifi.connect("Cafe", "open")
        self.wifi.connect("Home", "psk")  # saved: iwd has the password
        self.assertEqual(self.bus.calls, [(FAR, "Connect", "correct horse"), (CAFE, "Connect", None),
                                          (HOME, "Connect", None)])

    def test_connect_refuses_bad_requests_before_iwd(self):
        for args in (("Far", "psk"), ("Far", "psk", "short"), ("Far", "psk", "x" * 64), ("Far", "psk", "pässword"),
                     ("Cafe", "open", "password1"), ("Work", "8021x", "password1"), ("", "psk", "password1"),
                     ("x" * 33, "psk", "password1"), (5, "psk", "password1")):
            self.assertEqual(self.failure(*args), 400, args)
        self.assertEqual(self.failure("Elsewhere", "psk", "password1"), 404)
        self.assertEqual(self.bus.calls, [])

    def test_connect_failures_have_owner_messages(self):
        self.bus.connect_error = IWD + ".Failed"
        self.assertEqual(self.failure("Far", "psk", "wrong password"), 400)
        self.assertEqual(self.failure("Home", "psk"), 502)
        self.bus.connect_error = "timeout"
        self.assertEqual(self.failure("Cafe", "open"), 504)
        self.bus.connect_error = "unavailable"
        self.assertEqual(self.failure("Cafe", "open"), 503)

    def test_one_change_at_a_time(self):
        self.wifi._change.acquire()
        self.assertEqual(self.failure("Cafe", "open"), 409)

    def test_forget(self):
        self.wifi.forget("Home", "psk")
        self.assertEqual(self.bus.calls, [(SAVED_HOME, "Forget")])
        with self.assertRaises(WifiError) as raised:
            self.wifi.forget("Far", "psk")
        self.assertEqual(raised.exception.status, 404)


@unittest.skipUnless(wifi.jeepney, "jeepney is not installed")
class AgentTests(unittest.TestCase):
    """The connect conversation of IwdBus, with scripted messages from iwd."""

    def bus(self, incoming):
        test, jeepney = self, wifi.jeepney

        class Connection:
            outgoing_serial = count(1)
            sent = []

            def send_and_get_reply(self, message, timeout=None):  # RegisterAgent
                next(self.outgoing_serial)
                return jeepney.new_method_return(message)

            def send(self, message, serial=None):
                message.header.serial = serial
                self.sent.append(message)

            def receive(self, timeout=None):
                if not incoming:
                    raise TimeoutError
                return incoming.pop(0)(self.sent[0])

        bus = IwdBus.__new__(IwdBus)
        bus.conn = Connection()
        test.sent = bus.conn.sent
        return bus

    @staticmethod
    def ask(member):
        def message(connect):
            call = wifi.jeepney.new_method_call(
                wifi.jeepney.DBusAddress(wifi.AGENT_PATH, ":1.5", IWD + ".Agent"), member, "o", (FAR,))
            call.header.serial = 70
            return call
        return message

    def test_password_goes_only_to_the_passphrase_request(self):
        jeepney = wifi.jeepney
        self.bus([self.ask("RequestPassphrase"), self.ask("RequestUserPassword"),
                  lambda connect: jeepney.new_method_return(connect)]).connect(FAR, "correct horse")
        connect, answer, refusal = self.sent
        self.assertEqual(connect.header.fields[jeepney.HeaderFields.path], FAR)
        self.assertEqual(answer.body, ("correct horse",))
        self.assertEqual(refusal.header.message_type, jeepney.MessageType.error)
        self.assertEqual(refusal.body, ())

    def test_error_and_timeout(self):
        jeepney = wifi.jeepney
        with self.assertRaises(BusError) as raised:
            self.bus([lambda connect: jeepney.new_error(connect, IWD + ".Failed")]).connect(FAR, "wrong password")
        self.assertEqual(raised.exception.name, IWD + ".Failed")
        with self.assertRaises(BusError) as raised:
            self.bus([self.ask("RequestPassphrase")]).connect(FAR, None)
        self.assertEqual(raised.exception.name, "timeout")
        self.assertEqual(self.sent[1].header.message_type, jeepney.MessageType.error)


class WifiHttpTests(TempDirTestCase):
    def serve(self, wifi_control):
        self.port = start_server(self, FrameApp(self.state_dir(), None, wifi=wifi_control))

    def call(self, method, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_routes(self):
        bus = FakeBus()
        self.serve(Wifi(bus))
        status, body = self.call("GET", "/api/wifi/status")
        self.assertEqual((status, body["ssid"], len(body["networks"])), (200, "Home", 3))
        status, body = self.call("POST", "/api/wifi/connect", {"ssid": "Far", "security": "psk", "password": "correct horse"})
        self.assertEqual((status, body["state"]), (200, "connected"))
        self.assertEqual(self.call("POST", "/api/wifi/scan", {})[0], 200)
        self.assertEqual(self.call("POST", "/api/wifi/forget", {"ssid": "Home", "security": "psk"})[0], 200)
        self.assertEqual(bus.calls, [(FAR, "Connect", "correct horse"), (DEVICE, "Scan"), (SAVED_HOME, "Forget")])

    def test_bad_requests(self):
        self.serve(Wifi(FakeBus()))
        for path, body in (("scan", {"now": True}), ("connect", {"ssid": "Far"}), ("connect", []),
                           ("connect", {"ssid": "Far", "security": "psk", "password": "correct horse", "x": 1}),
                           ("forget", {"ssid": "Home"})):
            status, reply = self.call("POST", "/api/wifi/" + path, body)
            self.assertEqual((status, set(reply)), (400, {"error"}), path)
        self.assertEqual(self.call("GET", "/api/wifi/connect")[0], 405)
        self.assertEqual(self.call("POST", "/api/wifi/status", {})[0], 405)
        self.assertEqual(self.call("POST", "/api/wifi/scan", {}, Origin="http://evil.example")[0], 403)

    def test_frame_without_wifi_control(self):
        self.serve(None)
        self.assertEqual(self.call("GET", "/api/wifi/status"), (200, wifi.UNAVAILABLE))
        self.assertEqual(self.call("POST", "/api/wifi/scan", {})[0], 503)


if __name__ == "__main__":
    unittest.main()
