"""Offline integration checks, using the installed FreeHand and macOS Seatbelt."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
import shutil
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

import fhs
from freehand import session, workbench
from freehand.runtime import auth, copilot
from freehand.runtime.agent import Agent


class SandboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home"
        self.repo = self.root / "project"
        self.other = self.root / "other"
        for d in (self.home, self.repo, self.other):
            d.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home),
                                                 "FREEHAND_HOME": str(self.home / ".freehand")}))
        self.state = self.home / ".local/state/fhs"
        self.enterContext(patch.object(fhs.policy, "STATE", self.state))
        self.enterContext(patch.object(fhs.policy, "HOME", self.home))
        self.enterContext(patch.object(fhs.policy, "CONFIG", self.home / "config.toml"))
        self.enterContext(patch.object(session, "create", session.create))
        for obj, key in ((session, "sessions_dir"), (Agent, "tool_bash"), (session, "settings_path"),
                         (session, "user_file"), (session, "_settings_lock"), (auth, "home"),
                         (auth.Store, "__init__"), (copilot, "auth")):
            self.enterContext(patch.object(obj, key, getattr(obj, key)))
        from freehand import daemon
        for key in ("state_path", "ensure"):
            self.enterContext(patch.object(daemon, key, getattr(daemon, key)))
        self.config = fhs.policy.settings()

    def activate(self, cwd, **opts):
        extra = dict(origin=str(cwd), network=None, git_write=False, allow_read=[], allow_write=[])
        extra.update(opts)
        fhs.integrate(self.config, extra, [])

    def agent(self, cwd):
        a = Agent(session.create(cwd, interactive=False))
        a.start()
        a.save_transcript()
        return a

    def command(self, agent, command, success=True):
        output = agent.tool_bash({"command": command}, 1)
        if success:
            self.assertIn("[exit 0,", output)
        else:
            self.assertNotIn("[exit 0,", output)
        return output

    def test_session(self):
        self.activate(self.repo, allow_read=[str(self.other)])
        first, second = self.agent(self.repo), self.agent(self.other)
        (self.other / "fixture").write_text("fixture")
        self.enterContext(patch.dict(os.environ, {"FHS_DUMMY_CREDENTIAL": "test"}))
        self.command(first, 'echo ok > file && cat file && test -z "$FHS_DUMMY_CREDENTIAL"')
        self.command(first, f'cat "{self.other}/fixture"')
        self.command(first, f'touch "{self.other}/write"', False)
        self.command(second, f'cat "{self.repo}/file"', False)
        self.command(first, 'echo tmp > "$TMPDIR/check"')
        self.command(first, 'cat "$FREEHAND_SESSION/transcript.json" > "$TMPDIR/saved" && '
                            'cat "$TMPDIR/saved" > "$FREEHAND_SESSION/transcript.json"')
        self.command(first, 'cat "$FREEHAND_SESSION/config.json"', False)
        self.command(first, 'touch "$FREEHAND_SESSION/new"', False)
        self.command(first, f'ls "{second.h}/log/outputs"', False)
        (self.repo / ".env.local").write_text("dummy")
        self.command(first, "cat .env.local", False)
        (self.repo / ".codex").mkdir()
        self.command(first, "touch .codex/settings", False)
        self.command(first, "echo ok > .codex-other")
        resumed = Agent(first.h)
        resumed.start()
        self.command(resumed, "cat file")
        resumed.cfg["workdir"] = str(self.other)
        with self.assertRaisesRegex(ValueError, "workdir"):
            self.command(resumed, "pwd")

    def test_installation_protection(self):
        self.enterContext(patch.object(fhs.policy, "ROOT", self.repo))
        self.enterContext(patch.object(fhs.policy, "SOURCE_CONFIG", self.repo / "config.toml"))
        files = ("adapters/freehand-sandbox/adapter.py", "adapters/freehand-sandbox/manifest.json",
                 "fhs/fhs.py", "config.toml", "bin/fhs", "Makefile", "macos/main.swift",
                 ".work/macos/FreeHandSandbox.app/Contents/MacOS/FreeHandSandbox")
        for name in files:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        self.activate(self.repo)
        a = self.agent(self.repo)
        self.command(a, "touch allowed")
        for name in files:
            self.command(a, f"echo updated > {name}", False)
            self.assertEqual((self.repo / name).read_text(), "fixture")

    def test_bundle_installation_protection(self):
        contents = self.repo / "FreeHandSandbox.app/Contents"
        binary = "FreeHandSandbox.app/Contents/MacOS/FreeHandSandbox"
        (self.repo / binary).parent.mkdir(parents=True)
        (self.repo / binary).write_text("fixture")
        self.enterContext(patch.object(fhs.policy, "ROOT", contents / "Resources"))
        self.activate(self.repo)
        self.command(self.agent(self.repo), f"echo updated > {binary}", False)
        self.assertEqual((self.repo / binary).read_text(), "fixture")

    def test_worktree(self):
        git = "/opt/homebrew/bin/git"
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        def run(*args):
            subprocess.run([git, "-C", str(self.repo), *args], check=True, env=env, capture_output=True)
        run("init", "-q")
        run("-c", "user.name=fhs", "-c", "user.email=fhs@localhost", "commit", "-qm", "initial", "--allow-empty")
        tree = self.root / ".codex/worktrees/linked"
        tree.parent.mkdir(parents=True)
        run("worktree", "add", "-qb", "feature", str(tree))
        self.config["projects"] = {str(self.repo): {"git_write": False}}
        self.activate(tree)
        a = self.agent(tree)
        self.command(a, "git status --short && git diff && git log -1 --oneline")
        self.command(a, "echo data > change && git add change", False)
        self.config["projects"] = {str(self.repo): {"git_write": True}}
        b = self.agent(tree)
        self.command(b, "git add change && git -c user.name=fhs -c user.email=fhs@localhost commit -qm change")
        self.command(b, f'touch "{self.repo}/.git/hooks/new"', False)
        self.command(a, "git add change", False)

    def test_network(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            self.activate(self.repo, network=True)
            command = f"echo hello > /dev/tcp/127.0.0.1/{port}"
            self.config["projects"] = {str(self.other): {"loopback": False}}
            self.command(self.agent(self.other), command, False)
            self.command(self.agent(self.repo), command)

    def test_network_settings(self):
        config = self.home / "config.toml"
        for raw, expected in [('false', 'none'), ('true', 'full'), ('"none"', 'none'),
                              ('"allowlist"', 'allowlist'), ('"full"', 'full')]:
            config.write_text(f"[defaults]\nnetwork = {raw}\n")
            opts, _ = fhs.launch_args([])
            binding = fhs.policy.bind(self.repo, fhs.policy.settings(), opts)
            self.assertEqual(binding["network"], expected)
            profile = fhs.policy.profile(binding, self.home, self.home / "tmp")
            self.assertEqual("(remote tcp) (remote udp)" in profile, expected == "full")
        for invalid in ('[defaults]\nnetwork = "all"', '[network]\nallowed_domains = ["*"]',
                        '[network]\nallowed_domains = ["127.0.0.1"]'):
            config.write_text(invalid)
            with self.assertRaises(ValueError):
                fhs.policy.settings()

    def test_offline_resume_keeps_saved_grants(self):
        opts, _ = fhs.launch_args(["--offline"])
        fhs.integrate(self.config, opts, ["--offline"])
        for saved_mode in ("allowlist", "full", True):
            with self.subTest(saved_mode=saved_mode):
                d = session.create(self.repo, interactive=False)
                record = d / ".fhs/permissions.json"
                saved = json.loads(record.read_text())
                self.assertEqual(saved["network"], "none")
                saved["network"] = saved_mode
                record.write_text(json.dumps(saved))
                resumed = Agent(d)
                resumed.start()
                with patch.object(fhs.policy, "profile", wraps=fhs.policy.profile) as profile:
                    self.command(resumed, 'test -z "$HTTPS_PROXY" && test "$UV_OFFLINE" = 1')
                self.assertEqual(profile.call_args.args[0]["network"], "none")
                self.assertIsNone(getattr(resumed, "_fhs_proxy", None))
                self.assertEqual(json.loads(record.read_text()), saved)

    def test_simultaneous_web_policies(self):
        self.config["network"] = {"allowed_domains": []}
        self.config["projects"] = {str(self.repo): {"allowed_domains": ["*.example.org"], "loopback": False}}
        self.activate(self.repo)
        agents = []
        for cwd in (self.repo, self.other):
            agent = Agent(session.create(cwd, interactive=False, web=True))
            agent.start()
            agent.save_transcript()
            agents.append(agent)

        # A selected destination reaches the (simulated unavailable) upstream.
        # A denied destination is reported to its own tool call before resolution.
        cmd = "curl -sS -o /dev/null -w '%{http_connect}' https://mirror.example.org"
        with patch.object(fhs.network, "connect_public", side_effect=ConnectionRefusedError) as dial:
            with ThreadPoolExecutor(max_workers=2) as pool:
                accepted, denied = pool.map(lambda a: self.command(a, cmd, False), agents)
            dial.assert_awaited_once_with("mirror.example.org")
        self.assertIn("502", accepted)
        self.assertIn("403", denied)
        self.assertIn("mirror.example.org", denied)
        self.assertIn("config.toml", denied)

        proxy = agents[0]._fhs_proxy
        self.command(agents[0], 'test -n "$HTTPS_PROXY"')
        self.assertIs(agents[0]._fhs_proxy, proxy)
        self.assertIsNot(agents[1]._fhs_proxy, proxy)
        saved = (agents[0].h / ".fhs/permissions.json").read_text()
        self.assertNotIn(proxy.secret, saved)

    def test_local_fetch_with_proxy_env(self):
        class OK(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        class IPv6(ThreadingHTTPServer):
            address_family = socket.AF_INET6

        self.activate(self.repo)
        agent = self.agent(self.repo)
        for server, address, host in ((ThreadingHTTPServer, "127.0.0.1", "127.0.0.1"),
                                      (IPv6, "::1", "[::1]")):
            with server((address, 0), OK) as http:
                thread = threading.Thread(target=http.serve_forever)
                thread.start()
                try:
                    url = f"http://{host}:{http.server_port}"
                    self.command(agent, f"curl -fsS '{url}'")
                    if shutil.which("node", path="/opt/homebrew/bin"):
                        # This loopback HTTP fixture needs no machine-specific OpenSSL configuration.
                        self.command(agent, f"""OPENSSL_CONF=/dev/null /opt/homebrew/bin/node -e 'fetch("{url}").then(r=>process.exitCode=+(r.status!==204))' """)
                finally:
                    http.shutdown()
                    thread.join()

    def test_proxy_credentials_and_addresses(self):
        with fhs.network.forwarding([], []) as first, fhs.network.forwarding([], []) as second:
            for credential, status in ((None, 407), (first.auth, 407), (second.auth, 403)):
                connection = HTTPConnection("127.0.0.1", second.port, timeout=3)
                try:
                    headers = {"Proxy-Authorization": credential} if credential else {}
                    connection.request("CONNECT", "example.org:443", headers=headers)
                    self.assertEqual(connection.getresponse().status, status)
                finally:
                    connection.close()
        async def private_resolution():
            records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
            with patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=records):
                with self.assertRaises(PermissionError):
                    await fhs.network.connect_public("mirror.example.org")
        asyncio.run(private_resolution())

    def test_loopback(self):
        self.activate(self.repo)
        a = self.agent(self.repo)
        self.config["defaults"]["listen"] = False
        restricted = self.agent(self.other)
        self.command(restricted, """python3 -c 'import socket; s=socket.socket(); s.bind(("0.0.0.0",0)); s.listen()'""", False)
        for family, host in (("AF_INET", "127.0.0.1"), ("AF_INET6", "::1")):
            code = (f'import socket as s; a=s.socket(s.{family}); a.bind(("{host}",0)); '
                    'a.listen(); b=s.socket(a.family); b.connect(a.getsockname()); a.accept()')
            self.command(a, f"python3 -c '{code}'")
        for directory in ("$TMPDIR", "$PWD"):
            self.command(a, f"""python3 -c 'import os, socket as s, sys
