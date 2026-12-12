"""Compile the host-approved session permissions into a macOS Seatbelt profile."""
import json
import os
from pathlib import Path
import tomllib

import network

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home()
STATE = HOME / ".local/state/fhs"
SOURCE_CONFIG = ROOT / "config.toml"
CONFIG = HOME / ".config/fhs/config.toml"
FLAGS = {"git_write", "loopback", "listen"}
PATHS = {"allow_read", "allow_write", "deny_read", "deny_write"}


def full(value):
    return Path(value).expanduser().resolve()


def settings():
    path = CONFIG if CONFIG.exists() or CONFIG.is_symlink() else SOURCE_CONFIG
    data = tomllib.loads(path.read_text())

    def check(table, keys):
        if not isinstance(table, dict) or table.keys() - keys:
            raise ValueError(f"invalid fhs table (accepted keys: {sorted(keys)})")
        for key, value in table.items():
            if key in FLAGS and type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")
            if key == "allowed_domains":
                network.domains(value)
            if key == "deny_localhost_ports" and not (isinstance(value, list) and all(
                    type(port) is int and 1 <= port <= 65535 for port in value)):
                raise ValueError("deny_localhost_ports requires TCP/UDP port numbers")
            if key in PATHS and not (isinstance(value, list) and all(
                    isinstance(p, str) and p and (Path(p).expanduser().is_absolute() or
                    (key.startswith('deny_') and '/' not in p)) for p in value)):
                raise ValueError(f"{key} requires absolute paths, ~/ paths, or deny names")
    if not isinstance(data.get("projects", {}), dict):
        raise ValueError("projects must be a TOML table")
    check(data, {"defaults", "filesystem", "projects", "network", "web"})
    web = data.get("web", {})
    check(web, {"browser", "app_browser"})
    for key, value in web.items():
        if (not isinstance(value, str) or not value.strip() or value in (".", "..")
                or "/" in value or not value.isprintable()):
            raise ValueError(f"web.{key} requires a macOS application name")
    check(data.get("network", {}), {"allowed_domains"})
    check(data.get("defaults", {}), FLAGS | {"network", "deny_localhost_ports"})
    network.mode(data.get("defaults", {}).get("network", False))
    check(data.get("filesystem", {}), PATHS)
    for name, project in data.get("projects", {}).items():
        if not Path(name).expanduser().is_absolute():
            raise ValueError("project path must be absolute")
        check(project, FLAGS | PATHS | {"network", "allowed_domains", "deny_localhost_ports"})
        network.mode(project.get("network", False))
    return data


def git_layout(cwd):
    """Accept standard checkouts and linked worktrees with reciprocal Git metadata."""
    for base in (cwd, *cwd.parents):
        marker = base / ".git"
        if marker.is_symlink():
            raise ValueError(f"unsupported symlink: {marker}")
        if marker.is_dir():
            return base, marker, marker
        if marker.is_file():
            prefix, sep, name = marker.read_text().strip().partition(": ")
            if prefix != "gitdir" or not sep:
                raise ValueError(f"invalid {marker}")
            admin = (base / name).resolve(strict=True)
            common = (admin / (admin / "commondir").read_text().strip()).resolve(strict=True)
            if (common.name != ".git" or admin.parent != common / "worktrees"
                    or (admin / (admin / "gitdir").read_text().strip()).resolve() != marker):
                raise ValueError(f"unverified linked worktree: {base}")
            return base, admin, common
    return cwd, None, None


def bind(cwd, config, extra):
    cwd = full(cwd)
    base, admin, common = git_layout(cwd)
    if base in (Path("/"), HOME.resolve()):
        raise ValueError(f"select a project directory below {base}")
    projects = {full(k): v for k, v in config.get("projects", {}).items()}
    project = projects.get(cwd, projects.get(base, projects.get(common.parent if common else base, {})))
    flags = {key: project.get(key, config.get("defaults", {}).get(key, key in ("loopback", "listen"))) for key in FLAGS}
    net = project.get("network", config.get("defaults", {}).get("network", False))
    if extra.get("network") == "none" or (str(cwd) == extra["origin"] and extra.get("network") is not None):
        net = extra["network"]
    allowed = network.domains([*config.get("network", {}).get("allowed_domains", []), *project.get("allowed_domains", [])])
    paths = {}
    for key in PATHS:
        values = [*config.get("filesystem", {}).get(key, []), *project.get(key, [])]
        entries = []
        for value in values:
            path = Path(value).expanduser()
            if key == "allow_read" and path.is_absolute():
                entries.append(str(path))
            entries.append(str(full(path)) if path.is_absolute() else value)
        paths[key] = list(dict.fromkeys(entries))
    # Options on a web launch apply only to sessions for the directory it was launched from.
    if str(cwd) == extra["origin"]:
        flags.update({key: True for key in FLAGS if extra.get(key)})
        if extra.get("listen"):
            flags["loopback"] = True
        for key in ("allow_read", "allow_write"):
            paths[key].extend(extra[key])
    ports = sorted(set(config.get("defaults", {}).get("deny_localhost_ports", [])) |
                   set(project.get("deny_localhost_ports", [])))
    return dict(cwd=str(cwd), root=str(base), deny_localhost_ports=ports, admin=str(admin or ""), common=str(common or ""),
                network=network.mode(net), allowed_domains=allowed, **flags, **paths)


