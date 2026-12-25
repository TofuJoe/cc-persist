#!/usr/bin/env python3
"""ccb/ocb - Claude Code or OpenCode in a krun microVM that sees only the current folder.

Run these inside a project folder (not ~ or ~/ai). ocb takes the same commands as ccb.
  ccb [args]          start a box at the lowest number not running; args go to claude/opencode
  ccb N [args]        reattach box N, or restart it with its files; --continue resumes the conversation
  ccb note N text     annotate box N
Run these anywhere:
  ccb ls              list all boxes and their folders
  ccb rm N [folder]   delete box N: its history, and for ccb its sign-in; your files stay
  ccb log N [folder]  every host box N contacted or was refused
                      (for both: this folder's box N, else the only box N; name the folder if several)
  ccb build           rebuild the image
  ccb help            this text
  ocb login | logout  the Console login shared by all ocb boxes; it is never inside a box
Detach with Ctrl-\\. More in ~/ai/cc-persist/README-ccb.md.

Env, read when a session starts: CCB_READ="dir:dir" more folders, read-only; CCB_ALLOW="host ..."
extra HTTPS hosts; CCB_MEM MiB; CCB_CPUS; CCB_LOGIN=console signs in to a Claude Console workspace
instead of your Claude plan (only matters when the box isn't signed in yet);
CCB_NESTED=1 gives the box /dev/kvm (fast QEMU, but exposes the host's nested-virt code).
"""
import contextlib, fcntl, glob, ipaddress, json, os, re, shlex, shutil, signal, sys, tempfile, threading, time
import subprocess as sp

HOME = os.path.expanduser("~")
HERE = os.path.dirname(os.path.realpath(__file__))
DATA = os.path.join(HOME, ".local/share/ccb")
LOGS = os.path.join(DATA, "logs")               # outlives the boxes
IMAGE = "localhost/ccb"
PORT = 3128
LOGIN = os.path.join(DATA, ".login")            # not ~/.config/anthropic: Claude Code would use it too
ANT = os.path.join(DATA, ".bin/ant-2.24.0/ant")  # Anthropic's CLI: signs in, renews, revokes
OCB_MODEL = os.path.join(DATA, ".ocb-model")    # optional: the model ID ocb starts on
CATALOG = os.path.join(HOME, ".cache/opencode/models.json")
# The API, and OAuth sign-in/refresh/sign-out. claude.ai is only needed by your browser.
HOSTS = ["api.anthropic.com", "platform.claude.com"]
# Never boxed: these hold credentials or everything else, and this launcher.
FORBIDDEN = {HOME, os.path.join(HOME, "ai"), HERE, os.path.dirname(HERE)}
VPN = os.path.join(HOME, "vpn")                 # needs its own SELinux label
# Things host programs run or obey just because they are in the folder. Read-only in the box.
GUARDED = (".git", ".claude", ".mcp.json", ".envrc", ".vscode", ".opencode", "opencode.json", "opencode.jsonc")


def die(msg):
    sys.exit("ccb: " + msg)


def out(*cmd, **kw):
    return sp.run(cmd, check=True, stdout=sp.PIPE, text=True, **kw).stdout.strip()


def quiet(*cmd):
    return sp.run(cmd, stdout=sp.DEVNULL, stderr=sp.DEVNULL).returncode == 0


def box(name):
    if not re.fullmatch(r"(ccb|ocb)-[^/]+-[0-9a-f]{6}-\d+", name):
        die("bad session name %r" % name)
    return os.path.join(DATA, name)


def index(name):
    return name.rsplit("-", 1)[1]


def cname(name):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def vet(path):
    """The real path of a folder that may be shown to a box; dies if it may not."""
    path = os.path.realpath(path)
    if path in FORBIDDEN:
        die("refusing to share %s; cd to a project folder first (`ccb ls` lists boxes, `ccb help` shows usage)" % path)
    if not path.startswith(HOME + "/") or "/." in path[len(HOME):]:
        die("%s: folders must be under %s and not hidden" % (path, HOME))
    if (path + "/").startswith(VPN + "/"):
        die("refusing to share %s: relabelling it would break OpenVPN" % path)
    if not os.path.isdir(path):
        die("%s is not a folder" % path)
    if ":" in path:
        die("podman can't mount a path containing ':'")
    return path


def folder():
    return vet(os.getcwd())


