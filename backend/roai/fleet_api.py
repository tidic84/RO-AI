"""API de la flotte : machines, comptes Claude, pièces et projets, et protocole des machines distantes (`roai-node`).

Le protocole des machines (`/api/node-agent/*`) n'utilise pas la session web : chaque machine présente sa clé
(`Authorization: Bearer roai_node_…`), vérifiée ici par empreinte. Le serveur web le relaie sous `/node/*`."""
from __future__ import annotations

import json
import re
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from .config import Settings
from .db import Database, new_id, now_iso
from .events import EventJournal
from .fleet import LOCAL_NODE, Fleet, node_online
from .models import AccountIn, AccountUpdateIn, NodeIn, ProjectConversationIn, ProjectIn, RoomIn
from .worker import Worker, agent_dict, allowed_accounts

POLL_WAIT_S = 25
PROJECT_AGENT_SLUG = "assistant-projets"
PROJECT_AGENT = {
    "name": "Assistant projets", "description": "Agent par défaut des conversations ouvertes depuis une pièce / un projet.",
    "mission": "Tu es l'assistant de développement du propriétaire. Tu travailles dans le dossier du projet ouvert. Réponds en français.",
    "department": "Développement",
    "config": {"allowed_tools": ["Read", "Grep", "Glob", "Edit", "Write", "MultiEdit"], "permission_mode": "acceptEdits",
               "max_runtime_s": 1800, "recall_previous": False},
}


