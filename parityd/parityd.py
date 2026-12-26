#!/usr/bin/env python3
"""parityd: starts per-player Fabric compare servers from a copy of the Pumpkin SMP world.

Loopback-only JSON API, authenticated with a bearer token. Used by the Parity Pumpkin plugin
(start, invite, join, kick, stop) and by the parity-velocity plugin (server list, halt).
Each compare server is a transient systemd unit; when it stops for any reason its copy is
deleted and its slot freed.
"""
import hmac
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import convert  # noqa: E402

LISTEN = ("127.0.0.1", 8795)
SLOTS = 6
COOLDOWN_SECS = 10 * 60
HARD_STOP_SECS = 46 * 60
JAVA_PORT_BASE = 25600
VOICE_PORT_BASE = 24460
SMP_WORLD = "/var/lib/pumpkin/server/world"
CACHE_WORLD = "/var/lib/parity/cache/world"
TEMPLATE = "/opt/parity/template"
SLOT_ROOT = "/var/lib/parity/slots"
TOKEN = os.environ["PARITY_TOKEN"]
FORWARDING_SECRET = open("/etc/parity/forwarding.secret").read().strip()

lock = threading.Lock()
sync_lock = threading.Lock()  # one world conversion at a time
servers = {}  # owner uuid -> server dict
cooldown = {}  # owner uuid -> last start time
selected = {}  # player uuid -> owner uuid they chose with /compare join
notices = []  # invite notices for the SMP plugin to deliver: {player, owner, owner_name}


def norm(value):
    return str(uuid.UUID(str(value)))


def unit(slot):
    return f"parity-slot-{slot}"


def log(message):
    print(message, flush=True)


def free_slot():
    used = {s["slot"] for s in servers.values()}
    return next((n for n in range(1, SLOTS + 1) if n not in used), None)


def server_view(s):
    return {
        "owner": s["owner"], "owner_name": s["owner_name"], "slot": s["slot"],
        "port": JAVA_PORT_BASE + s["slot"], "state": s["state"], "created_at": s["created_at"],
        "allowed": sorted(s["allowed"]), "names": s["names"],
    }


def write_properties(path, values):
    with open(path, "w") as f:
        for k, v in values.items():
            f.write(f"{k}={v}\n")


def prepare(s):
    slot = s["slot"]
    root = f"{SLOT_ROOT}/{slot}"
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(f"{root}/config/voicechat")
    for name in ("fabric-server-launch.jar", "libraries", "versions", "mods"):
        os.symlink(f"{TEMPLATE}/{name}", f"{root}/{name}")
    subprocess.run(["cp", "-a", "--reflink=auto", f"{TEMPLATE}/.fabric", f"{root}/.fabric"], check=True)
    # Bring the vanilla-readable cache up to date with the SMP, then copy it. The cache skips
    # player advancements (Pumpkin's format differs; the Parity mod blocks them) and session.lock.
    with sync_lock:
        stats = convert.sync(SMP_WORLD, CACHE_WORLD)
        log(f"slot {slot}: world synced {json.dumps(stats)}")
        subprocess.run(["cp", "-a", "--reflink=auto", CACHE_WORLD, f"{root}/world"], check=True)
    write_properties(f"{root}/eula.txt", {"eula": "true"})
    write_properties(f"{root}/server.properties", {
        "server-ip": "127.0.0.1",
        "server-port": JAVA_PORT_BASE + slot,
        "online-mode": "false",
        "enforce-secure-profile": "false",
        "level-name": "world",
        "difficulty": "hard",
        "gamemode": "survival",
        "view-distance": 16,
        "simulation-distance": 12,
        "op-permission-level": 2,
        "function-permission-level": 2,
        "white-list": "false",
        "enable-rcon": "false",
        "enable-query": "false",
        "accepts-transfers": "false",
        "max-players": 20,
        "motd": f"Parity compare server for {s['owner_name']}",
    })
    with open(f"{root}/config/FabricProxy-Lite.toml", "w") as f:
        f.write('hackOnlineMode = true\nhackEarlySend = false\nhackMessageChain = true\n'
                'disconnectMessage = "This server is only reachable through Parity."\n'
                f'secret = "{FORWARDING_SECRET}"\n')
    write_properties(f"{root}/config/voicechat/voicechat-server.properties", {
        "port": VOICE_PORT_BASE + slot,
        "bind_address": "127.0.0.1",
        "voice_host": "",
        "allow_pings": "true",
    })
    subprocess.run(["chown", "-R", "-h", "parity:parity", root], check=True)
    return root


