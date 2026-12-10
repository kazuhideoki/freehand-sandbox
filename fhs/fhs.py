"""FreeHand 0.1.4 host entry point. Only model tool processes enter Seatbelt."""
import argparse
import contextlib
import fcntl
import functools
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import FunctionType, SimpleNamespace
from urllib.parse import urlsplit
import webbrowser

sys.path.insert(0, str(Path(__file__).resolve().parent))
import network
import policy

SEATBELT = "/usr/bin/sandbox-exec"


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def launch_args(argv):
    parser = argparse.ArgumentParser(prog="fhs", add_help=False, allow_abbrev=False)
    parser.add_argument("--allow", dest="allow_write", action="append", default=[], metavar="DIR", help="追加で読み書きできるディレクトリ")
    parser.add_argument("--allow-read", action="append", default=[], metavar="DIR", help="追加で読めるディレクトリ")
    parser.add_argument("--git-write", action="store_true", help="Git のブランチ操作・コミット・履歴更新を許可")
    parser.add_argument("--listen", action="store_true", help="TCP/UDP 待受を許可（公開範囲はアプリの bind 設定による）")
    net = parser.add_mutually_exclusive_group()
    net.add_argument("--net", dest="network", action="store_const", const="full", help="外部への直接通信を許可")
    net.add_argument("--offline", dest="network", action="store_const", const="none", help="外部への直接通信と fhs プロキシを停止")
    parser.add_argument("--dry-run-profile", action="store_true", help="Seatbelt のルールを表示")
    parser.add_argument("--fhs-help", action="store_true")
    # Consume only a leading block. Leave prompts and all FreeHand arguments intact.
    i = 0
    while i < len(argv) and argv[i].split("=", 1)[0] in parser._option_string_actions:
        name = argv[i]
        i += 1
        if name in ("--allow", "--allow-read"):
            i += 1
    opts = vars(parser.parse_args(argv[:i]))
    if opts.pop("fhs_help") or argv == ["--help"]:
        parser.print_help()
        print("\nfhs [options] [FreeHand arguments]   |   fhs [options] web [--background]")
        if argv != ["--help"]:
            raise SystemExit(0)
    for key in ("allow_read", "allow_write"):
        paths = [Path(p).expanduser().absolute() for p in opts[key]]
        values = [str(p.resolve()) for p in paths]
        if key == "allow_read":
            values.extend(str(p) for p in paths)
        opts[key] = list(dict.fromkeys(values))
        for path in opts[key]:
            if not Path(path).is_dir():
                parser.error(f"directory does not exist: {path}")
    opts["origin"] = str(Path.cwd().resolve())
    return opts, argv[i:]


