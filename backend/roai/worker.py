"""File d'exécution : concurrence bornée (globale et par fournisseur), reprise au démarrage, annulation, approbation."""
from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Settings
from .db import Database, new_id, now_iso
from .events import EventJournal
from .executor import Executor
from .fleet import LOCAL_NODE, Fleet, migrate_session, node_online as node_online_row
from .providers import Adapter, ClaudeAdapter, CodexAdapter, RunContext
from .briefs import extract_brief
from .providers.claude import apply_memory_update
from .team import team_context
from .library import previous_report
from .providers.status import ProviderStatus
from .redact import redact_text

ADAPTERS: dict[str, type[Adapter]] = {"claude": ClaudeAdapter, "codex": CodexAdapter}
MAX_EVENTS_PER_RUN = 4000
PAUSED_MESSAGE = "Arrêt d'urgence actif : aucun nouveau lancement n'est possible."
MAX_HANDOFFS = 3   # relais successifs au plus pour une même demande
HANDOFF_PROMPT = ("[RO·AI] Le compte précédent a atteint sa limite d'usage au milieu de cette tâche ; tu reprends avec un autre "
                  "compte. Reprends exactement là où le travail s'est arrêté et termine ce qui était demandé.")


class PausedError(Exception):
    """Levée quand un lancement est demandé pendant un arrêt d'urgence."""


@dataclass
class Handle:
    task: asyncio.Task
    cancel: asyncio.Event
    provider: str
    node_id: str = LOCAL_NODE
    account_id: str | None = None


def conversation_kind(trigger: str | None, notify_target: str | None) -> str | None:
    """Échange en direct avec l'utilisateur : « discord » (/parler), « chat » (page Chat, réponses), sinon None (mission)."""
    if notify_target == "discord":
        return "discord"
    if notify_target == "chat" or trigger == "reply":
        return "chat"
    return None


def allowed_accounts(agent: dict) -> list[str] | None:
    """Comptes Claude autorisés pour l'agent (None = tous)."""
    v = (agent.get("config") or {}).get("allowed_accounts")
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else None


def agent_dict(row) -> dict[str, Any]:
    d = dict(row)
    d["avatar"] = json.loads(d.pop("avatar_json"))
    d["config"] = json.loads(d.pop("config_json"))
    d["enabled"] = bool(d["enabled"])
    return d


