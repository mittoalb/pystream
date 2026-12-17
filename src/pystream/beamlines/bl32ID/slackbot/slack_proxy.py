"""Tiny HTTPS CONNECT proxy: localhost only, Slack domains only.
Runs on a host that can reach slack.com (txmthree); txm4 reaches it through
an `ssh -L` forward and points the Slack bridge's https_proxy at it."""
import socket, sys, threading
ALLOW = ("slack.com", "slack-msgs.com", "slack-edge.com", "slack-files.com")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 3128


def pipe(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(c):
    try:
        req = b""
        while b"\r\n\r\n" not in req and len(req) < 8192:
            d = c.recv(4096)
            if not d:
                return
            req += d
        line = req.split(b"\r\n")[0].decode("latin1").split()
        if len(line) < 2 or line[0] != "CONNECT":
            c.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        host, _, port = line[1].rpartition(":")
        if port != "443" or not any(host == d or host.endswith("." + d) for d in ALLOW):
            c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        u = socket.create_connection((host, 443), timeout=10)
        c.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        threading.Thread(target=pipe, args=(u, c), daemon=True).start()
        pipe(c, u)
    except OSError:
        pass
    finally:
        c.close()


srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", PORT))
srv.listen(50)
while True:
    conn, _ = srv.accept()
    threading.Thread(target=handle, args=(conn,), daemon=True).start()
