"""Runs inside its own container during the install stage. Tunnels HTTPS to the package registries and nothing else.

usage: python egress_proxy.py host [host ...]
"""

import ipaddress
import socket
import sys
import threading

ALLOWED = set(sys.argv[1:])


def pump(a: socket.socket, b: socket.socket) -> None:
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def public_address(host: str) -> str:
    for *_, addr in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM):
        if ipaddress.ip_address(addr[0]).is_global:
            return addr[0]
    raise OSError("no public address")


def serve(client: socket.socket) -> None:
    try:
        client.settimeout(30)
        head = b""
        while b"\r\n\r\n" not in head and len(head) < 8192:
            chunk = client.recv(4096)
            if not chunk:
                return
            head += chunk
        method, target, _ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
        host, _, port = target.rpartition(":")
        if method != "CONNECT" or port != "443" or host.lower() not in ALLOWED:
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        upstream = socket.create_connection((public_address(host), 443), 15)
        client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        client.settimeout(300)
        upstream.settimeout(300)
        threading.Thread(target=pump, args=(upstream, client), daemon=True).start()
        pump(client, upstream)
        upstream.close()
    except (OSError, ValueError):
        pass
    finally:
        client.close()


if __name__ == "__main__":
    server = socket.create_server(("0.0.0.0", 3128), backlog=64)  # noqa: S104 - only the job's private network reaches it
    print("ready", flush=True)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=serve, args=(conn,), daemon=True).start()