def register_fleet(app: FastAPI, s: Settings, db: Database, journal: EventJournal, worker: Worker, fleet: Fleet, run_out) -> None:

    # --- machines ---------------------------------------------------------------------------------
    def _node(nid: str) -> dict:
        n = fleet.node(nid)
        if not n:
            raise HTTPException(404, "machine introuvable")
        return n

    @app.get("/api/fleet")
    def fleet_view():
        return {"nodes": fleet.nodes(), "accounts": fleet.accounts()}

    @app.post("/api/nodes", status_code=201)
    def node_create(b: NodeIn):
        if db.one("SELECT 1 FROM nodes WHERE name=?", (b.name,)):
            raise HTTPException(409, "une machine porte déjà ce nom")
        node, token = fleet.create_node(b.name)
        return {"node": node, "token": token}

    @app.put("/api/nodes/{nid}")
    def node_update(nid: str, b: NodeIn):
        _node(nid)
        if db.one("SELECT 1 FROM nodes WHERE name=? AND id<>?", (b.name, nid)):
            raise HTTPException(409, "une machine porte déjà ce nom")
        old = _node(nid)
        db.execute("UPDATE nodes SET name=?, enabled=? WHERE id=?", (b.name, 1 if (b.enabled or nid == LOCAL_NODE) else 0, nid))
        if b.full_access is not None and bool(b.full_access) != bool(old.get("full_access")):
            db.execute("UPDATE nodes SET full_access=? WHERE id=?", (1 if b.full_access else 0, nid))
            msg = (f"Accès complet ACTIVÉ sur « {b.name} » : exécutions sans sandbox, sans approbation ni restriction d'outils."
                   if b.full_access else f"Accès complet désactivé sur « {b.name} » : les réglages de chaque agent s'appliquent de nouveau.")
            journal.emit("system.notice", payload={"level": "warn" if b.full_access else "info", "message": msg})
            journal.emit("fleet.node_access", payload={"node_id": nid, "full_access": bool(b.full_access)})
        return fleet.node_out(db.one("SELECT * FROM nodes WHERE id=?", (nid,)))

    @app.post("/api/nodes/{nid}/token")
    def node_token(nid: str):
        if _node(nid)["kind"] != "remote":
            raise HTTPException(409, "le serveur n'a pas de clé de machine")
        token = fleet.rotate_token(nid)
        journal.emit("fleet.node_token", payload={"node_id": nid})
        return {"token": token}

    @app.delete("/api/nodes/{nid}", status_code=204)
    def node_delete(nid: str):
        n = _node(nid)
        if n["kind"] == "local":
            raise HTTPException(409, "le serveur ne peut pas être supprimé")
        if db.one("SELECT 1 FROM runs WHERE node_id=? AND status IN ('running','queued','awaiting_approval')", (nid,)):
            raise HTTPException(409, "des exécutions sont en cours ou en file sur cette machine")
        db.execute("DELETE FROM nodes WHERE id=?", (nid,))
        journal.emit("fleet.node_deleted", payload={"node_id": nid, "name": n["name"]})

    # --- comptes ----------------------------------------------------------------------------------
    def _acc(aid: str) -> dict:
        a = fleet.account(aid)
        if not a:
            raise HTTPException(404, "compte introuvable")
        return a

    @app.get("/api/accounts")
    def accounts_list(node_id: str | None = None):
        return fleet.accounts(node_id)

    @app.post("/api/accounts", status_code=201)
    def account_create(b: AccountIn):
        _node(b.node_id)
        if db.one("SELECT 1 FROM accounts WHERE node_id=? AND provider='claude' AND slug=?", (b.node_id, b.slug)):
            raise HTTPException(409, "cet identifiant de compte existe déjà sur cette machine")
        a = fleet.create_account(b.node_id, b.slug, b.label, b.priority, b.max_parallel)
        if not b.enabled:
            db.execute("UPDATE accounts SET enabled=0 WHERE id=?", (a["id"],))
        journal.emit("fleet.account_created", payload={"account_id": a["id"], "label": b.label, "node_id": b.node_id})
        return fleet.account_out(db.one("SELECT * FROM accounts WHERE id=?", (a["id"],)))

    @app.put("/api/accounts/{aid}")
    def account_update(aid: str, b: AccountUpdateIn):
        _acc(aid)
        db.execute("UPDATE accounts SET label=?, priority=?, max_parallel=?, enabled=? WHERE id=?",
                   (b.label, b.priority, b.max_parallel, 1 if b.enabled else 0, aid))
        worker._wake.set()
        return fleet.account_out(db.one("SELECT * FROM accounts WHERE id=?", (aid,)))

    @app.delete("/api/accounts/{aid}", status_code=204)
    def account_delete(aid: str):
        a = _acc(aid)
        if aid == "acc_default":
            raise HTTPException(409, "le compte principal du serveur ne peut pas être supprimé (désactivez-le)")
        if db.one("SELECT 1 FROM runs WHERE account_id=? AND status='running'", (aid,)):
            raise HTTPException(409, "une exécution utilise ce compte")
        db.execute("DELETE FROM accounts WHERE id=?", (aid,))
        journal.emit("fleet.account_deleted", payload={"account_id": aid, "label": a["label"]})

    @app.post("/api/accounts/{aid}/refresh")
    async def account_refresh(aid: str):
        a = _acc(aid)
        if a["node_id"] == LOCAL_NODE:
            await fleet.probe_local(a)
        else:
            fleet.hub.request_probe(a["node_id"])
        return fleet.account_out(db.one("SELECT * FROM accounts WHERE id=?", (aid,)))

    @app.post("/api/accounts/{aid}/clear-limit")
    def account_clear_limit(aid: str):
        _acc(aid)
        fleet.clear_limit(aid)
        worker._wake.set()
        return fleet.account_out(db.one("SELECT * FROM accounts WHERE id=?", (aid,)))

    # --- pièces et projets ------------------------------------------------------------------------
    def project_out(r) -> dict:
        d = dict(r)
        n = fleet.node(d["node_id"])
        d["node_name"] = n["name"] if n else None
        d["node_online"] = bool(n and node_online(n))
        a = db.one("SELECT name FROM agents WHERE id=?", (d["agent_id"],)) if d["agent_id"] else None
        d["agent_name"] = a["name"] if a else None
        d["active_runs"] = int(db.one("SELECT COUNT(*) AS n FROM runs WHERE project_id=? AND status IN ('running','queued','awaiting_approval')",
                                      (d["id"],))["n"])
        last = db.one("SELECT created_at FROM runs WHERE project_id=? ORDER BY created_at DESC LIMIT 1", (d["id"],))
        d["last_activity"] = last["created_at"] if last else None
        return d

    @app.get("/api/rooms")
    def rooms_list():
        rooms = []
        for r in db.all("SELECT * FROM rooms ORDER BY position, created_at"):
            d = dict(r)
            d["projects"] = [project_out(p) for p in db.all("SELECT * FROM projects WHERE room_id=? ORDER BY name", (d["id"],))]
            rooms.append(d)
        return rooms

    def _room(rid: str) -> dict:
        r = db.one("SELECT * FROM rooms WHERE id=?", (rid,))
        if not r:
            raise HTTPException(404, "pièce introuvable")
        return dict(r)

    @app.post("/api/rooms", status_code=201)
    def room_create(b: RoomIn):
        rid = new_id("room")
        pos = b.position or int(db.one("SELECT COALESCE(MAX(position),0)+1 AS n FROM rooms")["n"])
        db.execute("INSERT INTO rooms(id,name,color,position,created_at) VALUES(?,?,?,?,?)", (rid, b.name, b.color, pos, now_iso()))
        journal.emit("fleet.room_created", payload={"room_id": rid, "name": b.name})
        return {**_room(rid), "projects": []}

    @app.put("/api/rooms/{rid}")
    def room_update(rid: str, b: RoomIn):
        _room(rid)
        db.execute("UPDATE rooms SET name=?, color=?, position=? WHERE id=?", (b.name, b.color, b.position, rid))
        return _room(rid)

    @app.delete("/api/rooms/{rid}", status_code=204)
    def room_delete(rid: str):
        _room(rid)
        db.execute("DELETE FROM rooms WHERE id=?", (rid,))

    def _check_project(b: ProjectIn) -> None:
        _room(b.room_id)
        _node(b.node_id)
        if b.agent_id:
            ag = db.one("SELECT provider FROM agents WHERE id=?", (b.agent_id,))
            if not ag:
                raise HTTPException(422, "agent introuvable")
            if b.node_id != LOCAL_NODE and ag["provider"] != "claude":
                raise HTTPException(422, "seuls les agents Claude s'exécutent sur une machine distante")
        if b.account_id:
            a = fleet.account(b.account_id)
            if not a or a["node_id"] != b.node_id:
                raise HTTPException(422, "ce compte n'est pas déclaré sur la machine du projet")
        if b.node_id == LOCAL_NODE and b.path.startswith("~"):
            raise HTTPException(422, "sur le serveur, indiquez un chemin absolu")

    def _project(pid: str) -> dict:
        r = db.one("SELECT * FROM projects WHERE id=?", (pid,))
        if not r:
            raise HTTPException(404, "projet introuvable")
        return dict(r)

    @app.post("/api/projects", status_code=201)
    def project_create(b: ProjectIn):
        _check_project(b)
        pid = new_id("proj")
        db.execute("INSERT INTO projects(id,room_id,name,description,node_id,path,agent_id,account_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (pid, b.room_id, b.name, b.description, b.node_id, b.path, b.agent_id, b.account_id, now_iso()))
        journal.emit("fleet.project_created", payload={"project_id": pid, "name": b.name, "node_id": b.node_id})
        return project_out(db.one("SELECT * FROM projects WHERE id=?", (pid,)))

    @app.put("/api/projects/{pid}")
    def project_update(pid: str, b: ProjectIn):
        _project(pid)
        _check_project(b)
        db.execute("UPDATE projects SET room_id=?, name=?, description=?, node_id=?, path=?, agent_id=?, account_id=? WHERE id=?",
                   (b.room_id, b.name, b.description, b.node_id, b.path, b.agent_id, b.account_id, pid))
        return project_out(db.one("SELECT * FROM projects WHERE id=?", (pid,)))

    @app.delete("/api/projects/{pid}", status_code=204)
    def project_delete(pid: str):
        _project(pid)
        if db.one("SELECT 1 FROM runs WHERE project_id=? AND status IN ('running','queued','awaiting_approval')", (pid,)):
            raise HTTPException(409, "des exécutions de ce projet sont en cours")
        db.execute("DELETE FROM projects WHERE id=?", (pid,))

    @app.get("/api/projects/{pid}/runs")
    def project_runs(pid: str):
        _project(pid)
        rows = db.all("SELECT r.*, a.name AS agent_name FROM runs r LEFT JOIN agents a ON a.id=r.agent_id WHERE r.project_id=? "
                      "ORDER BY r.created_at DESC LIMIT 100", (pid,))
        return [run_out(r, r["agent_name"] or "(supprimé)") for r in rows]

    def _project_agent() -> Any:
        ag = db.one("SELECT * FROM agents WHERE slug=?", (PROJECT_AGENT_SLUG,))
        if ag:
            return ag
        aid = new_id("agt")
        ts = now_iso()
        db.execute("INSERT INTO agents(id,slug,name,description,provider,model,mission,default_prompt,department,domain,avatar_json,enabled,config_json,created_at,updated_at) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (aid, PROJECT_AGENT_SLUG, PROJECT_AGENT["name"], PROJECT_AGENT["description"], "claude", None, PROJECT_AGENT["mission"], "",
                    PROJECT_AGENT["department"], s.domain, json.dumps({"sprite": 2}), 1, json.dumps(PROJECT_AGENT["config"]), ts, ts))
        journal.emit("agent.created", agent_id=aid, payload={"name": PROJECT_AGENT["name"], "auto": True})
        return db.one("SELECT * FROM agents WHERE id=?", (aid,))

    @app.post("/api/projects/{pid}/conversations", status_code=202)
    def project_conversation(pid: str, b: ProjectConversationIn):
        p = _project(pid)
        agent_id = b.agent_id or p["agent_id"]
        ag = db.one("SELECT * FROM agents WHERE id=?", (agent_id,)) if agent_id else _project_agent()
        if not ag:
            raise HTTPException(422, "agent introuvable")
        if not ag["enabled"]:
            raise HTTPException(409, "agent désactivé")
        if p["node_id"] != LOCAL_NODE and ag["provider"] != "claude":
            raise HTTPException(422, "seuls les agents Claude s'exécutent sur une machine distante")
        allowed = allowed_accounts(agent_dict(ag))
        acc = b.account_id or p["account_id"]
        if acc:
            a = fleet.account(acc)
            if not a or a["node_id"] != p["node_id"]:
                raise HTTPException(422, "ce compte n'est pas déclaré sur la machine du projet")
            if allowed is not None and acc not in allowed:
                if b.account_id:
                    raise HTTPException(422, "ce compte n'est pas autorisé pour cet agent")
                acc = None   # compte par défaut du projet non autorisé pour cet agent : choix automatique parmi les siens
        run = worker.create_run(ag, b.prompt, "manual", notify_target="chat", node_id=p["node_id"], project_id=pid, account_pref=acc)
        return run_out(run, ag["name"])

    # --- protocole des machines distantes ---------------------------------------------------------
    def _auth_node(req: Request) -> dict:
        h = req.headers.get("authorization", "")
        token = h[7:].strip() if h.lower().startswith("bearer ") else ""
        n = fleet.node_by_token(token)
        if not n:
            raise HTTPException(401, "clé de machine invalide")
        return n

    async def _body(req: Request, limit: int = 4_000_000) -> dict:
        raw = await req.body()
        if len(raw) > limit:
            raise HTTPException(413, "corps trop volumineux")
        try:
            b = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(422, "JSON invalide") from None
        if not isinstance(b, dict):
            raise HTTPException(422, "objet JSON attendu")
        return b

    def _accounts_for(nid: str) -> list[dict]:
        return [{"slug": a["slug"], "label": a["label"], "enabled": bool(a["enabled"])}
                for a in db.all("SELECT * FROM accounts WHERE node_id=? AND provider='claude' ORDER BY priority", (nid,))]

    def _note_accounts(nid: str, items: Any) -> None:
        for it in (items if isinstance(items, list) else [])[:20]:
            if not isinstance(it, dict) or not isinstance(it.get("slug"), str):
                continue
            a = db.one("SELECT id FROM accounts WHERE node_id=? AND provider='claude' AND slug=?", (nid, it["slug"]))
            if a:
                fleet.note_auth(a["id"], str(it.get("state") or "unknown"), str(it.get("detail") or "")[:200], it.get("plan") if isinstance(it.get("plan"), str) else None)

    @app.post("/api/node-agent/hello")
    async def node_hello(req: Request):
        n = _auth_node(req)
        b = await _body(req, 100_000)
        fleet.node_seen(n["id"], b)
        _note_accounts(n["id"], b.get("accounts"))
        worker._wake.set()
        return {"node": {"id": n["id"], "name": n["name"]}, "accounts": _accounts_for(n["id"]), "poll_wait_s": POLL_WAIT_S}

    @app.post("/api/node-agent/poll")
    async def node_poll(req: Request):
        n = _auth_node(req)
        b = await _body(req, 100_000)
        fleet.node_seen(n["id"])
        _note_accounts(n["id"], b.get("accounts"))
        known = {x for x in (b.get("running") or []) if isinstance(x, str)}
        worker._wake.set()
        out = await fleet.hub.poll(n["id"], POLL_WAIT_S)
        fleet.node_seen(n["id"])
        # exécutions que le nœud croit actives mais que le serveur ne suit plus : à arrêter
        stale = [rid for rid in known if not fleet.hub.tracks(n["id"], rid)]
        return {**out, "cancel": sorted(set(out["cancel"]) | set(stale)), "accounts": _accounts_for(n["id"]),
                "probe": fleet.hub.take_probe(n["id"])}

    @app.post("/api/node-agent/runs/{rid}/output")
    async def node_output(rid: str, req: Request):
        n = _auth_node(req)
        b = await _body(req)
        lines = [x for x in (b.get("lines") or []) if isinstance(x, str)][:2000]
        fleet.node_seen(n["id"])
        return {"cancel": fleet.hub.output(n["id"], rid, lines)}

    @app.post("/api/node-agent/runs/{rid}/done")
    async def node_done(rid: str, req: Request):
        n = _auth_node(req)
        b = await _body(req, 200_000)
        fleet.node_seen(n["id"])
        if not re.fullmatch(r"run_[0-9a-f]{10}", rid):
            raise HTTPException(404, "exécution inconnue")
        return {"ok": fleet.hub.finish(n["id"], rid, b)}
