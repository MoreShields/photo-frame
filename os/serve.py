#!/usr/bin/env python3
"""Serve the frame OS boot files to a PXE client on the LAN.

Boot chain: the firmware gets the iPXE loader over TFTP. iPXE gets its script
over TFTP, then gets the OS image over HTTP and starts it.

Usage: os/serve.py [--dir DIR] [--interface NAME] [--http-port N] [--tftp-port N]
Needs Python 3.9 or later, no packages and no root on macOS. Stop with Ctrl-C.
"""
import argparse
import functools
import http.server
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time

LOADER = "snponly.efi"
IMAGE = "photo-frame.efi"
SCRIPT = "autoexec.ipxe"

RRQ, DATA, ACK, ERROR, OACK = 1, 3, 4, 5, 6
# Largest block that fits in one Ethernet frame without fragmentation.
MAX_BLOCK = 1468
RESEND_SECONDS = 1.0
MAX_TRIES = 5


def log(message):
    print(time.strftime("%H:%M:%S"), message, flush=True)


def default_interface():
    """Return the interface of the default route on macOS, else None."""
    if sys.platform != "darwin":
        return None
    out = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        key, _, value = line.partition(":")
        if key.strip() == "interface":
            return value.strip()
    return None


def interface_address(name):
    """Return the IPv4 address of an interface on macOS, else None."""
    if sys.platform != "darwin" or not name:
        return None
    out = subprocess.run(["ipconfig", "getifaddr", name], capture_output=True, text=True).stdout
    return out.strip() or None


def bind_to_interface(sock, name):
    """Make the socket use one interface only.

    Replies then leave on the LAN interface, also when a VPN has a more
    specific route to the client network.
    """
    if not name:
        return
    if sys.platform == "darwin":
        ip_bound_if = 25  # IP_BOUND_IF from <netinet/in.h>
        sock.setsockopt(socket.IPPROTO_IP, ip_bound_if, socket.if_nametoindex(name))
    else:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, name.encode() + b"\0")


def ipxe_script(http_port):
    """Return the iPXE script that gets the OS image from this server and starts it."""
    url = "http://${next-server}:%d/%s" % (http_port, IMAGE)
    return ("#!ipxe\ndhcp || shell\nchain %s || shell\n" % url).encode()


class Transfer:
    """One file that is being sent to one TFTP client."""

    def __init__(self, name, data, block_size):
        self.name = name
        self.data = data
        self.block_size = block_size
        self.block = 0
        self.packet = b""
        self.sent_at = 0.0
        self.tries = 0

    def block_packet(self):
        start = (self.block - 1) * self.block_size
        return struct.pack("!HH", DATA, self.block & 0xFFFF) + self.data[start:start + self.block_size]

    def is_last_block(self):
        return self.block * self.block_size > len(self.data)