def readable():
    """Folders from CCB_READ."""
    dirs = [vet(os.path.expanduser(p)) for p in os.environ.get("CCB_READ", "").split(":") if p]
    if folder() in dirs:
        die("CCB_READ includes the folder you are working in")
    return list(dict.fromkeys(dirs))


def check(tool="ccb"):
    folder()
    if tool == "ocb":
        if not os.path.exists(CATALOG):
            die("no OpenCode model list yet; run `oc` once")
        if not access_token():
            die("not signed in, or the login has expired; run `ocb login`")
    for d in readable():
        print("ccb: read-only in the box:", d)
    if not quiet("podman", "image", "exists", IMAGE):
        print("ccb: building the box image (first run only)")
        build()


def build():
    sp.run(["podman", "build", "-t", IMAGE, HERE], check=True)


def program(tool):
    """Dir holding a copy of the installed program; a copy because podman relabels what it mounts."""
    exe = {"ccb": "claude", "ocb": "opencode"}[tool]
    src = os.path.realpath(shutil.which(exe) or die(exe + " not found"))
    ver = os.path.basename(src) if tool == "ccb" else "opencode-%d" % os.stat(src).st_mtime
    d = os.path.join(DATA, ".bin", ver)
    if not os.path.exists(d + "/" + exe):
        os.makedirs(d, exist_ok=True)
        sp.run(["cp", "--reflink=auto", src, d + "/tmp"], check=True)
        os.rename(d + "/tmp", d + "/" + exe)
    return d


def ant(*args, **kw):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    return sp.run([ANT, "auth", *args], env={**env, "ANTHROPIC_CONFIG_DIR": LOGIN}, text=True, **kw)


def access_token():
    """The current access token, renewed by ant when under ~2 minutes are left; "" if that fails."""
    os.makedirs(LOGIN, mode=0o700, exist_ok=True)
    with open(LOGIN + "/lock", "w") as f:        # a refresh token works once, so one renewal at a time
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            r = ant("print-credentials", "--access-token", stdin=sp.DEVNULL, stdout=sp.PIPE,
                    stderr=sp.DEVNULL, timeout=30)
        except sp.TimeoutExpired:
            return ""
    return r.stdout.strip() if r.returncode == 0 else ""


@contextlib.contextmanager
def token_dir(c):
    """A folder in RAM whose `token` file is kept current; the broker container mounts it."""
    d = "/run/user/%d/ocb-%s" % (os.getuid(), c)     # its parent is private to this user
    os.makedirs(d, exist_ok=True)
    stop, last = threading.Event(), [None]

    def renew():
        t = access_token()
        if t and t != last[0]:
            with open(d + "/new", "w") as f:
                f.write(t)
            os.chmod(d + "/new", 0o644)          # the broker runs as nobody
            os.rename(d + "/new", d + "/token")
            last[0] = t

    def loop():
        due = time.time() + 60
        while not stop.wait(5):                  # short waits, so that it catches up soon after a suspend
            if time.time() >= due:
                renew()
                due = time.time() + 60
    renew()
    th = threading.Thread(target=loop, daemon=True)
    th.start()
    try:
        yield d
    finally:
        stop.set()
        th.join(35)
        shutil.rmtree(d, ignore_errors=True)


def login():
    print("ocb: open the link below in a browser. Pick the organization, then the workspace.")
    if ant("login", "--no-browser").returncode:
        die("not signed in")
    ant("status")


def logout():
    sys.exit(ant("logout", "--all").returncode)      # --all: also forget which workspace it was


def seed_home(home, top):
    os.makedirs(home + "/.claude")
    try:
        with open(HOME + "/.claude/settings.json") as f:
            host = json.load(f)
    except (OSError, ValueError):
        host = {}
    keep = ("model", "modelSettings", "theme", "tui", "editorMode", "cleanupPeriodDays",
            "awaySummaryEnabled", "askUserQuestionTimeout", "dialogExpiry")
    s = {k: host[k] for k in keep if k in host}
    s["env"] = {k: v for k, v in host.get("env", {}).items() if k.startswith("CLAUDE_CODE_DISABLE_")}
    with open(home + "/.claude/settings.json", "w") as f:
        json.dump(s, f, indent=2)
    with open(home + "/.claude.json", "w") as f:
        json.dump({"hasCompletedOnboarding": True,
                   "projects": {d: {"hasTrustDialogAccepted": True} for d in (top, "/opt")}}, f)