def start(s):
    try:
        root = prepare(s)
        with lock:
            if s.get("cancel") or servers.get(s["owner"]) is not s:
                s["state"] = "failed"  # stopped during the copy; the monitor deletes it
                return
        subprocess.run([
            "systemd-run", f"--unit={unit(s['slot'])}", "--collect", "--quiet",
            "--property=User=parity", "--property=Group=parity",
            f"--property=WorkingDirectory={root}",
            "--property=MemoryMax=4G", "--property=CPUWeight=50",
            f"--property=RuntimeMaxSec={HARD_STOP_SECS}",
            "--property=TimeoutStopSec=30", "--property=KillMode=mixed",
            "/usr/bin/java", "-Xms1G", "-Xmx3G", "-jar", "fabric-server-launch.jar", "--nogui",
        ], check=True)
        with lock:
            if servers.get(s["owner"]) is s:
                s["state"] = "booting"
        log(f"slot {s['slot']}: started for {s['owner_name']}")
    except Exception as exc:  # noqa: BLE001 - report and clean up any failure
        log(f"slot {s['slot']}: failed to start: {exc}")
        with lock:
            if servers.get(s["owner"]) is s:
                s["state"] = "failed"


def unit_active(slot):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit(slot)]).returncode == 0


def port_open(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def cleanup(s):
    subprocess.run(["systemctl", "stop", unit(s["slot"])], capture_output=True)
    shutil.rmtree(f"{SLOT_ROOT}/{s['slot']}", ignore_errors=True)
    log(f"slot {s['slot']}: deleted ({s['owner_name']})")


def monitor():
    while True:
        time.sleep(2)
        with lock:
            current = list(servers.values())
        for s in current:
            if s["state"] in ("copying",):
                continue
            if s["state"] == "booting" and port_open(JAVA_PORT_BASE + s["slot"]):
                with lock:
                    s["state"] = "ready"
                log(f"slot {s['slot']}: ready")
            if s["state"] == "failed" or (s["state"] in ("booting", "ready", "closing") and not unit_active(s["slot"])):
                cleanup(s)
                with lock:
                    if servers.get(s["owner"]) is s:
                        del servers[s["owner"]]
                    for player, owner in list(selected.items()):
                        if owner == s["owner"]:
                            del selected[player]


def warm_cache():
    with sync_lock:
        log(f"cache warmed {json.dumps(convert.sync(SMP_WORLD, CACHE_WORLD))}")


def startup_cleanup():
    os.makedirs(SLOT_ROOT, exist_ok=True)
    for slot in range(1, SLOTS + 1):
        subprocess.run(["systemctl", "stop", unit(slot)], capture_output=True)
    for entry in os.listdir(SLOT_ROOT):
        shutil.rmtree(f"{SLOT_ROOT}/{entry}", ignore_errors=True)


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.body = status, {"error": message, **extra}


def api_compare(body):
    owner, name = norm(body["owner"]), str(body["name"])
    with lock:
        s = servers.get(owner)
        if s:
            selected[owner] = owner
            return {"created": False, **server_view(s)}
        wait = COOLDOWN_SECS - (time.time() - cooldown.get(owner, 0))
        if wait > 0:
            raise ApiError(429, "cooldown", retry_after=int(wait) + 1)
        slot = free_slot()
        if slot is None:
            raise ApiError(503, "full")
        s = {"owner": owner, "owner_name": name, "slot": slot, "state": "copying",
             "created_at": time.time(), "allowed": {owner}, "names": {owner: name}}
        servers[owner] = s
        cooldown[owner] = time.time()
        selected[owner] = owner
    threading.Thread(target=start, args=(s,), daemon=True).start()
    return {"created": True, **server_view(s)}


def api_check(body):
    """Tells the plugin whether /compare would create a server, so it only saves the SMP then."""
    owner = norm(body["owner"])
    with lock:
        if owner in servers:
            return {"result": "existing"}
        wait = COOLDOWN_SECS - (time.time() - cooldown.get(owner, 0))
        if wait > 0:
            return {"result": "cooldown", "retry_after": int(wait) + 1}
        if free_slot() is None:
            return {"result": "full"}
        return {"result": "ok"}


def owned(owner):
    s = servers.get(norm(owner))
    if not s:
        raise ApiError(404, "no_server")
    return s


def api_invite(body):
    with lock:
        s = owned(body["owner"])
        player = norm(body["player"])
        s["allowed"].add(player)
        s["names"][player] = str(body["name"])
        notices.append({"player": player, "owner": s["owner"], "owner_name": s["owner_name"]})
        del notices[:-200]
        return server_view(s)


def api_join(body):
    with lock:
        s = owned(body["owner"])
        player = norm(body["player"])
        if player not in s["allowed"]:
            raise ApiError(403, "not_invited")
        selected[player] = s["owner"]
        return server_view(s)


def api_kick(body):
    with lock:
        s = owned(body["owner"])
        player = norm(body["player"])
        if player == s["owner"]:
            raise ApiError(400, "cannot_kick_owner")
        s["allowed"].discard(player)
        if selected.get(player) == s["owner"]:
            del selected[player]
        return server_view(s)


def api_stop(body):
    with lock:
        s = owned(body["owner"])
        if s["state"] == "copying":
            s["cancel"] = True  # the start thread gives up after the copy
        elif s["state"] == "booting":
            s["state"] = "failed"  # nobody can be on it yet; the monitor deletes it
        elif s["state"] == "ready":
            s["state"] = "closing"  # Velocity sends players back, then calls /halt
        return server_view(s)


def api_halt(body):
    with lock:
        s = owned(body["owner"])
        s["state"] = "closing"
    subprocess.run(["systemctl", "stop", "--no-block", unit(s["slot"])], capture_output=True)
    return {"ok": True}


def api_servers(_body):
    with lock:
        return {"servers": [server_view(s) for s in servers.values()], "selected": dict(selected)}


def api_status(body):
    with lock:
        s = servers.get(norm(body["owner"]))
        return server_view(s) if s else {"state": "none"}


def api_invites(body):
    player = norm(body["player"])
    with lock:
        return {"owners": [{"owner": s["owner"], "name": s["owner_name"]}
                           for s in servers.values() if player in s["allowed"] and s["owner"] != player]}


def api_notices(_body):
    with lock:
        taken = notices[:]
        notices.clear()
        return {"notices": taken}


ROUTES = {
    "/compare": api_compare, "/invite": api_invite, "/join": api_join, "/kick": api_kick,
    "/stop": api_stop, "/halt": api_halt, "/servers": api_servers, "/status": api_status,
    "/invites": api_invites, "/notices": api_notices, "/check": api_check,
}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        handler = ROUTES.get(self.path)
        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth, f"Bearer {TOKEN}"):
            return self.reply(401, {"error": "unauthorized"})
        if not handler:
            return self.reply(404, {"error": "not_found"})
        try:
            body = json.loads(self.read_body() or b"{}")
            self.reply(200, handler(body))
        except ApiError as err:
            self.reply(err.status, err.body)
        except (KeyError, ValueError, TypeError) as err:
            log(f"bad request {self.path}: {type(err).__name__}: {err}; headers={dict((k.lower(), v) for k, v in self.headers.items() if k.lower() != 'authorization')}")
            self.reply(400, {"error": "bad_request", "detail": str(err)})

    def read_body(self):
        """Reads a Content-Length or chunked request body (the WASI HTTP client streams chunked)."""
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            data = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass  # trailers
                    return data
                data += self.rfile.read(size)
                self.rfile.readline()  # CRLF after each chunk
                if len(data) > 65536:
                    raise ValueError("body too large")
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    startup_cleanup()
    threading.Thread(target=monitor, daemon=True).start()
    threading.Thread(target=warm_cache, daemon=True).start()
    log(f"parityd listening on {LISTEN[0]}:{LISTEN[1]}")
    ThreadingHTTPServer(LISTEN, Handler).serve_forever()
