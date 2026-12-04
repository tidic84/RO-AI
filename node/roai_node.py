#!/usr/bin/env python3
"""roai-node : relie un PC (Windows, Linux, macOS) au serveur RO·AI pour y exécuter Claude Code.

- Le PC appelle le serveur (HTTPS sortant, attente longue) : aucun port n'est ouvert sur le PC.
- Les comptes Claude restent sur le PC : chaque compte a son dossier de configuration (CLAUDE_CONFIG_DIR) et se
  connecte avec le client officiel (`python roai_node.py login <compte>`). Aucun jeton n'est envoyé au serveur.
- Le serveur ne peut faire travailler Claude que dans les dossiers que CE fichier de configuration autorise (`roots`).

Python 3.9+, bibliothèque standard uniquement.

    python roai_node.py setup --server https://ro-ai.lan --token roai_node_... --root C:\\Users\\moi\\dev
    python roai_node.py login               # compte « default » (le ~/.claude habituel)
    python roai_node.py login perso2        # un autre compte, dans ~/.roai-node/accounts/perso2
    python roai_node.py status
    python roai_node.py run                 # boucle principale (à lancer au démarrage de la session)
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

VERSION = "0.2.0"
HOME = Path.home()
BASE = Path(os.environ.get("ROAI_NODE_HOME", HOME / ".roai-node"))
CONFIG = BASE / "config.json"
FORBIDDEN_ENV = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "OPENAI_API_KEY", "CODEX_API_KEY",
    "OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "CLAUDE_CONFIG_DIR",
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
WIN = os.name == "nt"


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# --- configuration ------------------------------------------------------------------------------
def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    try:
        CONFIG.chmod(0o600)
    except OSError:
        pass


def claude_bin(cfg: dict) -> str:
    b = cfg.get("claude_bin") or shutil.which("claude") or ""
    if not b:
        for c in (HOME / ".local/bin/claude.exe", HOME / ".local/bin/claude"):
            if c.exists():
                return str(c)
    return b


def account_dir(slug: str) -> Path | None:
    """None = compte « default » : le dossier habituel de Claude Code (~/.claude)."""
    if slug == "default":
        return None
    if not SLUG_RE.match(slug):
        raise ValueError(f"compte invalide : {slug!r}")
    return BASE / "accounts" / slug


def config_root(slug: str) -> Path:
    d = account_dir(slug)
    return d if d else HOME / ".claude"


def account_env(slug: str) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in FORBIDDEN_ENV}
    d = account_dir(slug)
    if d:
        d.mkdir(parents=True, exist_ok=True)
        env["CLAUDE_CONFIG_DIR"] = str(d)
    env.update({"NO_COLOR": "1", "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"})
    return env


def allowed_cwd(cfg: dict, raw: str) -> Path | None:
    p = Path(os.path.expanduser(raw))
    try:
        p = p.resolve()
    except OSError:
        return None
    for r in cfg.get("roots") or []:
        try:
            root = Path(os.path.expanduser(r)).resolve()
        except OSError:
            continue
        if p == root or root in p.parents:
            return p if p.is_dir() else None
    return None


# --- état des comptes -----------------------------------------------------------------------------
def probe(cfg: dict, slug: str) -> dict:
    b = claude_bin(cfg)
    if not b:
        return {"slug": slug, "state": "unknown", "detail": "Claude Code introuvable sur ce PC"}
    try:
        p = subprocess.run([b, "auth", "status"], env=account_env(slug), capture_output=True, text=True, timeout=30,
                           encoding="utf-8", errors="replace")
        j = json.loads(p.stdout or "{}")
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return {"slug": slug, "state": "unknown", "detail": str(e)[:200]}
    if j.get("loggedIn"):
        return {"slug": slug, "state": "logged_in", "detail": f"Connecté ({j.get('authMethod') or '?'})",
                "plan": j.get("subscriptionType") or j.get("plan")}
    return {"slug": slug, "state": "logged_out", "detail": "Non connecté"}


def claude_version(cfg: dict) -> str | None:
    b = claude_bin(cfg)
    if not b:
        return None
    try:
        out = subprocess.run([b, "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"\d+\.\d+\.\d+", out or "")
    return m.group(0) if m else None


# --- HTTP -----------------------------------------------------------------------------------------
class Api:
    def __init__(self, cfg: dict):
        self.base = cfg["server"].rstrip("/")
        self.token = cfg["token"]
        ctx = ssl.create_default_context(cafile=cfg.get("ca_file") or None)
        self.ctx = ctx

    def post(self, path: str, body: dict, timeout: float = 30) -> dict:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(f"{self.base}/node/{path}", data=data, method="POST",
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}",
                                              "User-Agent": f"roai-node/{VERSION}"})
        with urllib.request.urlopen(req, timeout=timeout, context=self.ctx) as r:
            return json.loads(r.read() or b"{}")


# --- exécution d'un travail -----------------------------------------------------------------------
class Job(threading.Thread):
    def __init__(self, node: "Node", job: dict):
        super().__init__(daemon=True)
        self.node, self.job = node, job
        self.rid = job["run_id"]
        self.cancel = threading.Event()
        self.proc: subprocess.Popen | None = None

    def _send(self, path: str, body: dict) -> dict:
        for attempt in range(5):
            try:
                return self.node.api.post(path, body, timeout=60)
            except (urllib.error.URLError, OSError, ValueError) as e:
                if isinstance(e, urllib.error.HTTPError) and e.code in (401, 404, 413, 422):
                    return {}
                time.sleep(2 * (attempt + 1))
        return {}

    def _kill(self) -> None:
        p = self.proc
        if not p or p.poll() is not None:
            return
        try:
            if WIN:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, timeout=20)
            else:
                os.killpg(p.pid, signal.SIGTERM)
                try:
                    p.wait(8)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
        except (OSError, subprocess.TimeoutExpired):
            p.kill()

    def run(self) -> None:
        result = {"returncode": -1, "stderr_tail": "", "timed_out": False, "cancelled": False}
        tmp = None
        try:
            cfg = self.node.cfg
            j = self.job
            full = bool(j.get("full_access"))
            if full and not cfg.get("full_access"):
                result["stderr_tail"] = ("Accès complet demandé par le serveur mais refusé par ce PC : "
                                         "python roai_node.py setup --full-access pour l'accepter")
                return
            if full:   # accès complet accepté sur ce PC : tout dossier existant
                p = Path(os.path.expanduser(j["cwd"]))
                cwd = p.resolve() if p.is_dir() else None
            else:
                cwd = allowed_cwd(cfg, j["cwd"])
            if not cwd:
                result["stderr_tail"] = f"Dossier refusé ou introuvable sur ce PC : {j['cwd']} (ajoutez-le aux « roots » de roai-node)"
                return
            slug = j.get("account") or "default"
            argv = list(j["argv"])
            stdin = j.get("stdin") or ""
            mig = j.get("migrate")
            if mig and not self._migrate(mig.get("from_account") or "default", slug, mig.get("session_id") or ""):
                if "--resume" in argv:   # la session ne suit pas : on repart de la demande, avec l'historique connu du serveur
                    i = argv.index("--resume")
                    del argv[i:i + 2]
                stdin = j.get("fallback_stdin") or stdin
            tmp = Path(tempfile.mkdtemp(prefix="roai-run-"))
            for name, content in (j.get("files") or {}).items():
                if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", name):
                    continue
                f = tmp / name
                f.write_text(content, encoding="utf-8")
            argv = [a.replace("{RUN_DIR}", str(tmp)) for a in argv]
            b = claude_bin(cfg)
            if not b:
                result["stderr_tail"] = "Claude Code introuvable sur ce PC"
                return
            log(f"▶ {self.rid} · compte {slug} · {cwd}")
            kw = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WIN else {"start_new_session": True}
            self.proc = subprocess.Popen([b, *argv], cwd=str(cwd), env=account_env(slug), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
            err: list[bytes] = []
            threading.Thread(target=lambda: err.append(self.proc.stderr.read()), daemon=True).start()
            try:
                self.proc.stdin.write(stdin.encode("utf-8"))
                self.proc.stdin.close()
            except OSError:
                pass
            buf: list[str] = []
            lock = threading.Lock()
            done = threading.Event()

            def flusher() -> None:
                while not done.is_set():
                    done.wait(0.7)
                    with lock:
                        chunk, buf[:] = buf[:], []
                    if chunk:
                        r = self._send(f"runs/{self.rid}/output", {"lines": chunk})
                        if r.get("cancel"):
                            self.cancel.set()
                            self._kill()

            ft = threading.Thread(target=flusher, daemon=True)
            ft.start()
            deadline = time.monotonic() + int(j.get("timeout_s") or 900)

            def watchdog() -> None:
                while self.proc.poll() is None:
                    if self.cancel.is_set():
                        self._kill()
                        return
                    if time.monotonic() > deadline:
                        result["timed_out"] = True
                        self._kill()
                        return
                    time.sleep(0.5)

            threading.Thread(target=watchdog, daemon=True).start()
            for raw in self.proc.stdout:
                with lock:
                    buf.append(raw.decode("utf-8", "replace"))
            rc = self.proc.wait()
            done.set()
            ft.join(15)
            with lock:
                rest = buf[:]
            if rest:
                self._send(f"runs/{self.rid}/output", {"lines": rest})
            time.sleep(0.2)
            result.update(returncode=rc, stderr_tail=(b"".join(err)[-8000:]).decode("utf-8", "replace"),
                          cancelled=self.cancel.is_set() and not result["timed_out"])
        except Exception as e:  # noqa: BLE001
            result["stderr_tail"] = f"roai-node : {type(e).__name__}: {e}"
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
            self._send(f"runs/{self.rid}/done", result)
            log(f"■ {self.rid} · code {result['returncode']}{' (annulée)' if result['cancelled'] else ''}{' (délai dépassé)' if result['timed_out'] else ''}")
            self.node.forget(self.rid)

    def _migrate(self, src_slug: str, dst_slug: str, sid: str) -> bool:
        """Copie la session d'un compte à l'autre pour que `--resume` la retrouve (passage de relais)."""
        if not re.fullmatch(r"[A-Za-z0-9-]{8,80}", sid):
            return False
        try:
            src, dst = config_root(src_slug), config_root(dst_slug)
        except ValueError:
            return False
        if src.resolve() == dst.resolve():
            return True
        try:
            for d in (src / "projects").iterdir():
                f = d / f"{sid}.jsonl"
                if f.is_file():
                    t = dst / "projects" / d.name
                    if (t / f.name).exists() and (t / f.name).resolve() == f.resolve():
                        return True   # sessions partagées entre comptes (liens symboliques) : rien à copier
                    t.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(f, t / f.name)
                    return True
        except OSError:
            return False
        return False


# --- boucle principale ----------------------------------------------------------------------------
class Node:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.api = Api(cfg)
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()
        self.accounts: list[dict] = [{"slug": "default"}]
        self.statuses: list[dict] = []
        self.last_probe = 0.0

    def forget(self, rid: str) -> None:
        with self.lock:
            self.jobs.pop(rid, None)

    def probe_all(self) -> None:
        self.statuses = [probe(self.cfg, a["slug"]) for a in self.accounts if a.get("enabled", True)]
        self.last_probe = time.monotonic()

    def sysinfo(self) -> dict:
        info = {"hostname": socket.gethostname(), "platform": sys.platform, "os": platform.platform()[:80], "version": VERSION,
                "claude_version": claude_version(self.cfg), "max_parallel": int(self.cfg.get("max_parallel") or 2),
                "sandbox": bool(self.cfg.get("sandbox", not WIN)), "roots": [str(r) for r in self.cfg.get("roots") or []],
                "full_access_ok": bool(self.cfg.get("full_access"))}
        return info

    def loop(self) -> None:
        backoff = 2
        hello_done = False
        while True:
            try:
                if not hello_done:
                    r = self.api.post("hello", {**self.sysinfo(), "accounts": self.statuses}, timeout=30)
                    self.accounts = r.get("accounts") or self.accounts
                    log(f"connecté au serveur en tant que « {r['node']['name']} » · comptes : {', '.join(a['slug'] for a in self.accounts)}")
                    self.probe_all()
                    hello_done = True
                with self.lock:
                    running = list(self.jobs)
                body = {"running": running}
                if self.statuses:
                    body["accounts"], self.statuses = self.statuses, []
                r = self.api.post("poll", body, timeout=60)   # attente longue côté serveur : 25 s
                backoff = 2
                self.accounts = r.get("accounts") or self.accounts
                for rid in r.get("cancel") or []:
                    with self.lock:
                        jb = self.jobs.get(rid)
                    if jb:
                        jb.cancel.set()
                for job in r.get("jobs") or []:
                    jb = Job(self, job)
                    with self.lock:
                        self.jobs[jb.rid] = jb
                    jb.start()
                if r.get("probe") or time.monotonic() - self.last_probe > 300:
                    threading.Thread(target=self.probe_all, daemon=True).start()
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    log("clé de machine refusée par le serveur : relancez `setup` avec une nouvelle clé")
                    time.sleep(60)
                else:
                    log(f"serveur : HTTP {e.code}")
                    time.sleep(backoff)
                hello_done = False
                backoff = min(backoff * 2, 60)
            except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
                log(f"serveur injoignable ({e}) : nouvel essai dans {backoff} s")
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
                hello_done = False


# --- commandes ------------------------------------------------------------------------------------
def cmd_setup(a) -> None:
    cfg = load_config()
    if a.server:
        cfg["server"] = a.server
    if a.token:
        cfg["token"] = a.token
    if a.root:
        cfg["roots"] = sorted(set((cfg.get("roots") or []) + [str(Path(os.path.expanduser(r)).resolve()) for r in a.root]))
    if a.ca:
        cfg["ca_file"] = str(Path(a.ca).resolve())
    if a.max_parallel:
        cfg["max_parallel"] = a.max_parallel
    if a.claude_bin:
        cfg["claude_bin"] = a.claude_bin
    if a.no_sandbox:
        cfg["sandbox"] = False
    if a.full_access:
        cfg["full_access"] = True
    if a.no_full_access:
        cfg["full_access"] = False
    save_config(cfg)
    print(f"Configuration enregistrée dans {CONFIG}")
    print(json.dumps({k: (v if k != "token" else v[:14] + "…") for k, v in cfg.items()}, indent=2))
    if not cfg.get("roots"):
        print("Attention : aucun dossier autorisé (--root). Le serveur ne pourra lancer aucun projet sur ce PC.")


def cmd_login(a) -> None:
    cfg = load_config()
    b = claude_bin(cfg)
    if not b:
        sys.exit("Claude Code introuvable : installez-le (https://docs.claude.com/claude-code) ou passez --claude-bin à setup.")
    slug = a.account or "default"
    d = account_dir(slug)
    print(f"Connexion du compte « {slug} »" + (f" (dossier {d})" if d else " (dossier habituel ~/.claude)"))
    sys.exit(subprocess.call([b, "auth", "login"], env=account_env(slug)))


def cmd_status(a) -> None:
    cfg = load_config()
    slugs = {"default"}
    if (BASE / "accounts").is_dir():
        slugs |= {p.name for p in (BASE / "accounts").iterdir() if p.is_dir() and SLUG_RE.match(p.name)}
    print(f"Claude Code : {claude_bin(cfg) or 'introuvable'} (v{claude_version(cfg) or '?'})")
    for s in sorted(slugs):
        st = probe(cfg, s)
        print(f"  {s:<20} {st['state']:<12} {st.get('detail') or ''}")


def cmd_run(a) -> None:
    cfg = load_config()
    if not cfg.get("server") or not cfg.get("token"):
        sys.exit("Configuration incomplète : python roai_node.py setup --server URL --token CLE --root DOSSIER")
    if not claude_bin(cfg):
        log("Attention : Claude Code introuvable sur ce PC.")
    b = claude_bin(cfg)
    if WIN and b.lower().endswith((".cmd", ".bat")):
        log("Attention : Claude Code est installé via npm (.cmd) ; préférez l'installateur natif (claude.exe) pour des arguments fiables.")
    Node(cfg).loop()


def main() -> None:
    p = argparse.ArgumentParser(prog="roai_node", description="Relie ce PC au serveur RO·AI pour y exécuter Claude Code.")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("setup", help="enregistrer l'adresse du serveur, la clé de la machine et les dossiers autorisés")
    s.add_argument("--server"); s.add_argument("--token"); s.add_argument("--root", action="append")
    s.add_argument("--ca", help="certificat de l'autorité interne du serveur (Caddy tls internal)")
    s.add_argument("--max-parallel", type=int); s.add_argument("--claude-bin"); s.add_argument("--no-sandbox", action="store_true")
    s.add_argument("--full-access", action="store_true", help="accepter l'accès complet (mode libre, tout dossier) si le serveur l'active")
    s.add_argument("--no-full-access", action="store_true", help="refuser l'accès complet")
    lg = sub.add_parser("login", help="connecter un compte Claude sur ce PC (client officiel)")
    lg.add_argument("account", nargs="?", default="default")
    sub.add_parser("status", help="état des comptes Claude de ce PC")
    sub.add_parser("run", help="boucle principale")
    a = p.parse_args()
    {"setup": cmd_setup, "login": cmd_login, "status": cmd_status, "run": cmd_run}.get(a.cmd or "run", cmd_run)(a)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