def skip_setup(name):
    """Mark first-run setup done and /opt trusted. /logout resets this, and setup has its own
    sign-in, so without it the Console sign-in below would ask twice."""
    path = box(name) + "/home/.claude.json"
    try:                                         # the box owns this file: follow no symlink
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW)) as f:
            conf = json.load(f)
        conf["hasCompletedOnboarding"] = True
        conf.setdefault("projects", {}).setdefault("/opt", {})["hasTrustDialogAccepted"] = True
    except (OSError, ValueError, TypeError, AttributeError):
        return
    fd, tmp = tempfile.mkstemp(dir=box(name))
    with open(fd, "w") as f:
        json.dump(conf, f)
    os.replace(tmp, path)


def wipe(path):
    """rmtree that copes with read-only directories (e.g. Go's module cache)."""
    for root, dirs, _ in os.walk(path):
        for d in dirs:
            if not os.path.islink(os.path.join(root, d)):    # never chmod through a box's symlink
                os.chmod(os.path.join(root, d), 0o700)
    shutil.rmtree(path)


def teardown(c):
    sp.run(["podman", "rm", "-f", "-i", "-t", "0", c, c + "-proxy", c + "-broker"], stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    sp.run(["podman", "network", "rm", "-f", c], stdout=sp.DEVNULL, stderr=sp.DEVNULL)


def service(c, role, name, ip, script, args, mounts=(), memory="128m"):
    """Start one of the box's two helpers, reachable from the box at `ip`."""
    log = "%s/%s.%s.%s.log" % (LOGS, name, time.strftime("%Y%m%d-%H%M%S"), role)
    out("podman", "run", "-d", "--rm", "--pull=never", "--name", c + "-" + role, "--cgroup-parent=cc.slice",
        "--network=%s:ip=%s" % (c, ip), "--network=podman", "--read-only", "--cap-drop=all",
        "--security-opt=no-new-privileges", "--user=65534:65534", "--memory=" + memory,
        "--log-driver=k8s-file", "--log-opt=path=" + log,
        "-v", "%s/%s:/%s:ro,z" % (HERE, script, script), *mounts, IMAGE,
        "python3", "-I", "/" + script, ip, str(PORT), *args)
    for _ in range(50):
        if os.path.exists(log) and " START " in open(log, errors="replace").read():
            return "http://%s:%d" % (ip, PORT)
        time.sleep(0.1)
    die("the %s did not start; see %s" % (role, log))


@contextlib.contextmanager
def network(name):
    """The box's private network and helpers; yields (egress proxy URL, API broker URL or None)."""
    c, ocb = cname(name), name.startswith("ocb-")
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(1))
    teardown(c)                                  # leftovers from a crash or reboot
    try:
        out("podman", "network", "create", "--internal", "--disable-dns", c)
        net = json.loads(out("podman", "network", "inspect", c))[0]["subnets"][0]["subnet"]
        net = ipaddress.ip_network(net)
        os.makedirs(LOGS, mode=0o700, exist_ok=True)
        # An ocb box can't reach the API directly, so it can't use a login of someone else's there.
        hosts = [*([] if ocb else HOSTS), *os.environ.get("CCB_ALLOW", "").split()]
        if ocb and {h.lower() for h in hosts} & {*HOSTS, "*.anthropic.com", "*.claude.com"}:
            die("CCB_ALLOW: ocb reaches Anthropic only through its broker")
        proxy = service(c, "proxy", name, str(net[2]), "proxy.py", hosts)
        if not ocb:
            yield proxy, None
            return
        with token_dir(c) as d:
            yield proxy, service(c, "broker", name, str(net[3]), "broker.py", ["/run/ocb/token"],
                                 ["-v", d + ":/run/ocb:ro,Z"], "512m")
    finally:
        teardown(c)


