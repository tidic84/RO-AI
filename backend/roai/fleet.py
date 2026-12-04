"""Flotte : machines (le serveur et les PC qui font tourner `roai-node`), comptes Claude (un dossier de configuration
par compte, `CLAUDE_CONFIG_DIR`), choix du compte au lancement et passage de relais quand un compte atteint sa limite.

Principes conservés :
- aucun jeton d'abonnement ne transite par RO·AI : chaque compte se connecte avec le client officiel, sur sa machine ;
- une machine distante ne reçoit que des exécutions de projets déclarés, dans les dossiers qu'elle autorise elle-même ;
- les machines distantes appellent le serveur (sortant) : rien n'écoute sur les PC.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .db import Database, new_id, now_iso
from .events import EventJournal
from .executor import ExecResult
from .providers.base import FORBIDDEN_ENV
from .providers.status import parse_claude_status
from .redact import redact_text

LOCAL_NODE = "node_local"
ONLINE_S = 60            # une machine est « en ligne » si elle a appelé le serveur dans la dernière minute
LOST_S = 120             # au-delà, ses exécutions en cours sont déclarées perdues
DEFAULT_LIMIT_S = 3600   # limite atteinte sans heure de réinitialisation connue : compte écarté une heure
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")


def _parse_iso(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        return datetime.strptime(v, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_limited(acc: dict, now: datetime | None = None) -> bool:
    until = _parse_iso(acc.get("limited_until"))
    return bool(until and until > (now or datetime.now(timezone.utc)))


def node_online(node: dict, now: datetime | None = None) -> bool:
    if node.get("kind") == "local":
        return True
    seen = _parse_iso(node.get("last_seen"))
    return bool(seen and ((now or datetime.now(timezone.utc)) - seen).total_seconds() < ONLINE_S)


def find_session_file(config_dir: Path, session_id: str) -> Path | None:
    """Fichier de session Claude Code : <config>/projects/<dossier encodé>/<session>.jsonl."""
    if not re.fullmatch(r"[A-Za-z0-9-]{8,80}", session_id or ""):
        return None
    base = config_dir / "projects"
    try:
        for d in base.iterdir():
            f = d / f"{session_id}.jsonl"
            if f.is_file():
                return f
    except OSError:
        return None
    return None


def migrate_session(src_dir: Path, dst_dir: Path, session_id: str) -> bool:
    """Copie une session d'un compte à l'autre (même machine) pour que `--resume` la retrouve sous le nouveau compte."""
    if src_dir.resolve() == dst_dir.resolve():
        return True
    f = find_session_file(src_dir, session_id)
    if not f:
        return False
    target = dst_dir / "projects" / f.parent.name
    try:
        if (target / f.name).exists() and (target / f.name).resolve() == f.resolve():
            return True     # dossiers de sessions partagés entre comptes (liens symboliques) : rien à copier
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target / f.name)
        (target / f.name).chmod(0o600)
    except OSError:
        return False
    return True


class Fleet:
    def __init__(self, settings: Settings, db: Database, journal: EventJournal):
        self.s, self.db, self.journal = settings, db, journal
        self.hub = NodeHub(self)

    # --- machines -------------------------------------------------------------
    def node(self, node_id: str | None) -> dict | None:
        r = self.db.one("SELECT * FROM nodes WHERE id=?", (node_id or LOCAL_NODE,))
        return dict(r) if r else None

    def node_out(self, r) -> dict:
        d = dict(r)
        d.pop("token_hash", None)
        d["info"] = json.loads(d.pop("info_json") or "{}")
        d["enabled"], d["sandbox"], d["full_access"] = bool(d["enabled"]), bool(d["sandbox"]), bool(d.get("full_access"))
        d["online"] = node_online(d)
        d["running"] = [dict(x) for x in self.db.all(
            "SELECT r.id, r.agent_id, a.name AS agent_name, r.account_id, r.project_id, r.started_at FROM runs r "
            "LEFT JOIN agents a ON a.id=r.agent_id WHERE COALESCE(r.node_id,?)=? AND r.status='running' ORDER BY r.started_at",
            (LOCAL_NODE, d["id"]))]
        d["queued"] = int(self.db.one("SELECT COUNT(*) AS n FROM runs WHERE COALESCE(node_id,?)=? AND status='queued'",
                                      (LOCAL_NODE, d["id"]))["n"])
        return d

    def nodes(self) -> list[dict]:
        return [self.node_out(r) for r in self.db.all("SELECT * FROM nodes ORDER BY kind='remote', created_at")]

    def create_node(self, name: str, max_parallel: int = 2) -> tuple[dict, str]:
        token = "roai_node_" + secrets.token_urlsafe(32)
        nid = new_id("node")
        self.db.execute("INSERT INTO nodes(id,name,kind,token_hash,token_hint,max_parallel,created_at) VALUES(?,?,?,?,?,?,?)",
                        (nid, name, "remote", hash_token(token), token[-4:], max_parallel, now_iso()))
        # chaque machine reçoit d'office un compte « default » : le compte déjà connecté dans son Claude Code
        self.create_account(nid, "default", "Compte de la machine", priority=50)
        self.journal.emit("fleet.node_created", payload={"node_id": nid, "name": name})
        return self.node_out(self.db.one("SELECT * FROM nodes WHERE id=?", (nid,))), token

    def rotate_token(self, nid: str) -> str:
        token = "roai_node_" + secrets.token_urlsafe(32)
        self.db.execute("UPDATE nodes SET token_hash=?, token_hint=? WHERE id=? AND kind='remote'", (hash_token(token), token[-4:], nid))
        return token

    def node_by_token(self, token: str) -> dict | None:
        if not token or not token.startswith("roai_node_") or len(token) > 200:
            return None
        r = self.db.one("SELECT * FROM nodes WHERE token_hash=? AND kind='remote'", (hash_token(token),))
        if not r or not r["enabled"]:
            return None
        return dict(r)

    def node_seen(self, nid: str, hello: dict | None = None) -> None:
        was = self.node(nid)
        self.db.execute("UPDATE nodes SET last_seen=? WHERE id=?", (now_iso(), nid))
        if hello:
            info = {k: hello.get(k) for k in ("cpu_percent", "mem_percent", "roots", "os", "full_access_ok") if k in hello}
            self.db.execute("UPDATE nodes SET hostname=?, platform=?, client_version=?, claude_version=?, sandbox=?, max_parallel=?, info_json=? WHERE id=?",
                            (str(hello.get("hostname") or "")[:80] or None, str(hello.get("platform") or "")[:20] or None,
                             str(hello.get("version") or "")[:20] or None, str(hello.get("claude_version") or "")[:40] or None,
                             1 if hello.get("sandbox") else 0, max(1, min(int(hello.get("max_parallel") or 2), 8)),
                             json.dumps(info)[:4000], nid))
        if was and not node_online(was):
            self.journal.emit("fleet.node_online", payload={"node_id": nid, "name": was["name"]})

    # --- comptes --------------------------------------------------------------
    def account(self, aid: str | None) -> dict | None:
        r = self.db.one("SELECT * FROM accounts WHERE id=?", (aid,)) if aid else None
        return dict(r) if r else None

    def account_out(self, r) -> dict:
        d = dict(r)
        d["enabled"] = bool(d["enabled"])
        d["limited"] = is_limited(d)
        d["running"] = int(self.db.one("SELECT COUNT(*) AS n FROM runs WHERE account_id=? AND status='running'", (d["id"],))["n"])
        n = self.db.one("SELECT name FROM nodes WHERE id=?", (d["node_id"],))
        d["node_name"] = n["name"] if n else None
        if d["node_id"] == LOCAL_NODE:
            d["login_command"] = "roai-login claude" if d["slug"] == "default" else f"roai-login claude {d['slug']}"
        else:
            d["login_command"] = "python roai_node.py login" + ("" if d["slug"] == "default" else f" {d['slug']}")
        return d

    def accounts(self, node_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM accounts", []
        if node_id:
            sql += " WHERE node_id=?"; args.append(node_id)
        sql += " ORDER BY node_id='node_local' DESC, node_id, priority, created_at"
        return [self.account_out(r) for r in self.db.all(sql, args)]

    def create_account(self, node_id: str, slug: str, label: str, priority: int = 100, max_parallel: int = 2) -> dict:
        if not SLUG_RE.match(slug):
            raise ValueError("identifiant de compte invalide (a-z, 0-9, -)")
        aid = new_id("acc")
        self.db.execute("INSERT INTO accounts(id,node_id,provider,slug,label,priority,max_parallel,created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (aid, node_id, "claude", slug, label, priority, max_parallel, now_iso()))
        return self.account_out(self.db.one("SELECT * FROM accounts WHERE id=?", (aid,)))

    def local_config_dir(self, acc: dict) -> Path:
        """Dossier de configuration Claude d'un compte du serveur. « default » = ~/.claude de l'utilisateur agent."""
        if acc["slug"] == "default":
            return self.s.agent_home / ".claude"
        return self.s.agent_home / ".roai-accounts" / acc["slug"]

    def local_env_dir(self, acc: dict) -> str | None:
        return None if acc["slug"] == "default" else str(self.local_config_dir(acc))

    def note_limit(self, aid: str, resets_at: str | None, window: str | None) -> None:
        until = _parse_iso(resets_at)
        now = datetime.now(timezone.utc)
        if not until or until <= now:
            until = now + timedelta(seconds=DEFAULT_LIMIT_S)
        acc = self.account(aid)
        self.db.execute("UPDATE accounts SET limited_until=?, limit_window=? WHERE id=?", (_iso(until), (window or "")[:30] or None, aid))
        if acc and not is_limited(acc):
            self.journal.emit("fleet.account_limited", payload={"account_id": aid, "label": acc["label"], "until": _iso(until), "window": window})

    def note_auth(self, aid: str, state: str, detail: str | None = None, plan: str | None = None) -> None:
        acc = self.account(aid)
        if not acc:
            return
        if state not in ("logged_in", "logged_out", "unknown"):
            state = "unknown"
        self.db.execute("UPDATE accounts SET auth_state=?, auth_detail=?, plan=COALESCE(?,plan), checked_at=? WHERE id=?",
                        (state, redact_text(detail or "", 200) or None, (plan or "")[:40] or None, now_iso(), aid))
        if acc["auth_state"] != state and acc["auth_state"] != "unknown":
            self.journal.emit("fleet.account_auth", payload={"account_id": aid, "label": acc["label"], "state": state})

    def note_used(self, aid: str, error: str | None = None) -> None:
        self.db.execute("UPDATE accounts SET last_used_at=?, last_error=? WHERE id=?", (now_iso(), redact_text(error or "", 300) or None, aid))

    def clear_limit(self, aid: str) -> None:
        self.db.execute("UPDATE accounts SET limited_until=NULL, limit_window=NULL WHERE id=?", (aid,))

    async def probe_local(self, acc: dict) -> dict:
        """`claude auth status` pour un compte du serveur (aucun fichier d'identifiants n'est lu)."""
        env = {"HOME": str(self.s.agent_home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
        d = self.local_env_dir(acc)
        if d:
            env["CLAUDE_CONFIG_DIR"] = d
        env = {k: v for k, v in env.items() if k not in FORBIDDEN_ENV}
        try:
            p = await asyncio.create_subprocess_exec(self.s.claude_bin, "auth", "status", env=env, stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 25)
            st = parse_claude_status(p.returncode or 0, out.decode("utf-8", "replace").strip())
        except (asyncio.TimeoutError, OSError) as e:
            st = {"state": "unknown", "detail": str(e)[:200], "plan": None}
        self.note_auth(acc["id"], st["state"], st.get("detail"), st.get("plan"))
        return st

    async def probe_all_local(self) -> None:
        for acc in self.db.all("SELECT * FROM accounts WHERE node_id=? AND enabled=1", (LOCAL_NODE,)):
            await self.probe_local(dict(acc))

    # --- choix du compte ------------------------------------------------------
    def pick_account(self, node_id: str, pref: str | None, busy: dict[str, int],
                     allowed: list[str] | None = None) -> tuple[dict | None, str]:
        """Compte Claude pour une exécution sur `node_id`, parmi les comptes autorisés pour l'agent (`allowed`, None = tous).
        - compte demandé (projet, conversation, agent, relais accepté) : pris tel quel, même en limite : aucun changement
          de compte silencieux ; s'il échoue, RO·AI propose un relais que l'utilisateur accepte ou non ;
        - sinon (« Automatique ») : le premier compte utilisable par priorité ; si aucun ne l'est, celui dont la limite se
          lève le plus tôt (l'échec reste explicite).
        Retourne (compte, raison) : « ok », « degraded », « busy » (tous occupés) ou « none » (aucun compte autorisé)."""
        rows = [dict(r) for r in self.db.all("SELECT * FROM accounts WHERE node_id=? AND provider='claude' AND enabled=1 ORDER BY priority, created_at", (node_id,))]
        if allowed is not None:
            rows = [a for a in rows if a["id"] in allowed]
        if not rows:
            return None, "none"
        free = lambda a: busy.get(a["id"], 0) < max(1, a["max_parallel"])  # noqa: E731
        chosen = next((a for a in rows if a["id"] == pref), None) if pref else None
        if chosen:
            return (chosen, "ok") if free(chosen) else (None, "busy")
        now = datetime.now(timezone.utc)
        usable = [a for a in rows if not is_limited(a, now) and a["auth_state"] != "logged_out"]
        if usable:
            ok = [a for a in usable if free(a)]
            return (ok[0], "ok") if ok else (None, "busy")
        a = sorted(rows, key=lambda a: a.get("limited_until") or "")[0]
        return (a, "degraded") if free(a) else (None, "busy")

    def alternatives(self, node_id: str, exclude: str, allowed: list[str] | None = None) -> list[dict]:
        """Comptes utilisables sur la machine, autorisés pour l'agent, autres que `exclude` : candidats d'un relais."""
        now = datetime.now(timezone.utc)
        out = []
        for r in self.db.all("SELECT * FROM accounts WHERE node_id=? AND provider='claude' AND enabled=1 AND id<>? ORDER BY priority, created_at",
                             (node_id, exclude)):
            a = dict(r)
            if (allowed is None or a["id"] in allowed) and not is_limited(a, now) and a["auth_state"] != "logged_out":
                out.append(a)
        return out

    def has_alternative(self, node_id: str, exclude: str, allowed: list[str] | None = None) -> bool:
        return bool(self.alternatives(node_id, exclude, allowed))


# ---------------------------------------------------------------------------
@dataclass
class RemoteRun:
    node_id: str
    run_id: str
    on_line: Callable[[str], None]
    cancel: asyncio.Event
    done: asyncio.Future
    started: float = field(default_factory=time.monotonic)
    delivered: bool = False


class NodeHub:
    """Files d'attente des machines distantes. Le serveur ne contacte jamais un PC : chaque `roai-node` vient chercher
    son travail (attente longue), renvoie la sortie du client officiel ligne à ligne, puis le résultat."""

    def __init__(self, fleet: Fleet):
        self.fleet = fleet
        self._jobs: dict[str, list[dict]] = {}
        self._wake: dict[str, asyncio.Event] = {}
        self._runs: dict[str, RemoteRun] = {}
        self._probe: set[str] = set()

    def request_probe(self, nid: str) -> None:
        """Demande au nœud de revérifier la connexion de ses comptes à son prochain appel."""
        self._probe.add(nid)
        self._event(nid).set()

    def take_probe(self, nid: str) -> bool:
        if nid in self._probe:
            self._probe.discard(nid)
            return True
        return False

    def tracks(self, nid: str, rid: str) -> bool:
        r = self._runs.get(rid)
        return bool(r and r.node_id == nid)

    def _event(self, nid: str) -> asyncio.Event:
        if nid not in self._wake:
            self._wake[nid] = asyncio.Event()
        return self._wake[nid]

    def running_on(self, nid: str) -> int:
        return sum(1 for r in self._runs.values() if r.node_id == nid)

    async def run(self, nid: str, job: dict, *, on_line: Callable[[str], None], cancel: asyncio.Event, timeout_s: int) -> ExecResult:
        loop = asyncio.get_running_loop()
        rr = RemoteRun(nid, job["run_id"], on_line, cancel, loop.create_future())
        self._runs[job["run_id"]] = rr
        self._jobs.setdefault(nid, []).append(job)
        self._event(nid).set()
        deadline = time.monotonic() + timeout_s + 90   # marge : mise en route et retour du résultat
        signalled = False
        try:
            while True:
                try:
                    return await asyncio.wait_for(asyncio.shield(rr.done), 2)
                except asyncio.TimeoutError:
                    pass
                if cancel.is_set() and not rr.delivered:
                    self._drop_job(nid, job["run_id"])
                    return ExecResult(returncode=-1, stderr_tail="", timed_out=False, cancelled=True)
                if cancel.is_set() and not signalled:
                    signalled = True
                    self._event(nid).set()      # l'annulation part avec la prochaine réponse au nœud
                node = self.fleet.node(nid)
                lost = not node or (not node_online(node) and time.monotonic() - rr.started > LOST_S)
                if lost or (signalled and time.monotonic() > deadline + 60):
                    self._drop_job(nid, job["run_id"])
                    if signalled:
                        return ExecResult(returncode=-1, stderr_tail="", timed_out=False, cancelled=True)
                    return ExecResult(returncode=-1, stderr_tail="Machine injoignable : connexion perdue (network)", timed_out=False, cancelled=False)
                if time.monotonic() > deadline and not cancel.is_set():
                    cancel.set()                # demande d'arrêt au nœud ; le résultat (timed_out) suit
                    signalled = True
                    self._event(nid).set()
        finally:
            self._runs.pop(job["run_id"], None)

    def _drop_job(self, nid: str, rid: str) -> None:
        self._jobs[nid] = [j for j in self._jobs.get(nid, []) if j["run_id"] != rid]

    async def poll(self, nid: str, wait_s: float) -> dict:
        ev = self._event(nid)
        if not self._jobs.get(nid) and not self._cancels(nid) and nid not in self._probe:
            ev.clear()
            try:
                await asyncio.wait_for(ev.wait(), wait_s)
            except asyncio.TimeoutError:
                pass
        jobs = self._jobs.pop(nid, [])
        for j in jobs:
            rr = self._runs.get(j["run_id"])
            if rr:
                rr.delivered = True
        return {"jobs": jobs, "cancel": self._cancels(nid)}

    def _cancels(self, nid: str) -> list[str]:
        return [r.run_id for r in self._runs.values() if r.node_id == nid and r.delivered and r.cancel.is_set()]

    def output(self, nid: str, rid: str, lines: list[str]) -> bool:
        rr = self._runs.get(rid)
        if not rr or rr.node_id != nid:
            return True     # exécution inconnue : le nœud doit l'arrêter
        for line in lines:
            try:
                rr.on_line(line)
            except Exception:  # noqa: BLE001
                pass
        return rr.cancel.is_set()

    def finish(self, nid: str, rid: str, body: dict[str, Any]) -> bool:
        rr = self._runs.get(rid)
        if not rr or rr.node_id != nid or rr.done.done():
            return False
        try:
            rc = int(body.get("returncode", -1))
        except (TypeError, ValueError):
            rc = -1
        rr.done.set_result(ExecResult(returncode=rc, stderr_tail=redact_text(str(body.get("stderr_tail") or ""), 8000),
                                      timed_out=bool(body.get("timed_out")), cancelled=bool(body.get("cancelled"))))
        return True
