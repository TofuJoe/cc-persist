#!/usr/bin/env python3
"""ccb egress proxy: HTTPS CONNECT to allowlisted hosts on port 443, nothing else.

usage: proxy.py LISTEN_IP PORT host [host ...]     ("*.example.com" = any subdomain)
Runs in its own container, the only thing a box can reach. Logs one line per request.
"""
import asyncio, ipaddress, re, socket, sys, time

LISTEN, PORT, ALLOW = sys.argv[1], int(sys.argv[2]), [h.lower() for h in sys.argv[3:]]
SLOTS = asyncio.Semaphore(256)
PACE = asyncio.Lock()        # caps requests at 50/s: logs are kept forever, so don't let a box flood them


def allowed(host):
    return any(host.endswith(a[1:]) if a.startswith("*.") else host == a for a in ALLOW)


def log(verdict, target):
    print(time.strftime("%F %T"), verdict, target, flush=True)


async def pump(r, w):
    try:
        while d := await r.read(65536):
            w.write(d)
            await w.drain()
        w.write_eof()
    except (OSError, RuntimeError):
        w.close()


async def refuse(w, code, why, target):
    log("DENY", "%s (%s)" % (target, why))
    w.write(b"HTTP/1.1 %d ccb-proxy\r\nContent-Length: 0\r\nConnection: close\r\n\r\n" % code)
    await w.drain()


async def handle(r, w):
    up = None
    try:
        async with PACE:
            await asyncio.sleep(0.02)
        async with SLOTS:
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 15)
            line = head.split(b"\r\n", 1)[0].decode("ascii", "replace")
            m = re.fullmatch(r"CONNECT ([A-Za-z0-9.-]{1,253}):(\d{1,5}) HTTP/1\.[01]", line)
            if not m:
                return await refuse(w, 405, "not CONNECT", repr(line[:120]))
            host, port = m[1].lower(), int(m[2])
            target = "%s:%d" % (host, port)
            if port != 443 or not allowed(host):
                return await refuse(w, 403, "not allowlisted", target)
            # IPv4 only; connect to the address that was checked, so DNS can't swap in a LAN one.
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
            ips = [i[4][0] for i in infos if ipaddress.ip_address(i[4][0]).is_global]
            if not ips:
                return await refuse(w, 403, "resolves to a non-public address", target)
            ur, up = await asyncio.wait_for(asyncio.open_connection(ips[0], port), 15)
            log("ALLOW", target)
            w.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await asyncio.gather(pump(r, up), pump(ur, w))
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError) as e:
        log("ERROR", type(e).__name__)
    finally:
        for s in (up, w):
            if s:
                s.close()


async def main():
    async with await asyncio.start_server(handle, LISTEN, PORT) as s:
        log("START", "allow: " + " ".join(ALLOW))
        await s.serve_forever()

asyncio.run(main())