def child_env(binding, session, scratch):
    env = {"HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp"),
           "XDG_CACHE_HOME": str(scratch / "cache"), "FREEHAND_SESSION": str(session),
           "GIT_CONFIG_NOSYSTEM": "1", "LANG": "en_US.UTF-8", "SHELL": "/bin/bash", "GIT_OPTIONAL_LOCKS": "0",
           "PATH": "/opt/homebrew/bin:/Library/Developer/CommandLineTools/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin"}
    tool_dirs = [p for p in binding["allow_read"] if Path(p).name == "bin"]
    if tool_dirs:
        env["PATH"] += ":" + ":".join(tool_dirs)
    rustup = Path.home() / ".rustup"
    if str(rustup.resolve()) in binding["allow_read"]:
        env["RUSTUP_HOME"] = str(rustup)
        env["RUSTUP_AUTO_INSTALL"] = "0"
    uv_python = Path.home() / ".local/share/uv/python"
    if str(uv_python.resolve()) in binding["allow_read"]:
        env["UV_PYTHON_INSTALL_DIR"] = str(uv_python)
    if "root" in binding:
        home = Path.home()
        env.update(HOME=str(home), HISTFILE="/dev/null", XDG_STATE_HOME=str(scratch / "state"),
                   UV_LINK_MODE="copy", GOCACHE=str(scratch / "cache/go-build"),
                   npm_config_logs_dir=str(scratch / "cache/npm-logs"))
        sdk = Path("/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk")
        if sdk.is_dir():
            env["SDKROOT"] = str(sdk)
            env["DEVELOPER_DIR"] = str(sdk.parents[1])
        # XDG_CACHE_HOME is private. Select the existing user cache explicitly for uv.
        for cache in (home / ".cache/uv", home / "Library/Caches/uv"):
            if str(cache.resolve()) in binding["allow_read"] and cache.is_dir():
                env["UV_CACHE_DIR"] = str(cache)
                break
        if str((home / ".npm/_cacache").resolve()) in binding["allow_read"]:
            env["npm_config_cache"] = str(home / ".npm")
        if binding.get("package_cache") or network.mode(binding["network"]) == "full":
            cache = Path(binding.get("package_cache", scratch / "cache"))
            env.update(UV_CACHE_DIR=str(cache / "uv"), CARGO_HOME=str(cache / "cargo"),
                       GOMODCACHE=str(cache / "go-mod"), npm_config_cache=str(cache / "npm"))
        if binding.get("package_cache"):
            env["GOPATH"] = str(scratch / "go")
            if network.mode(binding["network"]) == "none":
                env.update(UV_OFFLINE="1", CARGO_NET_OFFLINE="true", npm_config_offline="true", GOPROXY="off")
        if str((home / ".local/share/mise/shims").resolve()) in binding["allow_read"]:
            env["PATH"] = str(home / ".local/share/mise/shims") + ":" + env["PATH"]
    gitconfig = str((Path.home() / ".gitconfig").resolve())
    if gitconfig in binding["allow_read"]:
        env["GIT_CONFIG_GLOBAL"] = gitconfig
    return env


def scoped_function(fn, **changes):
    # A private globals mapping changes only this upstream call site. Simultaneous
    # web terminals, hooks and sessions retain their own subprocess/environment.
    return FunctionType(fn.__code__, {**fn.__globals__, **changes}, fn.__name__,
                        fn.__defaults__, fn.__closure__)


def directory_link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except FileExistsError:
        if not link.is_symlink() or link.resolve() != target.resolve():
            raise ValueError(f"unexpected fhs directory link: {link}")


def configure_home():
    from freehand import session
    from freehand.runtime import auth, copilot

    personal = auth.home().resolve()
    managed = private_dir(policy.STATE.resolve() / "freehand")
    if personal == managed:
        raise ValueError("FREEHAND_HOME must refer to the personal FreeHand home")
    # All upstream management paths use this root. Keep the human terminal's
    # environment intact so an ordinary freehand invocation still opens its own data.
    personal_auth = SimpleNamespace(home=lambda: personal)
    copilot.auth = personal_auth
    auth.Store.__init__ = scoped_function(auth.Store.__init__, home=personal_auth.home)
    session.settings_path = lambda: personal / "config.json"
    session._settings_lock = contextlib.contextmanager(
        scoped_function(session._settings_lock.__wrapped__, auth=personal_auth))
    session.user_file = scoped_function(session.user_file, auth=personal_auth)
    for name in ("skills", "commands"):
        directory_link(managed / name, private_dir(personal / name))
    # Keep old conversation paths valid, including absolute paths in transcripts.
    legacy = policy.STATE.resolve() / "conversations"
    if legacy.is_dir():
        directory_link(managed / "sessions", legacy)
    auth.home = lambda: managed
    return managed


def relocated_binding(binding):
    """Translate saved absolute paths through the migration link, without following child symlinks."""
    old = policy.HOME / ".local/state/fns"
    state = policy.STATE.resolve()
    if not old.is_symlink() or old.resolve() != state:
        return binding

    def relocate(value):
        path = Path(value)
        if path.is_relative_to(old):
            return str(state / path.relative_to(old))
        return value

    binding = binding.copy()
    for key in ("cwd", "root", "common", "admin", "package_cache"):
        if binding.get(key):
            binding[key] = relocate(binding[key])
    for key in policy.PATHS:
        binding[key] = [relocate(value) for value in binding[key]]
    return binding