def quote(value):
    value = str(value)
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("control character in sandbox path")
    return json.dumps(value, ensure_ascii=False)


def profile(binding, session, scratch, proxy_port=None):
    rules = ['(version 1)', '(deny default)', '(import "system.sb")',
             '(allow mach-bootstrap)', '(allow process-fork process-exec*)',
             '(allow signal (target same-sandbox))', '(allow sysctl-read)',
             '(deny sysctl-read (sysctl-name-prefix "kern.procargs"))',
             '(allow file-read-metadata (literal "/"))',
             '(allow file-read* file-write-data (literal "/dev/null") (literal "/dev/zero"))',
             '(allow file-read* (literal "/dev/random") (literal "/dev/urandom"))']
    ancestors = set()
    protected = set()

    def rule(action, ops, path, *, exact=False):
        p = Path(path)
        kind = "literal" if exact else "subpath"
        rules.append(f"({action} {ops} ({kind} {quote(p)}))")
        ancestors.update(p.parents)
        if action == "deny":
            protected.update([p, *p.parents])

    read = "file-read* file-map-executable"
    write = read + " file-write*"
    # System binaries and libraries, plus Homebrew's immutable tool files.
    for p in ("/System/Library", "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec",
              "/usr/share", "/Library/Developer/CommandLineTools", "/private/var/db/timezone",
              "/private/etc/localtime", "/private/etc/ssl/openssl.cnf", "/private/etc/ssl/cert.pem",
              "/opt/homebrew/etc/ca-certificates/cert.pem", "/opt/homebrew/bin", "/opt/homebrew/opt", "/opt/homebrew/Cellar"):
        rule("allow", read, p)
    for p in binding["allow_read"]:
        rule("allow", read, p)
    root = binding.get("root", binding["cwd"])
    for p in [root, *binding["allow_write"]]:
        rule("allow", write, p)
    if network.mode(binding["network"]) == "full":
        rules.extend(['(allow network-outbound (remote tcp) (remote udp))',
                      '(allow network-outbound (literal "/private/var/run/mDNSResponder"))',
                      '(allow mach-lookup (global-name "com.apple.SystemConfiguration.DNSConfiguration")'
                      ' (global-name "com.apple.mDNSResponder"))'])
        rule("allow", read, "/private/etc/resolv.conf")
        rule("allow", read, "/private/var/run/resolv.conf")
    # Seatbelt accepts only "*" or "localhost"; it cannot enforce a loopback-only listener.
    if binding.get("listen") and binding.get("loopback"):
        rules.append('(allow network-bind network-inbound (local ip "localhost:*"))')
    if binding.get("loopback"):
        rules.append('(allow network-outbound (remote ip "localhost:*"))')
        for directory in (root, scratch / "tmp"):
            rules.append(f'(allow network-bind network-inbound network-outbound (subpath {quote(directory)}))')
        rule("allow", read, "/private/etc/hosts")
    elif "loopback" in binding:
        rules.append('(deny network-outbound (remote ip "localhost:*"))')
    if proxy_port is not None and network.mode(binding["network"]) == "allowlist":
        rules.append(f'(allow network-outbound (remote tcp "localhost:{int(proxy_port)}"))')
    for port in binding.get("deny_localhost_ports", []):
        rules.extend([f'(deny network-outbound (remote ip "localhost:{port}"))',
                      f'(deny network-bind network-inbound (local ip "localhost:{port}"))'])
    personal = full(os.environ.get("FREEHAND_HOME") or HOME / ".freehand")
    managed = STATE.resolve() / "freehand"
    for p in {STATE.resolve(), personal, (HOME / ".freehand").resolve()}:
        rule("deny", "file-read* file-map-executable file-write*", p)
    legacy_state = HOME / ".local/state/fns"
    if legacy_state.is_symlink() and legacy_state.resolve() == STATE.resolve():
        rule("deny", "file-write*", legacy_state, exact=True)
    # Reopen only this conversation's managed checkout, before Git protections.
    work = Path(root)
    if (work == managed / "workspaces" / session.name or
            (binding["admin"] and work.is_relative_to(managed / "worktrees")) or
            (work.parent == personal / "workspaces" and
             (work.name == session.name or scratch == STATE.resolve() / "scratch" / work.name))):
        rule("allow", write, work)
    for p in {binding["admin"], binding["common"]} - {""}:
        rule("allow", read, p)
    # Protect nested repositories and worktree pointers even under an extra writable root.
    rules.append('(deny file-write* (regex #"/[.]git(/|$)"))')
    if binding["git_write"] and binding["common"]:
        common, admin = Path(binding["common"]), Path(binding["admin"])
        # Retain the original grant for records written before repository-root support.
        if "root" in binding:
            rule("allow", write, admin)
            if admin == common:
                for name in ("worktrees", "modules"):
                    rule("deny", "file-write*", common / name)
            for name in ("hooks", "info", "gitdir", "commondir"):
                rule("deny", "file-write*", admin / name)
            rules.append(f'(deny file-write* (regex (string-append "^" (regex-quote {quote(admin)}) "/config[^/]*(/|$)")))')
            for name in ("packed-refs", "packed-refs.lock", "packed-refs.new", "reftable"):
                rule("allow", write, common / name)
        # Shared branch data plus this checkout's index and HEAD.
        for p in (common / "objects", common / "refs", common / "logs/refs",
                  admin / "logs/HEAD", admin / "index", admin / "HEAD", admin / "COMMIT_EDITMSG",
                  admin / "index.lock", admin / "HEAD.lock"):
            rule("allow", write, p)
        rule("deny", "file-write*", common / "objects/info")
    # Pre-allowlist permission records include a grant for uv's host-cache locks.
    for base in (HOME / ".cache/uv", HOME / "Library/Caches/uv"):
        if str(base.resolve()) in binding["allow_read"] and "root" in binding and "allowed_domains" not in binding:
            pattern = (f'(string-append "^" (regex-quote {quote(base.resolve())}) '
                       '"/(sdists-v[0-9]+/[.]git(ignore)?|.*[.]lock)$")')
            rules.append(f'(allow file-write-data file-write-create (regex {pattern}))')
    launcher = HOME / ".local/bin/fhs"
    apps = {HOME / "Applications/FreeHandSandbox.app", Path("/Applications/FreeHandSandbox.app")}
    if ROOT.name == "Resources" and ROOT.parent.name == "Contents" and ROOT.parent.parent.suffix == ".app":
        apps.add(ROOT.parent.parent)
    app_paths = {p for app in apps for p in (app, app.resolve(), app.parent / ".FreeHandSandbox-install")}
    for p in (ROOT / "fhs", ROOT / "bin", ROOT / "macos", ROOT / "adapters", ROOT / "Makefile", ROOT / ".work/macos",
              HOME / "Library/Application Support/Agent Baton/adapters",
              SOURCE_CONFIG, CONFIG, CONFIG.resolve(), launcher, launcher.resolve(),
              Path(os.sys.executable).parent.parent, *sorted(app_paths)):
        rule("deny", "file-write*", p)
    if cache := binding.get("package_cache"):
        cache = Path(cache)
        for name in ("uv", "go-mod", "npm"):
            rule("allow", write, cache / name)
            protected.add(cache / name)
        # Share Cargo dependencies and locks, not credentials, executables or tool configuration.
        cargo = cache / "cargo"
        rule("allow", "file-read-metadata", cargo, exact=True)
        for name in ("registry", "git", ".package-cache", ".package-cache-mutate",
                     ".global-cache", ".global-cache-journal", ".global-cache-shm", ".global-cache-wal"):
            rule("allow", write, cargo / name)
    rule("allow", write, scratch)
    rule("allow", "file-read*", session / "log/outputs")
    # In-place edits only. Replacement, linking, renaming and unlinking remain denied.
    rule("allow", "file-read* file-write-data", session / "transcript.json", exact=True)
    for key, ops in (("deny_read", "file-read* file-map-executable file-write*"), ("deny_write", "file-write*")):
        for p in binding[key]:
            if p.startswith("/"):
                rule("deny", ops, p)
            else:
                # A linked checkout can itself live beneath ~/.codex/worktrees.
                for directory in {root, *binding["allow_write"], *binding["allow_read"]}:
                    prefix = quote(directory.rstrip("/"))
                    pattern = (f'(string-append "^" (regex-quote {prefix}) "/(.*/)?" '
                               f'(regex-quote {quote(p)}) "(/|$)")')
                    rules.append(f'(deny {ops} (regex {pattern}))')
    rules.append('(deny file-read* file-map-executable file-write* (regex #"/[.]env([.][^/]*)?(/|$)"))')
    for p in sorted(ancestors):
        rules.append(f"(allow file-read-metadata (literal {quote(p)}))")
    for p in sorted(protected | {Path(root), Path(binding["cwd"]), scratch, session / "transcript.json"}):
        rules.append(f"(deny file-write-unlink (literal {quote(p)}))")
    # Keep hard links from substituting another inode for an approved file.
    rules.append('(deny file-link)')
    return "\n".join(rules) + "\n"