def vm(name, proxy, args, workdir="/box", mounts=(), tty=True, nested=False, more_env={}):
    """Run claude or opencode in the box's VM. Only its home is mounted unless `mounts` adds the folder."""
    c, mem = cname(name), int(os.environ.get("CCB_MEM") or 3072)
    env = {"HOME": "/box", "TERM": os.environ.get("TERM", "xterm-256color"), "LANG": "C.UTF-8",
           **more_env, "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
           "ENABLE_CLAUDEAI_MCP_SERVERS": "false",      # no Gmail/Drive/... connectors in a box
           **{k: "localhost,127.0.0.1" + more_env.get("NO_PROXY", "") for k in ("NO_PROXY", "no_proxy")}}
    env.update({k: os.environ[k] for k in ("COLORTERM", "VTE_VERSION") if k in os.environ})
    env.update({k: proxy for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")})
    return sp.run(
        ["podman", "run", *(["-it", "--detach-keys="] if tty else []), "--name", c,
         "--network=" + c, "--dns=none",
         "--rm", "--pull=never", "--runtime=krun", "--cgroup-parent=cc.slice",
         "--userns=keep-id", "--user=%d:%d" % (os.getuid(), os.getgid()),
         "--read-only", "--cap-drop=all", "--security-opt=no-new-privileges",
         # The cgroup limit sits above guest RAM to leave room for the VMM and tmpfs.
         "--annotation=krun.ram_mib=%d" % mem, "--memory=%dm" % (mem + 1024),
         "--annotation=krun.cpus=%d" % int(os.environ.get("CCB_CPUS") or 4),
         "--tmpfs=/tmp:rw,size=1g,mode=1777",
         *(["--annotation=krun.nested_virt=1"] if nested else []),
         "-v", program(name[:3]) + ":/opt/bin:ro,z", "-v", box(name) + "/home:/box:Z", *mounts, "-w", workdir,
         *("--env=%s=%s" % kv for kv in env.items()),
         IMAGE, "/opt/bin/" + ("claude" if name.startswith("ccb-") else "opencode"), *args]).returncode


def opencode_setup(name, broker, extra):
    """Mounts and environment that point OpenCode at the broker, and at nothing else."""
    with open(CATALOG) as f:
        a = json.load(f)["anthropic"]
    fable = a["models"].get("claude-fable-5-2")
    model = "claude-fable-5-2"
    if os.path.exists(OCB_MODEL):
        with open(OCB_MODEL) as f:
            model = f.read().strip() or model
    if fable:                                    # a model OpenCode doesn't list yet: same API as Fable
        a["models"].setdefault(model, {**fable, "id": model, "name": model})
    d = box(name) + "/etc"
    os.makedirs(d, exist_ok=True)
    with open(d + "/models.json", "w") as f:
        json.dump({"anthropic": a}, f)
    conf = {"autoupdate": False, "share": "disabled", "enabled_providers": ["anthropic"],
            "model": "anthropic/" + model,      # at startup; /models or -m changes it
            "provider": {"anthropic": {"options": {"baseURL": broker + "/v1", "apiKey": "held-by-the-broker"}}},
            "permission": {"external_directory": {p + "/**": "allow" for p in extra}}}
    return ["-v", d + ":/etc/ocb:ro,Z"], {
        "OPENCODE_CONFIG_CONTENT": json.dumps(conf), "OPENCODE_MODELS_PATH": "/etc/ocb/models.json",
        "OPENCODE_DISABLE_MODELS_FETCH": "1", "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_LSP_DOWNLOAD": "1", "NO_PROXY": "," + broker[7:].split(":")[0]}


def signed_in(name):
    home = box(name) + "/home/"                  # claude.ai login, or a Console sign-in's profile
    cred = home + ".claude/.credentials.json"    # just "{}" after a sign-out
    return (os.path.lexists(cred) and os.lstat(cred).st_size > 2
            or bool(glob.glob(glob.escape(home) + ".config/anthropic/credentials/*.json")))


def run(name, args):
    top, b = folder(), box(name)
    if not os.path.isdir(b):
        os.makedirs(b, mode=0o700)
        with open(b + "/folder", "w") as f:
            f.write(top)
        if name.startswith("ccb-"):
            seed_home(b + "/home", top)
        else:
            os.mkdir(b + "/home")
    with network(name) as (proxy, broker):
        if not broker and not signed_in(name):
            # Without the folder mounted, so nothing in it can touch the sign-in.
            print("ccb: this box needs its own sign-in (once per folder and number).\r")
            if os.environ.get("CCB_LOGIN") == "console":
                # `auth login --console` may create an API key; only the menu offers the keyless way.
                print("ccb: choose 'Anthropic Console account', then 'Sign in with your Console account'."
                      "\r\nccb: pick the organization and workspace in the browser. When done, type /exit.\r")
                skip_setup(name)
                vm(name, proxy, ["/login"], "/opt")   # an empty folder
            else:
                vm(name, proxy, ["auth", "login", "--claudeai"])
            if not signed_in(name):
                die("not signed in; run the same command to try again")
        # :z, not :Z, so that several boxes and other containers can share the folder.
        mounts, absent = ["-v", top + ":" + top + ":z"], []
        for g in GUARDED:
            path = os.path.join(top, g)
            if os.path.islink(path):
                die("%s is a symlink, which can't be protected; replace it first" % path)
            if os.path.exists(path):
                mounts += ["-v", path + ":" + path + ":ro,z"]
            else:
                absent.append(g)
        extra = readable()
        for d in extra:
            mounts += ["-v", d + ":" + d + ":ro,z"]
        env = {}
        if broker:
            etc, env = opencode_setup(name, broker, extra)
            mounts += etc
        elif extra:                              # so that Claude knows about them and may read them
            args = ["--settings", json.dumps({"permissions": {"additionalDirectories": extra}}), *args]
        code = vm(name, proxy, args, top, mounts, nested=os.environ.get("CCB_NESTED") == "1", more_env=env)
    new = [g for g in absent if os.path.lexists(os.path.join(top, g))]
    if new:
        print("ccb: WARNING: the box created %s. Programs on this computer may run what is in there;"
              " check before using git, cc or an editor in this folder." % ", ".join(new))
    return code


def folder_of(b):
    with open(b + "/folder") as f:
        return f.read()


def ls():
    for b in sorted(glob.glob(DATA + "/[co]cb-*")):
        n = os.path.basename(b)
        live = quiet("podman", "container", "exists", cname(n))
        print("  #%-3s %-4s %-8s %s" % (index(n), n[:3], "running" if live else "stopped", folder_of(b)))


def find(name, where=None):
    """The box called `name`, else the only one with its tool and number (in folder `where`, if given)."""
    if not where and os.path.isdir(box(name)):
        return name
    tool, n = name[:3], index(name)
    found = [b for b in sorted(glob.glob("%s/%s-*-%s" % (DATA, tool, n)))
             if not where or folder_of(b) == os.path.realpath(os.path.expanduser(where))]
    if len(found) == 1:
        return os.path.basename(found[0])
    if not found:
        die("no %s box %s%s (see `ccb ls`)" % (tool, n, " for " + where if where else ""))
    die("several folders have a %s box %s; add the folder:" % (tool, n)
        + "".join("\n  %s %s %s %s" % (tool, sys.argv[1], n, shlex.quote(folder_of(b))) for b in found))


def rm(name, where=None):
    name = find(name, where)
    if quiet("podman", "container", "exists", cname(name)):
        die("box %s is running; exit it first" % index(name))
    if input("Delete %s box %s of %s: its %shistory? Your files stay. [y/N] "
             % (name[:3], index(name), folder_of(box(name)), "sign-in and " if name.startswith("ccb-") else "")).lower() != "y":
        return
    if signed_in(name):
        with network(name) as (proxy, _):
            vm(name, proxy, ["auth", "logout"], tty=False)
        if signed_in(name) and input("Sign-out failed, so this box's login may stay valid. "
                                     "Delete anyway? [y/N] ").lower() != "y":
            return
    wipe(box(name))
    print("ccb: box %s deleted; its network logs stay in %s" % (index(name), LOGS))


def log(name, where=None):
    if where or not glob.glob(glob.escape(os.path.join(LOGS, name)) + ".*.log"):
        name = find(name, where)
    for p in sorted(glob.glob(glob.escape(os.path.join(LOGS, name)) + ".*.log")):
        with open(p, errors="replace") as f:
            sys.stdout.writelines(f)


def main():
    cmd, args = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if cmd in ("ls", "build", "login", "logout"):
        globals()[cmd]()
    elif cmd == "help":
        print(__doc__.strip())
    elif cmd == "check":
        check(*args[:1])
    elif cmd == "run":
        sys.exit(run(os.environ["CC_SESSION"], args))
    elif cmd in ("log", "rm") and args:
        globals()[cmd](*args[:2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    try:
        main()
    except sp.CalledProcessError as e:
        die("%s failed (exit %d)" % (" ".join(e.cmd[:3]), e.returncode))
    except KeyboardInterrupt:
        sys.exit(130)