def integrate(config, extra, original_options):
    from freehand import __version__, daemon, session
    from freehand.runtime.agent import Agent
    if __version__ != "0.1.4":
        raise ValueError(f"unsupported FreeHand {__version__}; this adapter targets 0.1.4")
    managed = configure_home()
    sessions = private_dir(managed / "sessions").resolve()
    state = policy.STATE.resolve()
    session.sessions_dir = lambda: sessions
    upstream_create = session.create
    grant_lock = threading.Lock()
    grant_used = False

    @functools.wraps(upstream_create)
    def create(cwd, **kwargs):
        # No project uses an upstream-generated, session-specific workspace.
        nonlocal grant_used
        with grant_lock:
            options = {**extra, "origin": None} if grant_used else extra
            binding = policy.bind(cwd, config, options) if cwd is not None else None
            d = upstream_create(cwd, **kwargs)
            if binding is None:
                binding = policy.bind(session.info(d)["cwd"], config, options)
            if kwargs.get("web") and binding["cwd"] == extra["origin"]:
                grant_used = True
        cache = private_dir(state / "packages")
        for name in ("uv", "cargo", "go-mod", "npm"):
            private_dir(cache / name)
        binding["package_cache"] = str(cache)
        saved = private_dir(d / ".fhs")
        with (saved / "permissions.json").open("x") as out:
            json.dump(binding, out, ensure_ascii=False)
        scratch = private_dir(saved / "scratch")
        for folder in ("home", "tmp", "cache", "state"):
            private_dir(scratch / folder)
        return d

    session.create = create
    upstream_tool = Agent.tool_bash

    def bash(agent, args, k):
        d = agent.h.resolve()
        if d.parent != sessions or agent.h.is_symlink():
            raise ValueError("session has no fhs permission record")
        folder = d / ".fhs"
        if not folder.exists() and (d / ".fns").is_dir():
            folder = d / ".fns"
        record = folder / "permissions.json"
        scratch = folder / "scratch"
        if not record.exists():
            # FreeHand appends a timestamp on a trash-name collision. The original
            # session ID is kept in host-owned session.json across the restore.
            sid = json.loads((d / "session.json").read_text()).get("id")
            prefix, _, suffix = d.name.rpartition("-")
            if sid != d.name and not (sid == prefix and suffix.isdecimal()):
                raise ValueError("invalid legacy fhs session ID")
            record = state / "sessions" / (sid + ".json")
            scratch = state / "scratch" / sid
        binding = json.loads(record.read_text())
        saved_cwd = binding["cwd"]
        binding = relocated_binding(binding)
        cwd = Path(binding["cwd"])
        workdir = agent.cfg.get("workdir")
        if cwd.resolve(strict=True) != cwd or workdir not in (saved_cwd, str(cwd)):
            raise ValueError("session workdir differs from its saved fhs permission record")
        binding["network"] = network.mode(binding["network"])
        if extra.get("network") == "none":
            binding["network"] = "none"

        def spawn(argv, **kwargs):
            if len(argv) != 3 or argv[:2] != ["/bin/bash", "-lc"] or kwargs["cwd"] != workdir:
                raise ValueError("unsupported FreeHand tool invocation")
            kwargs["cwd"] = str(cwd)
            kwargs["env"] = child_env(binding, d, scratch)
            if proxy:
                kwargs["env"].update(proxy.env())
            return subprocess.Popen([SEATBELT, "-p", sb, "/bin/bash", "--noprofile",
                                     "--norc", "-c", argv[2]], **kwargs)

        proc = SimpleNamespace(Popen=spawn, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT,
                               TimeoutExpired=subprocess.TimeoutExpired)
        run = scoped_function(upstream_tool, subprocess=proc, shutil=SimpleNamespace(which=lambda _: "/bin/bash"))
        with grant_lock:
            proxy = network.session_proxy(agent, binding)
        sb = policy.profile(binding, d, scratch, proxy.port if proxy else None)
        result = run(agent, args, k)
        if proxy and (denied := proxy.take_denied()):
            hosts = ", ".join(denied)
            result += f"\n[fhs] 許可リスト外: {hosts}。必要なら ~/.config/fhs/config.toml の allowed_domains に追加し、新規会話で再実行してください。"
        return result

    Agent.tool_bash = bash

    # FreeHand normally starts "python -m freehand web --daemon", which would
    # lose the adapter. Scope both the rendezvous file and child entry point.
    digest = hashlib.sha256(json.dumps([extra, config], sort_keys=True).encode())
    for source in (Path(__file__), Path(policy.__file__), Path(network.__file__)):
        digest.update(source.read_bytes())
    folder = private_dir(policy.STATE / "web" / digest.hexdigest()[:24])
    daemon.state_path = lambda: folder / "fhs-web.json"

    def start_daemon(argv, **kwargs):
        if argv != [sys.executable, "-m", "freehand", "web", "--daemon"]:
            raise ValueError("unsupported FreeHand daemon invocation")
        # Keep bootstrap output private to fhs as well.
        with (folder / "daemon.log").open("ab") as out:
            kwargs.update(stdout=out, stderr=out)
            return subprocess.Popen([sys.executable, "-IB", str(Path(__file__).resolve()),
                                     *original_options, "web", "--daemon"], **kwargs)

    upstream_ensure = scoped_function(daemon.ensure, auth=SimpleNamespace(home=lambda: folder),
                                      subprocess=SimpleNamespace(
        Popen=start_daemon, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT))

    def ensure(cwd):
        with (folder / "launch.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return upstream_ensure(cwd)
    daemon.ensure = ensure


def open_app(config):
    from freehand import daemon

    name = config.get("app_browser")
    candidates = (directory / (candidate.removesuffix(".app") + ".app")
                  for candidate in ([name] if name else ["Google Chrome", "Brave Browser"])
                  for directory in (Path.home() / "Applications", Path("/Applications")))
    app = next((path for path in candidates if path.is_dir()), None)
    if app is None:
        raise ValueError("install a Chromium browser or set web.app_browser in config.toml")
    url = daemon.ensure(Path.cwd())["url"]
    address = urlsplit(url)
    if address.scheme != "http" or address.hostname not in ("127.0.0.1", "::1", "localhost") or not address.port:
        raise ValueError("expected a local FreeHand web address")
    root = Path.home() / "Library/Application Support/FreeHandSandbox"
    profile = root / ("chrome" if app.stem == "Google Chrome" else "profile-" + app.stem)
    return subprocess.call(["/usr/bin/open", "-n", "-a", str(app), "--args",
                            f"--user-data-dir={profile}", "--no-first-run",
                            "--no-default-browser-check", "--app=" + url])


def main(argv):
    if sys.platform != "darwin" or not os.access(SEATBELT, os.X_OK):
        raise ValueError("fhs requires macOS sandbox-exec")
    os.umask(0o077)
    extra, args = launch_args(argv)
    config = policy.settings()
    if extra.pop("dry_run_profile"):
        binding = policy.bind(Path.cwd(), config, extra)
        state = policy.STATE.resolve()
        binding["package_cache"] = str(state / "packages")
        if binding["network"] == "allowlist":
            print(";; allowlist: a per-session localhost proxy port is granted at runtime")
            print(";; allowed_domains:", ", ".join(binding["allowed_domains"]))
        preview = state / "freehand/sessions/<session>"
        print(policy.profile(binding, preview, preview / ".fhs/scratch"), end="")
        return 0
    if args in (["--version"], ["--help"]) or args == ["web", "--help"]:
        from freehand import cli
        return cli.main(args)
    integrate(config, extra, argv[:len(argv) - len(args)])
    web = config.get("web", {})
    if args == ["web", "--app"]:
        return open_app(web)
    if args[:1] == ["web"] and web.get("browser") and not os.environ.get("BROWSER"):
        controller = webbrowser.GenericBrowser(["/usr/bin/open", "-a", web["browser"], "%s"])
        webbrowser.register("fhs-web", None, controller, preferred=True)
    from freehand import cli
    return cli.main(args)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, OSError, ImportError) as exc:
        sys.exit(f"fhs: {exc}")