os.chdir(sys.argv[1]); a=s.socket(s.AF_UNIX); a.bind("test.sock"); a.listen()
b=s.socket(s.AF_UNIX); b.connect("test.sock"); a.accept()' "{directory}" """)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            self.config["defaults"].update(network=True, deny_localhost_ports=[port])
            self.command(self.agent(self.other), f"echo x >/dev/tcp/127.0.0.1/{port}", False)

    def test_tools_and_saved_grants(self):
        target = self.other / "tool"
        target.write_text('#!/bin/sh\nprintf "%s" "$HOME"\n')
        target.chmod(0o755)
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True)
        link = bin_dir / "fhs-test-tool"
        link.symlink_to(target)
        self.config["filesystem"]["allow_read"].extend([str(bin_dir), str(link)])
        self.activate(self.repo)
        a = self.agent(self.repo)
        self.command(a, f'test "$(fhs-test-tool)" = "{self.home}" && touch "$XDG_STATE_HOME/ok"')
        (self.other / "private").write_text("fixture")
        self.command(a, f'cat "{self.other}/private"', False)
        record = a.h / ".fhs/permissions.json"
        old = json.loads(record.read_text())
        for key in ("root", "loopback", "listen", "deny_localhost_ports"):
            old.pop(key)
        old.update(network=False)
        old.pop("package_cache")
        old.pop("allowed_domains")
        record.unlink()
        (self.state / "sessions").mkdir()
        (self.state / "sessions" / (a.h.name + ".json")).write_text(json.dumps(old))
        scratch = self.state / "scratch" / a.h.name
        scratch.parent.mkdir()
        (a.h / ".fhs/scratch").rename(scratch)
        self.command(a, f'test "$HOME" = "{self.state}/scratch/{a.h.name}/home"')
        with self.assertRaises(ValueError):
            fhs.policy.bind(self.home, self.config, {})

    def test_resume_fns_workspace(self):
        self.activate(self.repo)
        a = self.agent(None)
        old = self.state.with_name("fns")
        old.symlink_to(self.state)
        saved = a.h / ".fns"
        (a.h / ".fhs").rename(saved)
        record = saved / "permissions.json"
        original = record.read_text().replace(str(self.state), str(old))
        record.write_text(original)
        a.cfg["workdir"] = json.loads(original)["cwd"]
        self.command(a, 'touch resumed && echo ok > "$UV_CACHE_DIR/continued"')
        self.assertTrue((self.state / "packages/uv/continued").is_file())
        self.assertTrue((Path(a.cfg["workdir"]) / "resumed").is_file())
        self.assertEqual(record.read_text(), original)

    def test_web_settings(self):
        config = self.home / "config.toml"
        config.write_text('[web]\nbrowser = "Safari"\napp_browser = "Test Browser"\n')
        settings = fhs.policy.settings()
        self.assertEqual(set(settings), {"web"})
        app = self.home / "Applications/Test Browser.app"
        app.mkdir(parents=True)
        with patch("freehand.daemon.ensure", return_value={"url": "http://127.0.0.1:8181/"}) as ensure, \
                patch.object(fhs.subprocess, "call", return_value=0) as launch:
            self.assertEqual(fhs.open_app(settings["web"]), 0)
            ensure.assert_called_once()
            self.assertIn(str(app), launch.call_args.args[0])
        for value in ('[web]\nbrowser = 42', '[web]\napp_browser = "../bad"',
                      '[projects."/tmp"]\nbrowser = "Safari"'):
            config.write_text(value)
            with self.assertRaises(ValueError):
                fhs.policy.settings()

    def test_git_actions(self):
        git = "/opt/homebrew/bin/git"
        env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        def setup(*args):
            subprocess.run([git, "-C", str(self.repo), *args], check=True, env=env, capture_output=True)
        setup("init", "-qb", "main")
        setup("config", "user.name", "fixture")
        setup("config", "user.email", "fixture@localhost")
        setup("commit", "-qm", "initial", "--allow-empty")
        tree = self.root / "linked"
        setup("worktree", "add", "-qb", "linked", str(tree))
        self.activate(self.repo)
        for root in (self.repo, tree):
            sub = root / "nested"
            sub.mkdir()
            a = self.agent(sub)
            self.command(a, f'test "$PWD" = "{sub}" && echo content > ../file-{root.name}')
            branch = "linked" if root == tree else "main"
            for cmd in ("git switch -c topic", "git add ..",
                        f"git commit --only -qm selected -- ../file-{root.name}", "git checkout -",
                        "git commit --allow-empty -qm base", "git rebase HEAD topic", "git reset --soft HEAD~1",
                        "git stash push -m tmp", "git stash pop", "git reset --hard HEAD",
                        f"git switch {branch}", "git pack-refs --all", "git branch -d topic"):
                with self.subTest(cwd=root, cmd=cmd):
                    self.command(a, cmd)
            self.command(a, "git config --local user.name changed", False)
            self.command(a, f'touch "{self.repo}/.git/info/blocked"', False)
            self.command(a, f'touch "{self.repo}/.git/worktrees/linked/gitdir"', False)
            self.command(a, f'touch "{self.repo}/.git/hooks/blocked"', False)
            if root == tree:
                self.command(a, f'touch "{self.repo}/blocked"', False)

    def test_owned_home_and_cache(self):
        personal = auth.home()
        actual = self.root / "real-state"
        actual.mkdir()
        self.state.parent.mkdir(parents=True)
        self.state.symlink_to(actual)
        (actual / "conversations").mkdir()
        self.activate(self.repo, network=True)
        self.assertEqual(auth.Store().root, personal)
        self.assertEqual(copilot.storage(), personal / "copilot-sdk")
        copilot.remember({"authenticated": True})
        self.assertTrue(json.loads((personal / "copilot-status.json").read_text())["authenticated"])
        session.write_settings({"model": "fixture"})
        self.assertEqual(json.loads((personal / "config.json").read_text()), {"model": "fixture"})
        with session._settings_lock():
            self.assertTrue((personal / "config.lock").exists())
        (personal / "AGENTS.md").write_text("fixture")
        self.assertEqual(session.user_file(), personal / "AGENTS.md")
        self.assertEqual((auth.home() / "skills").resolve(), personal / "skills")
        self.assertEqual((auth.home() / "commands").resolve(), personal / "commands")
        a, b = self.agent(self.repo), self.agent(self.repo)
        self.command(a, 'rmdir "$UV_CACHE_DIR"', False)
        self.command(a, 'echo ready > "$UV_CACHE_DIR/probe"')
        self.command(b, 'test "$(cat "$UV_CACHE_DIR/probe")" = ready')
        self.command(b, 'touch "$CARGO_HOME/config.toml"', False)
        self.config["projects"] = {str(self.other): {"network": "none"}}
        self.command(self.agent(self.other), 'test "$UV_OFFLINE" = 1 && test "$(cat "$UV_CACHE_DIR/probe")" = ready')
        loose = self.agent(None)
        self.command(loose, "touch owned")
        ids = {r["id"] for r in workbench.all_records()}
        self.assertIn(loose.h.name, ids)
        self.assertTrue(Path(loose.cfg["workdir"]).is_relative_to(auth.home() / "workspaces"))
        self.assertFalse((personal / "workspaces").exists())
        wb = workbench.Workbench(None)
        item = {"id": loose.h.name, "confirm": loose.h.name}
        with self.assertRaisesRegex(workbench.WorkbenchError, "still owned"):
            wb.post("cleanup", item)
        trashed = session.trash(loose.h)
        self.assertTrue((trashed / ".fhs/scratch").is_dir())
        with self.assertRaisesRegex(workbench.WorkbenchError, "still owned"):
            wb.post("cleanup", item)
        wb.post("restore", item)
        self.command(loose, "test -f owned")
        session.trash(loose.h)
        wb.post("purge", item)
        self.assertFalse(trashed.exists())

    def test_restored_legacy_conversation(self):
        self.activate(self.repo)
        a = self.agent(self.repo)
        sid = a.h.name
        for name in ("sessions", "scratch"):
            (self.state / name).mkdir()
        saved = a.h / ".fhs"
        (saved / "permissions.json").rename(self.state / "sessions" / (sid + ".json"))
        (saved / "scratch").rename(self.state / "scratch" / sid)
        saved.rmdir()
        (auth.home() / "trash" / sid).mkdir(parents=True)
        trashed = session.trash(a.h)
        self.assertNotEqual(trashed.name, sid)
        workbench.Workbench(None).post("restore", {"id": trashed.name})
        restored = Agent(session.sessions_dir() / trashed.name)
        restored.start()
        self.command(restored, 'touch "$TMPDIR/restored"')
        self.assertTrue((self.state / "scratch" / sid / "tmp/restored").is_file())

    def test_headless_entry(self):
        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                completed = any(m.get("role") == "tool" for m in body["messages"])
                reply = {"role": "assistant", "content": "fixture complete" if completed else None}
                if not completed:
                    reply["tool_calls"] = [dict(id="call_1", type="function", function=dict(
                        name="bash", arguments=json.dumps({"command": "echo fixture > result.txt"})))]
                result = json.dumps({"choices": [{"message": reply,
                                    "finish_reason": "stop" if completed else "tool_calls"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)

        with ThreadingHTTPServer(("127.0.0.1", 0), Model) as model:
            thread = threading.Thread(target=model.serve_forever)
            thread.start()
            try:
                run = subprocess.run([sys.executable, "-IB", fhs.__file__, "--provider", "openai-chat",
                                      "--api-base", f"http://127.0.0.1:{model.server_port}",
                                      "--api-key-env", "FHS_TEST_AUTH", "--model", "fixture", "-p", "test"],
                                     env={**os.environ, "FHS_TEST_AUTH": "fixture"}, cwd=self.repo,
                                     capture_output=True, text=True, timeout=20)
                self.assertEqual(run.returncode, 0, run.stderr[-1000:])
                self.assertEqual((self.repo / "result.txt").read_text(), "fixture\n")
            finally:
                model.shutdown()
                thread.join()

    def test_web_background(self):
        script = str(Path(fhs.__file__).resolve())
        def background(cwd):
            raw = subprocess.check_output([sys.executable, "-IB", script, "--net", "web", "--background"],
                                          cwd=cwd, text=True, timeout=55)
            return json.loads(raw)
        first = background(self.repo)
        def post(url, path, body):
            base, token = url.split("/?token=")
            req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={
                "Authorization": "Bearer " + token, "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as reply:
                return json.load(reply)
        self.addCleanup(post, first["url"], "/api/shutdown", {})
        for cwd, network in ((self.repo, "full"), (self.other, "allowlist"), (self.repo, "allowlist")):
            post(first["url"], "/api/trust", {"cwd": str(cwd), "trusted": False})
            sid = post(first["url"], "/api/sessions", {"cwd": str(cwd)})["id"]
            binding = json.loads((self.state / "freehand/sessions" / sid / ".fhs/permissions.json").read_text())
            self.assertEqual(binding["cwd"], str(cwd))
            self.assertEqual(binding["network"], network)
        subprocess.run(["/opt/homebrew/bin/git", "init", "-qb", "main", self.repo], check=True)
        subprocess.run(["/opt/homebrew/bin/git", "-C", self.repo, "-c", "user.name=test",
                        "-c", "user.email=test@localhost", "commit", "--allow-empty", "-qm", "init"], check=True)
        sid = post(first["url"], "/api/sessions", {"cwd": str(self.repo),
                   "worktree": {"base": "main", "branch": "web-test"}})["id"]
        d = self.state / "freehand/sessions" / sid
        binding = json.loads((d / ".fhs/permissions.json").read_text())
        work = Path(binding["cwd"])
        self.assertTrue(work.is_relative_to(self.state / "freehand/worktrees"))
        result = subprocess.run([fhs.SEATBELT, "-p", fhs.policy.profile(binding, d, d / ".fhs/scratch"),
                                 "/bin/bash", "-c", "echo ok > web-file && git status --short"],
                                env=fhs.child_env(binding, d, d / ".fhs/scratch"), cwd=work, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(background(self.repo)["reused"])
        second = background(self.other)
        self.addCleanup(post, second["url"], "/api/shutdown", {})
        self.assertNotEqual(first["url"], second["url"])
        self.assertFalse((self.home / ".freehand/web.json").exists())
        self.assertEqual(len(list(self.state.glob("web/*/fhs-web.json"))), 2)


if __name__ == "__main__":
    unittest.main()
