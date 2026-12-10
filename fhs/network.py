"""Authenticated HTTPS CONNECT forwarding for an active FreeHand conversation."""
import asyncio
import base64
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, suppress
import hmac
import ipaddress
import re
import secrets
import socket
import threading
import weakref


def mode(value):
    if value is True:
        return "full"
    if value is False:
        return "none"
    if value not in ("none", "allowlist", "full"):
        raise ValueError('network must be "none", "allowlist", "full", or a boolean')
    return value


def hostname(value):
    if not isinstance(value, str):
        raise ValueError("expected a DNS hostname")
    name = value.lower().removesuffix(".")
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if (len(name) > 253 or not re.fullmatch(rf"{label}(?:\.{label})+", name, re.ASCII)
            or name.rsplit(".", 1)[1].isdigit()):
        raise ValueError("expected a DNS hostname such as pypi.org")
    return name


def domains(values):
    if not isinstance(values, list):
        raise ValueError("allowed_domains must be an array of DNS hostnames")
    result = []
    for value in values:
        if isinstance(value, str) and value.startswith("*."):
            result.append("*." + hostname(value[2:]))
        else:
            result.append(hostname(value))
    return sorted(set(result))


async def connect_public(host):
    loop = asyncio.get_running_loop()
    records = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for _, _, _, _, address in records:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved:
            raise PermissionError("non-public address")
    for family, _, _, _, address in records:
        # Connect to the exact checked address, without resolving the name again.
        try:
            return await asyncio.wait_for(asyncio.open_connection(address[0], 443, family=family,
                                          flags=socket.AI_NUMERICHOST), 5)
        except OSError:
            continue
    raise OSError("no reachable public address")


async def relay(reader, writer):
    while chunk := await reader.read(65536):
        writer.write(chunk)
        await writer.drain()
    writer.write_eof()


class Proxy:
    def __init__(self, patterns):
        self.patterns = domains(patterns)
        self.secret = secrets.token_urlsafe(32)
        self.auth = b"Basic " + base64.b64encode(("fhs:" + self.secret).encode())
        self.denied = set()
        self.lock = threading.Lock()

    def take_denied(self):
        with self.lock:
            result = sorted(self.denied)
            self.denied.clear()
            return result

    async def handle(self, reader, client):
        upstream = None
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            first, *headers = header.split(b"\r\n")
            credentials = [line.partition(b":")[2].strip() for line in headers
                           if line.partition(b":")[0].lower() == b"proxy-authorization"]
            if len(credentials) != 1 or not hmac.compare_digest(credentials[0], self.auth):
                client.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="fhs"\r\n\r\n')
                return
            match = re.fullmatch(rb"CONNECT ([a-zA-Z0-9.-]+):443 HTTP/1\.[01]", first)
            if not match:
                client.write(b"HTTP/1.1 403 Only CONNECT to port 443 is allowed\r\n\r\n")
                return
            try:
                host = hostname(match[1].decode("ascii"))
            except ValueError:
                client.write(b"HTTP/1.1 403 Expected a DNS hostname\r\n\r\n")
                return
            if not any(host == p or (p.startswith("*.") and host.endswith(p[1:])) for p in self.patterns):
                with self.lock:
                    if len(self.denied) < 10:
                        self.denied.add(host)
                client.write(b"HTTP/1.1 403 Destination not in fhs allowed_domains\r\n\r\n")
                return
            try:
                remote, upstream = await asyncio.wait_for(connect_public(host), 20)
            except PermissionError:
                client.write(b"HTTP/1.1 403 Non-public destination\r\n\r\n")
                return
            except OSError:
                client.write(b"HTTP/1.1 502 Cannot reach destination\r\n\r\n")
                return
            client.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            async with asyncio.TaskGroup() as group:
                group.create_task(relay(reader, upstream))
                group.create_task(relay(remote, client))
        except* (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            if upstream:
                upstream.close()
            client.close()

    def env(self):
        url = f"http://fhs:{self.secret}@127.0.0.1:{self.port}"
        # Node compares the bracketed URL hostname, curl accepts the bare address.
        local = "localhost,127.0.0.1,::1,[::1]"
        return dict(http_proxy=url, https_proxy=url, HTTP_PROXY=url, HTTPS_PROXY=url,
                    no_proxy=local, NO_PROXY=local, NODE_USE_ENV_PROXY="1")


@contextmanager
def forwarding(patterns, denied_ports):
    proxy = Proxy(patterns)
    ready = Future()

    async def serve():
        stop = asyncio.Event()
        clients = set()

        async def handle(reader, writer):
            if stop.is_set():
                writer.close()
                return
            task = asyncio.current_task()
            clients.add(task)
            try:
                await proxy.handle(reader, writer)
            finally:
                clients.discard(task)

        for _ in range(16):
            server = await asyncio.start_server(handle, "127.0.0.1", 0, limit=16384)
            async with server:
                proxy.port = server.sockets[0].getsockname()[1]
                if proxy.port in denied_ports:
                    continue
                ready.set_result((asyncio.get_running_loop(), stop))
                await stop.wait()
                server.close()
                for task in clients:
                    task.cancel()
                return
        raise OSError("no available fhs proxy port")

    def run():
        try:
            asyncio.run(serve())
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                raise

    thread = threading.Thread(target=run, name="fhs-connect", daemon=True)
    thread.start()
    loop, stop = ready.result()
    try:
        yield proxy
    finally:
        with suppress(RuntimeError):  # The serving loop may have already closed.
            loop.call_soon_threadsafe(stop.set)
        if threading.current_thread() is not thread:
            thread.join(timeout=1)


def session_proxy(agent, binding):
    """FreeHand 0.1.4 creates a new Agent on open/resume. Keep credentials in memory."""
    if mode(binding["network"]) != "allowlist":
        return None
    proxy = getattr(agent, "_fhs_proxy", None)
    if proxy is None:
        # The caller serializes first use. Closing/replacing the agent or exiting
        # the harness releases the listener and cancels its active tunnels.
        with ExitStack() as stack:
            proxy = stack.enter_context(forwarding(binding["allowed_domains"], binding["deny_localhost_ports"]))
            weakref.finalize(agent, stack.pop_all().close)
        agent._fhs_proxy = proxy
    return proxy