class Worker:
    def __init__(self, settings: Settings, db: Database, journal: EventJournal, executor: Executor, status: ProviderStatus,
                 fleet: Fleet | None = None):
        self.s, self.db, self.journal, self.executor, self.status = settings, db, journal, executor, status
        self.fleet = fleet or Fleet(settings, db, journal)
        self._waiting_note: set[str] = set()
        self._running: dict[str, Handle] = {}
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._control = db.kv_get("control", None) or {"paused": False, "since": None, "reason": None, "cancelled": None}

    # --- cycle de vie ---------------------------------------------------------
    async def start(self) -> None:
        await self.executor.stop_stale_units()
        self._recover()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        for h in list(self._running.values()):
            h.cancel.set()
        if self._running:
            await asyncio.wait([h.task for h in self._running.values()], timeout=20)

    def _recover(self) -> None:
        for r in self.db.all("SELECT * FROM runs WHERE status='running'"):
            self._finalize(r["id"], r["agent_id"], status="failed", error_class="transient",
                           error_message="Interrompue par le redémarrage du noyau", duration_ms=None)

    # --- arrêt d'urgence --------------------------------------------------------
    def is_paused(self) -> bool:
        return bool(self._control.get("paused"))

    def control(self) -> dict:
        c = self._control
        return {"paused": bool(c.get("paused")), "since": c.get("since"), "reason": c.get("reason"), "cancelled": c.get("cancelled")}

    def _save_control(self, **changes) -> None:
        self._control = {**self._control, **changes}
        self.db.kv_set("control", self._control)

    async def emergency_stop(self, reason: str | None = None) -> dict:
        """Bloque tout nouveau lancement PUIS annule ce qui est actif : en cours, en file, en attente d'approbation."""
        reason = redact_text((reason or "").strip(), 300) or None
        first = not self.is_paused()
        if first:
            self._save_control(paused=True, since=now_iso(), reason=reason, cancelled=0)
        n = 0
        for h in list(self._running.values()):  # exécutions en cours : arrêt du cgroup par l'exécuteur
            h.cancel.set()
            n += 1
        pending = self.db.all("SELECT id, agent_id FROM runs WHERE status IN ('queued','awaiting_approval')")
        for r in pending:
            cur = self.db.execute("UPDATE runs SET status='cancelled', finished_at=? WHERE id=? AND status IN ('queued','awaiting_approval')", (now_iso(), r["id"]))
            if cur.rowcount:
                self.journal.emit("run.cancelled", agent_id=r["agent_id"], run_id=r["id"], payload={"reason": "arrêt d'urgence"})
                n += 1
        await self.executor.stop_stale_units()  # filet de sécurité : plus aucune unité d'exécution ne doit survivre
        total = int(self._control.get("cancelled") or 0) + n
        self._save_control(cancelled=total)
        if first or n:
            self.journal.emit("system.emergency_stop", payload={"reason": reason or "", "cancelled": total})
        return self.control()

    def resume(self) -> dict:
        if self.is_paused():
            self._save_control(paused=False, since=None, reason=None, cancelled=None)
            self.journal.emit("system.resumed", payload={})
            self._wake.set()
        return self.control()

    @property
    def running_count(self) -> int:
        return len(self._running)

    def queue_depth(self) -> int:
        return int(self.db.one("SELECT COUNT(*) AS n FROM runs WHERE status='queued'")["n"])

    # --- création et décisions humaines --------------------------------------
    def create_run(self, agent, prompt: str, trigger: str, schedule_id: str | None = None, parent_run_id: str | None = None,
                   conversation_id: str | None = None, notify_target: str | None = None, *, node_id: str | None = None,
                   project_id: str | None = None, account_pref: str | None = None, handoff_from: str | None = None,
                   skip_approval: bool = False, force_approval: bool = False) -> dict:
        if self.is_paused():
            raise PausedError(PAUSED_MESSAGE)
        a = agent_dict(agent) if not isinstance(agent, dict) else agent
        if node_id is None and project_id is None:
            node_id, project_id = self.home_target(a)
        node_id = node_id or LOCAL_NODE
        if account_pref is None:
            account_pref = (a["config"] or {}).get("account_id")
        node_full = self.db.one("SELECT full_access FROM nodes WHERE id=?", (node_id,))
        need_ok = force_approval or (bool(a["config"].get("require_approval")) and not skip_approval and not (node_full and node_full["full_access"]))
        status = "awaiting_approval" if need_ok else "queued"
        rid = new_id("run")
        self.db.execute("INSERT INTO runs(id,agent_id,provider,status,trigger,prompt,created_at,schedule_id,parent_run_id,conversation_id,notify_target,"
                        "node_id,project_id,account_pref,handoff_from) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (rid, a["id"], a["provider"], status, trigger, prompt, now_iso(), schedule_id, parent_run_id, conversation_id, notify_target,
                         node_id, project_id, account_pref, handoff_from))
        preview = redact_text(prompt, 200)
        self.journal.emit("run.queued", agent_id=a["id"], run_id=rid, payload={"trigger": trigger, "prompt_preview": preview,
                                                                          "conversation": conversation_kind(trigger, notify_target),
                                                                          "node_id": node_id, "project_id": project_id})
        if need_ok:
            self.journal.emit("run.awaiting_approval", agent_id=a["id"], run_id=rid, payload={"prompt_preview": preview})
        else:
            self._wake.set()
        return dict(self.db.one("SELECT * FROM runs WHERE id=?", (rid,)))

    def home_target(self, a: dict) -> tuple[str | None, str | None]:
        """Machine et projet d'un agent lancé sans projet (page Chat, fiche agent, planning, Discord…).
        1. il est l'agent par défaut d'un projet sur une autre machine : ce projet ;
        2. sinon, ses comptes (autorisés + préféré) sont tous sur une même autre machine : le projet de cette
           machine où il est agent par défaut, ou son seul projet. Sinon : le serveur, comme avant."""
        own = self.db.one("SELECT id, node_id FROM projects WHERE agent_id=? AND node_id<>? ORDER BY created_at", (a["id"], LOCAL_NODE))
        if own:
            return own["node_id"], own["id"]
        cfg = a.get("config") or {}
        ids = set(allowed_accounts(a) or [])
        if isinstance(cfg.get("account_id"), str):
            ids.add(cfg["account_id"])
        if not ids:
            return None, None
        marks = ",".join("?" * len(ids))
        nodes = {r["node_id"] for r in self.db.all(f"SELECT node_id FROM accounts WHERE id IN ({marks})", tuple(ids))}
        if len(nodes) != 1 or LOCAL_NODE in nodes:
            return None, None
        nid = nodes.pop()
        projs = self.db.all("SELECT id FROM projects WHERE node_id=? ORDER BY created_at", (nid,))
        return (nid, projs[0]["id"]) if len(projs) == 1 else (None, None)

    def approve(self, run_id: str, account_id: str | None = None) -> bool:
        if self.is_paused():
            raise PausedError(PAUSED_MESSAGE)
        if account_id:   # relais accepté avec un compte choisi
            self.db.execute("UPDATE runs SET account_pref=? WHERE id=? AND status='awaiting_approval'", (account_id, run_id))
        cur = self.db.execute("UPDATE runs SET status='queued' WHERE id=? AND status='awaiting_approval'", (run_id,))
        if cur.rowcount:
            r = self.db.one("SELECT agent_id FROM runs WHERE id=?", (run_id,))
            self.journal.emit("run.approved", agent_id=r["agent_id"], run_id=run_id)
            self._wake.set()
        return bool(cur.rowcount)

    def reject(self, run_id: str) -> bool:
        cur = self.db.execute("UPDATE runs SET status='cancelled', finished_at=? WHERE id=? AND status='awaiting_approval'", (now_iso(), run_id))
        if cur.rowcount:
            r = self.db.one("SELECT agent_id FROM runs WHERE id=?", (run_id,))
            self.journal.emit("run.rejected", agent_id=r["agent_id"], run_id=run_id)
            self.journal.emit("run.cancelled", agent_id=r["agent_id"], run_id=run_id)
        return bool(cur.rowcount)

    def cancel(self, run_id: str) -> bool:
        h = self._running.get(run_id)
        if h:
            h.cancel.set()
            return True
        cur = self.db.execute("UPDATE runs SET status='cancelled', finished_at=? WHERE id=? AND status IN ('queued','awaiting_approval')",
                              (now_iso(), run_id))
        if cur.rowcount:
            r = self.db.one("SELECT agent_id FROM runs WHERE id=?", (run_id,))
            self.journal.emit("run.cancelled", agent_id=r["agent_id"], run_id=run_id)
        return bool(cur.rowcount)

    # --- boucle ---------------------------------------------------------------
    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), 3.0)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                while self._dispatch_one():
                    pass
            except Exception as e:  # noqa: BLE001
                self.journal.emit("system.notice", payload={"level": "error", "message": f"file d'exécution : {e}"})

    def _dispatch_one(self) -> bool:
        if self.is_paused():
            return False
        local = [h for h in self._running.values() if h.node_id == LOCAL_NODE]
        per: dict[str, int] = {}
        for h in local:
            per[h.provider] = per.get(h.provider, 0) + 1
        by_node: dict[str, int] = {}
        by_acc: dict[str, int] = {}
        for h in self._running.values():
            by_node[h.node_id] = by_node.get(h.node_id, 0) + 1
            if h.account_id:
                by_acc[h.account_id] = by_acc.get(h.account_id, 0) + 1
        for r in self.db.all("SELECT * FROM runs WHERE status='queued' ORDER BY created_at, rowid LIMIT 50"):
            if r["id"] in self._running:
                continue
            nid = r["node_id"] or LOCAL_NODE
            node = self.fleet.node(nid)
            if node is None:
                self._abort(r, "failed", "machine supprimée")
                continue
            if nid == LOCAL_NODE:
                if len(local) >= self.s.max_concurrency or per.get(r["provider"], 0) >= self.s.provider_limits.get(r["provider"], 1):
                    continue
            else:
                if r["provider"] != "claude":
                    self._abort(r, "failed", "seul Claude Code s'exécute sur les machines distantes")
                    continue
                if not node["enabled"] or not node_online_row(node):
                    self._note_waiting(r, f"en attente de la machine « {node['name']} » (hors ligne)")
                    continue
                if by_node.get(nid, 0) >= max(1, node["max_parallel"]):
                    continue
            ag = self.db.one("SELECT * FROM agents WHERE id=?", (r["agent_id"],))
            if ag is None:
                self._abort(r, "failed", "agent supprimé")
                continue
            account = None
            if r["provider"] == "claude":
                allowed = allowed_accounts(agent_dict(ag))
                account, why = self.fleet.pick_account(nid, r["account_pref"], by_acc, allowed)
                if why == "busy":
                    self._note_waiting(r, "en attente d'un compte Claude libre")
                    continue
                if account is None and (nid != LOCAL_NODE or allowed is not None):
                    self._abort(r, "auth_expired", f"aucun compte Claude {'autorisé pour cet agent' if allowed is not None else 'déclaré'} "
                                                   f"sur la machine « {node['name']} »")
                    continue
            cancel = asyncio.Event()
            self.db.execute("UPDATE runs SET status='running', started_at=?, node_id=?, account_id=? WHERE id=?",
                            (now_iso(), nid, account["id"] if account else None, r["id"]))
            self._waiting_note.discard(r["id"])
            resume, prev_acc = None, None
            src = r["parent_run_id"]
            if src:
                p = self.db.one("SELECT session_id, account_id FROM runs WHERE id=?", (src,))
                resume = p["session_id"] if p else None
                prev_acc = p["account_id"] if p else None
            task = asyncio.create_task(self._execute(r["id"], agent_dict(ag), r["prompt"], cancel, resume,
                                                     node=node, account=account, prev_account_id=prev_acc, row=dict(r)))
            self._running[r["id"]] = Handle(task, cancel, r["provider"], nid, account["id"] if account else None)
            return True
        return False

    def _abort(self, r, cls: str, msg: str) -> None:
        cur = self.db.execute("UPDATE runs SET status='failed', error_class=?, error_message=?, finished_at=? WHERE id=? AND status='queued'",
                              (cls, msg, now_iso(), r["id"]))
        if cur.rowcount:
            self.journal.emit("run.failed", agent_id=r["agent_id"], run_id=r["id"], payload={"error_class": cls, "error_message": msg, "duration_ms": None})

    def _note_waiting(self, r, why: str) -> None:
        if r["id"] not in self._waiting_note:
            self._waiting_note.add(r["id"])
            self.journal.emit("run.waiting", agent_id=r["agent_id"], run_id=r["id"], payload={"reason": why})

    # --- exécution d'un run ---------------------------------------------------
    async def _execute(self, run_id: str, agent: dict, prompt: str, cancel: asyncio.Event, resume: str | None = None, *,
                       node: dict | None = None, account: dict | None = None, prev_account_id: str | None = None,
                       row: dict | None = None) -> None:
        t0 = asyncio.get_event_loop().time()
        aid = agent["id"]
        count = 0
        node = node or {"id": LOCAL_NODE, "kind": "local", "sandbox": 1, "name": "Serveur"}
        remote = node["kind"] != "local"
        row = row or {}
        acc_id = account["id"] if account else None
        last_limit: dict = {}

        def emit(type_: str, payload: dict | None = None) -> None:
            nonlocal count
            count += 1
            if count <= MAX_EVENTS_PER_RUN:
                self.journal.emit(type_, agent_id=aid, run_id=run_id, payload=payload)

        try:
            self.db.execute("UPDATE runs SET started_at=? WHERE id=?", (now_iso(), run_id))
            emit("run.started", {"provider": agent["provider"], "model": agent.get("model"), "node_id": node["id"], "node_name": node["name"],
                                 "full_access": bool(node.get("full_access")),
                                 "account_id": acc_id, "account_label": account["label"] if account else None})
            # --- connexion du compte ---------------------------------------------------------
            if remote:
                if account and account["auth_state"] == "logged_out":
                    return self._fail(run_id, aid, "auth_expired", f"Le compte « {account['label']} » n'est pas connecté sur {node['name']}", t0, row, node, account)
            elif account and account["slug"] != "default":
                st = await self.fleet.probe_local(account)
                if st["state"] == "logged_out":
                    return self._fail(run_id, aid, "auth_expired", f"Le compte « {account['label']} » n'est pas connecté : roai-login claude {account['slug']}", t0, row, node, account)
            else:
                info = await self.status.refresh(agent["provider"])
                if account:
                    self.fleet.note_auth(account["id"], info["auth"]["state"], info["auth"].get("detail"), info["auth"].get("plan"))
                if not info["installed"]:
                    return self._fail(run_id, aid, "failed", f"Client {info['name']} non installé", t0)
                if info["auth"]["state"] == "logged_out":
                    return self._fail(run_id, aid, "auth_expired", f"{info['name']} n'est pas connecté : connectez-vous en SSH (voir Fournisseurs)", t0, row, node, account)
            adapter = ADAPTERS[agent["provider"]]()
            project = self.db.one("SELECT * FROM projects WHERE id=?", (row["project_id"],)) if row.get("project_id") else None
            if remote:
                if not project:
                    return self._fail(run_id, aid, "failed", "Une machine distante n'exécute que des projets déclarés (pièce / projet)", t0)
                cwd: Path = Path(project["path"])
                run_dir = Path("{RUN_DIR}")
            else:
                if project:
                    cwd = Path(project["path"])
                    if not cwd.is_dir():
                        return self._fail(run_id, aid, "failed", f"Dossier du projet introuvable sur le serveur : {project['path']}", t0)
                else:
                    cwd = self.s.workspace_dir / agent["slug"]
                    cwd.mkdir(parents=True, exist_ok=True)
                run_dir = self.s.data_dir / "runs" / run_id
                run_dir.mkdir(parents=True, exist_ok=True)
            timeout_s = int((agent["config"] or {}).get("max_runtime_s") or self.s.default_timeout_s)
            binp = self.s.claude_bin if agent["provider"] == "claude" else self.s.codex_bin
            if (agent["config"] or {}).get("team_context"):
                # conscience d'équipe : contexte réel (hiérarchie, collègues, journal, fil) ajouté à la mission de cette exécution
                try:
                    block = team_context(self.db, agent)
                    agent = {**agent, "mission": ((agent.get("mission") or "").rstrip() + "\n\n" + block).strip()}
                except Exception:  # noqa: BLE001 — sans contexte plutôt que sans exécution
                    pass
            if (agent["config"] or {}).get("recall_previous", True) and not resume:
                # bibliothèque : le rapport précédent de la même série, pour ne pas se répéter et signaler ce qui a changé
                try:
                    prev = previous_report(self.db, run_id, aid)
                    if prev:
                        agent = {**agent, "mission": ((agent.get("mission") or "").rstrip() + "\n\n" + prev).strip()}
                except Exception:  # noqa: BLE001
                    pass
            # --- reprise d'une session ouverte sous un autre compte (relais, réponse après relais) ------------------
            migrate = None
            fallback = None
            prev_acc = self.fleet.account(prev_account_id) if prev_account_id else None
            if resume and account and prev_acc and prev_acc["id"] != account["id"]:
                fallback = self._fallback_prompt(row, prompt)
                if prev_acc["node_id"] != node["id"]:
                    resume, prompt = None, fallback
                elif remote:
                    migrate = {"from_account": prev_acc["slug"], "session_id": resume}
                elif not migrate_session(self.fleet.local_config_dir(prev_acc), self.fleet.local_config_dir(account), resume):
                    resume, prompt = None, fallback
            full = bool(node.get("full_access"))
            if full:
                # machine en accès complet : mode libre imposé (aucune sandbox, aucune liste d'outils, pas d'approbation)
                agent = {**agent, "config": {**(agent["config"] or {}), "unrestricted": True, "autonomous": True, "lean": False}}
            ctx = RunContext(run_id, agent, prompt, cwd, run_dir, timeout_s, self.s.agent_home, binp, resume_session=resume,
                             config_dir=None if remote or not account else self.fleet.local_env_dir(account),
                             remote=remote, sandbox=bool(node.get("sandbox")) and not full)
            cmd = adapter.build(ctx)
            cmd.full_access = full
            if full:
                cmd.hide = []
            if not remote:
                if account and not full:   # un compte ne voit pas les dossiers de configuration des autres comptes
                    cmd.hide += [str(self.fleet.local_config_dir(o)) for o in self.fleet.accounts(LOCAL_NODE) if o["id"] != account["id"]]
                for p, content in cmd.files.items():
                    p.write_text(content, encoding="utf-8")
                    p.chmod(0o600)

            model_seen = False

            def note_model(m: str | None) -> None:
                nonlocal model_seen
                if m and not model_seen:
                    model_seen = True
                    self.db.execute("UPDATE runs SET model=? WHERE id=?", (m, run_id))
                    emit("run.model", {"model": m})

            def on_line(line: str) -> None:
                for typ, payload in adapter.parse(line):
                    if typ == "run.model":
                        note_model(payload.get("model"))
                        continue
                    if not model_seen and typ in ("run.message", "tool.call") and adapter.session_id and not remote:
                        note_model(adapter.resolve_model(self.s.agent_home))
                    if typ == "run.session":
                        self.db.execute("UPDATE runs SET session_id=? WHERE id=?", (payload["session_id"], run_id))
                    if typ == "run.rate_limit":
                        if not account or (account["slug"] == "default" and not remote):
                            self.status.note_rate_limit(agent["provider"], payload.get("status", ""), payload.get("resets_at"),
                                                        payload.get("window"), payload.get("used_percent"))
                        if payload.get("status") in ("rejected", "limited", "exceeded"):
                            last_limit.update(payload)
                        payload = {**payload, "account_id": acc_id}
                    emit(typ, payload)

            if remote:
                job = {"run_id": run_id, "argv": cmd.argv[1:], "stdin": cmd.stdin, "cwd": str(project["path"]),
                       "account": account["slug"] if account else "default", "timeout_s": timeout_s,
                       "files": {str(p).replace("{RUN_DIR}", "").lstrip("/\\"): c for p, c in cmd.files.items()},
                       "migrate": migrate, "fallback_stdin": fallback, "full_access": full}
                res = await self.fleet.hub.run(node["id"], job, on_line=on_line, cancel=cancel, timeout_s=timeout_s)
            else:
                res = await self.executor.run(cmd, unit=f"roai-run-{run_id}", cwd=cwd, timeout_s=timeout_s, on_line=on_line, cancel=cancel)
            if not model_seen and not remote:
                note_model(adapter.resolve_model(self.s.agent_home))
            try:  # Codex : limites lues dans son fichier de session (jamais bloquant pour l'exécution)
                if not remote:
                    for lim in adapter.resolve_rate_limits(self.s.agent_home):
                        self.status.note_rate_limit(agent["provider"], lim["status"], lim["resets_at"], lim["window"], lim["used_percent"])
                        emit("run.rate_limit", lim)
            except Exception:  # noqa: BLE001
                pass
            out = adapter.finish(res.returncode, res.stderr_tail, res.timed_out, res.cancelled)
            dur = int((asyncio.get_event_loop().time() - t0) * 1000)
            result_text = out.result_text
            if out.status == "succeeded" and agent["provider"] == "claude" and not remote:
                # mode léger avec fichier mémoire : RO·AI enregistre la mise à jour renvoyée dans la réponse
                result_text, wrote = apply_memory_update(cwd, agent["config"] or {}, result_text)
                if wrote is not None:
                    emit("agent.memory", {"file": (agent["config"] or {}).get("memory_file"), "bytes": wrote})
            if out.status == "succeeded" and (agent["config"] or {}).get("discord_brief"):
                # résumé Discord marqué par l'agent : retiré du résultat, envoyé seul par le service Discord
                result_text, brief = extract_brief(result_text)
                if brief:
                    emit("discord.brief", {"text": brief})
            self._finalize(run_id, aid, status=out.status, error_class=out.error_class, error_message=out.error_message,
                           duration_ms=dur, num_turns=out.num_turns, cost=out.cost_usd_estimate, usage=out.usage,
                           result_text=result_text, session_id=out.session_id)
            self._after_account(run_id, row, node, account, out.status, out.error_class, out.error_message, last_limit)
        except Exception as e:  # noqa: BLE001
            self._fail(run_id, aid, "failed", f"erreur interne : {type(e).__name__}: {e}", t0)
        finally:
            self._running.pop(run_id, None)
            if not remote:
                shutil.rmtree(self.s.data_dir / "runs" / run_id, ignore_errors=True)
            self._wake.set()

    # --- comptes : limites, connexion, passage de relais ------------------------------------------------------
    def _fallback_prompt(self, row: dict, prompt: str) -> str:
        """Quand la session ne peut pas suivre (autre machine, fichier introuvable) : la demande d'origine, précédée de
        l'historique de la conversation connu de RO·AI."""
        origin = row
        while origin.get("handoff_from"):
            o = self.db.one("SELECT * FROM runs WHERE id=?", (origin["handoff_from"],))
            if not o:
                break
            origin = dict(o)
        ask = origin.get("prompt") or prompt
        conv = origin.get("conversation_id")
        parts = []
        if conv:
            for r in self.db.all("SELECT prompt, result_text, trigger FROM runs WHERE (conversation_id=? OR id=?) AND status='succeeded' "
                                 "AND created_at<? ORDER BY created_at", (conv, conv, origin.get("created_at") or now_iso())):
                parts.append(f"Utilisateur : {redact_text(r['prompt'], 2000)}\nAssistant : {redact_text(r['result_text'] or '', 3000)}")
        if not parts:
            return ask
        hist = "\n\n".join(parts[-8:])
        return (f"[RO·AI] Reprise d'une conversation commencée avec un autre compte. Historique :\n\n{hist}\n\n"
                f"Nouveau message de l'utilisateur :\n{ask}")

    def _after_account(self, run_id: str, row: dict, node: dict, account: dict | None, status: str, cls: str | None,
                       msg: str | None, last_limit: dict) -> None:
        if not account:
            return
        self.fleet.note_used(account["id"], msg if status == "failed" else None)
        if status != "failed" or cls not in ("rate_limited", "auth_expired"):
            if status == "succeeded" and account.get("limited_until"):
                self.fleet.clear_limit(account["id"])
            return
        if cls == "rate_limited":
            self.fleet.note_limit(account["id"], last_limit.get("resets_at"), last_limit.get("window"))
        else:
            self.fleet.note_auth(account["id"], "logged_out", msg)
        self._handoff(run_id, row, node, account, cls)

    def _handoff(self, run_id: str, row: dict, node: dict, account: dict, cls: str) -> None:
        """Propose un relais : une exécution « Relais de compte » en attente d'approbation. L'utilisateur l'accepte en
        choisissant le compte (parmi ceux autorisés pour l'agent) ou la refuse. Rien ne part sans son accord."""
        if self.is_paused():
            return
        failed = self.db.one("SELECT * FROM runs WHERE id=?", (run_id,))
        ag = self.db.one("SELECT * FROM agents WHERE id=?", (failed["agent_id"],)) if failed else None
        if not failed or not ag:
            return
        choices = self.fleet.alternatives(node["id"], account["id"], allowed_accounts(agent_dict(ag)))
        if not choices:
            return
        depth, cur = 0, row
        while cur.get("handoff_from") and depth <= MAX_HANDOFFS:
            depth += 1
            p = self.db.one("SELECT handoff_from FROM runs WHERE id=?", (cur["handoff_from"],))
            cur = dict(p) if p else {}
        if depth >= MAX_HANDOFFS:
            return
        chat = conversation_kind(failed["trigger"], failed["notify_target"]) is not None
        conv = failed["conversation_id"] or (failed["id"] if chat else None)
        if conv and not failed["conversation_id"]:
            self.db.execute("UPDATE runs SET conversation_id=? WHERE id=?", (conv, run_id))
        has_session = bool(failed["session_id"])
        new = self.create_run(ag, HANDOFF_PROMPT if has_session else failed["prompt"], "handoff",
                              schedule_id=failed["schedule_id"],
                              parent_run_id=run_id if has_session else failed["parent_run_id"],
                              conversation_id=conv, notify_target=failed["notify_target"], node_id=node["id"],
                              project_id=failed["project_id"], account_pref=None, handoff_from=run_id, force_approval=True)
        reason = "limite d'usage atteinte" if cls == "rate_limited" else "compte déconnecté"
        self.journal.emit("run.handoff", agent_id=failed["agent_id"], run_id=run_id,
                          payload={"to_run_id": new["id"], "from_account_id": account["id"], "from_account": account["label"],
                                   "reason": reason, "node_id": node["id"], "proposed": True,
                                   "choices": [{"id": c["id"], "label": c["label"]} for c in choices]})

    def _fail(self, run_id: str, aid: str, cls: str, msg: str, t0: float, row: dict | None = None, node: dict | None = None,
              account: dict | None = None) -> None:
        dur = int((asyncio.get_event_loop().time() - t0) * 1000)
        self._finalize(run_id, aid, status="failed", error_class=cls, error_message=msg, duration_ms=dur)
        if row is not None and node is not None and account is not None:
            self._after_account(run_id, row, node, account, "failed", cls, msg, {})

    def _finalize(self, run_id: str, aid: str, *, status: str, error_class: str | None = None, error_message: str | None = None,
                  duration_ms: int | None = None, num_turns: int | None = None, cost: float | None = None,
                  usage: dict | None = None, result_text: str | None = None, session_id: str | None = None) -> None:
        self.db.execute(
            "UPDATE runs SET status=?, finished_at=?, duration_ms=?, error_class=?, error_message=?, num_turns=?, cost_usd_estimate=?, "
            "input_tokens=?, output_tokens=?, result_text=?, session_id=COALESCE(?, session_id) WHERE id=?",
            (status, now_iso(), duration_ms, error_class, redact_text(error_message or "", 1000) or None, num_turns, cost,
             (usage or {}).get("input_tokens"), (usage or {}).get("output_tokens"),
             redact_text(result_text, 20000) if result_text else None, session_id, run_id))
        if status == "succeeded":
            self.journal.emit("run.succeeded", agent_id=aid, run_id=run_id,
                              payload={"duration_ms": duration_ms, "num_turns": num_turns, "cost_usd_estimate": cost,
                                       "result_preview": redact_text(result_text or "", 400)})
        elif status == "cancelled":
            self.journal.emit("run.cancelled", agent_id=aid, run_id=run_id)
        else:
            self.journal.emit("run.failed", agent_id=aid, run_id=run_id,
                              payload={"error_class": error_class, "error_message": error_message, "duration_ms": duration_ms})