class TftpServer:
    """Read-only TFTP server (RFC 1350, options blksize and tsize).

    All packets use the one server port, so a firewall or NAT between the
    client and this host sees a single UDP flow.
    """

    def __init__(self, sock, read_file):
        self.sock = sock
        self.read_file = read_file
        self.transfers = {}

    def serve_forever(self):
        while True:
            if select.select([self.sock], [], [], RESEND_SECONDS)[0]:
                packet, client = self.sock.recvfrom(2048)
                if len(packet) >= 4:
                    self.handle(packet, client)
            self.resend_stale()

    def send(self, client, transfer, packet):
        transfer.packet = packet
        transfer.sent_at = time.monotonic()
        self.sock.sendto(packet, client)

    def resend_stale(self):
        now = time.monotonic()
        for client, transfer in list(self.transfers.items()):
            if now - transfer.sent_at < RESEND_SECONDS:
                continue
            transfer.tries += 1
            if transfer.tries > MAX_TRIES:
                log("tftp %s: no answer from %s, stopped" % (transfer.name, client[0]))
                del self.transfers[client]
            else:
                self.send(client, transfer, transfer.packet)

    def handle(self, packet, client):
        opcode = struct.unpack("!H", packet[:2])[0]
        if opcode == RRQ:
            self.start(packet, client)
        elif opcode == ACK:
            self.next_block(struct.unpack("!H", packet[2:4])[0], client)
        elif opcode == ERROR:
            # The firmware asks for the file size first, then stops that transfer.
            self.transfers.pop(client, None)

    def start(self, packet, client):
        fields = packet[2:].split(b"\0")
        name = os.path.basename(fields[0].decode("ascii", "replace"))
        options = {k.decode("ascii", "replace").lower(): v for k, v in zip(fields[2::2], fields[3::2])}
        data = self.read_file(name)
        if data is None:
            log("tftp %s: not found (asked by %s)" % (name, client[0]))
            self.sock.sendto(struct.pack("!HH", ERROR, 1) + b"File not found\0", client)
            return

        block_size = 512
        accepted = []
        try:
            if "blksize" in options:
                block_size = max(8, min(int(options["blksize"]), MAX_BLOCK))
                accepted += [b"blksize", str(block_size).encode()]
            if "tsize" in options:
                accepted += [b"tsize", str(len(data)).encode()]
        except ValueError:
            self.sock.sendto(struct.pack("!HH", ERROR, 8) + b"Bad option\0", client)
            return

        transfer = self.transfers[client] = Transfer(name, data, block_size)
        log("tftp %s: %d bytes to %s" % (name, len(data), client[0]))
        if accepted:
            # The client answers an option acknowledgment with ACK 0.
            self.send(client, transfer, struct.pack("!H", OACK) + b"\0".join(accepted) + b"\0")
        else:
            transfer.block = 1
            self.send(client, transfer, transfer.block_packet())

    def next_block(self, acked, client):
        transfer = self.transfers.get(client)
        if transfer is None or acked != transfer.block & 0xFFFF:
            return
        if transfer.block > 0 and transfer.is_last_block():
            log("tftp %s: sent to %s" % (transfer.name, client[0]))
            del self.transfers[client]
            return
        transfer.block += 1
        transfer.tries = 0
        self.send(client, transfer, transfer.block_packet())


class BootFiles(http.server.SimpleHTTPRequestHandler):
    # Keep release artifacts and directory listings off the PXE server.
    def send_head(self):
        if self.path not in ("/" + IMAGE, "/disk/photo-frame.raw.zst"):
            self.send_error(404)
            return None
        return super().send_head()


class BootHttpServer(http.server.ThreadingHTTPServer):
    interface = None

    def server_bind(self):
        bind_to_interface(self.socket, self.interface)
        super().server_bind()


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dir", default=os.path.join(here, "out"), help="directory with the build output")
    parser.add_argument("--interface", default=default_interface(),
                        help="network interface to serve on, or 'any' (default: interface of the default route)")
    parser.add_argument("--http-port", type=int, default=8080)
    parser.add_argument("--tftp-port", type=int, default=69)
    args = parser.parse_args()
    interface = None if args.interface in (None, "any") else args.interface

    for name in (LOADER, IMAGE):
        if not os.path.isfile(os.path.join(args.dir, name)):
            sys.exit("error: %s not found in %s. Run build.sh first." % (name, args.dir))

    def read_file(name):
        if name == SCRIPT:
            return ipxe_script(args.http_port)
        if name == LOADER:
            with open(os.path.join(args.dir, LOADER), "rb") as loader:
                return loader.read()
        return None

    tftp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    bind_to_interface(tftp_socket, interface)
    tftp_socket.bind(("", args.tftp_port))

    BootHttpServer.interface = interface
    handler = functools.partial(BootFiles, directory=args.dir)
    http_server = BootHttpServer(("", args.http_port), handler)
    threading.Thread(target=http_server.serve_forever, daemon=True).start()

    address = interface_address(interface) or "<address of this host>"
    log("serving %s on interface %s" % (args.dir, interface or "any"))
    log("tftp udp/%d: %s, %s    http tcp/%d: %s" % (args.tftp_port, LOADER, SCRIPT, args.http_port, IMAGE))
    log("DHCP for the frame: next-server %s, boot file %s" % (address, LOADER))
    try:
        TftpServer(tftp_socket, read_file).serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
