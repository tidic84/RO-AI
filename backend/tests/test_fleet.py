"""Flotte : comptes Claude multiples, passage de relais, machines distantes (roai-node), pièces et projets."""
import json
import time

from test_core import AGENT, wait_run


def _agent(client, **cfg):
    return client.post("/api/agents", json={**AGENT, "name": f"Agent {time.time_ns()}", "config": {**AGENT["config"], **cfg}}).json()


def test_fleet_defaults(client):
    f = client.get("/api/fleet").json()
    assert [n["id"] for n in f["nodes"]] == ["node_local"] and f["nodes"][0]["online"] is True
    assert [a["id"] for a in f["accounts"]] == ["acc_default"] and f["accounts"][0]["login_command"] == "roai-login claude"
    assert client.delete("/api/accounts/acc_default").status_code == 409
    assert client.delete("/api/nodes/node_local").status_code == 409


def test_second_account_and_handoff(client, env):
    acc = client.post("/api/accounts", json={"node_id": "node_local", "slug": "perso2", "label": "Perso 2", "priority": 200})
    assert acc.status_code == 201, acc.text
    acc = acc.json()
    assert acc["login_command"] == "roai-login claude perso2"
    assert client.post("/api/accounts", json={"node_id": "node_local", "slug": "perso2", "label": "x"}).status_code == 409
    assert client.post(f"/api/accounts/{acc['id']}/refresh").json()["auth_state"] == "logged_in"
    # session de la conversation, sous le compte par défaut : elle doit suivre le relais
    sess_dir = env.agent_home / ".claude" / "projects" / "-srv-projet"
    sess_dir.mkdir(parents=True)
    (sess_dir / "sess-1234.jsonl").write_text('{"type":"user"}\n')

    a = _agent(client)
    first = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "RATE_DEFAULT analyse", "via": "chat"}).json()["id"])
    assert first["status"] == "failed" and first["error_class"] == "rate_limited" and first["account_id"] == "acc_default"
    # le relais n'est pas automatique : il est proposé, en attente d'approbation, avec les comptes possibles
    time.sleep(0.5)
    hand = [r for r in client.get(f"/api/runs?agent_id={a['id']}").json() if r["trigger"] == "handoff"]
    assert len(hand) == 1 and hand[0]["status"] == "awaiting_approval", hand
    prop = next(e for e in client.get(f"/api/runs/{first['id']}/events").json()["events"] if e["type"] == "run.handoff")
    assert prop["payload"]["proposed"] is True and [c["id"] for c in prop["payload"]["choices"]] == [acc["id"]]
    assert client.post(f"/api/runs/{hand[0]['id']}/approve", json={"account_id": "acc_default"}).status_code == 200
    h = wait_run(client, hand[0]["id"])
    assert h["account_id"] == "acc_default"                              # compte choisi respecté, même marqué en limite
    # on recommence, cette fois en acceptant le relais vers perso2
    first = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "RATE_DEFAULT analyse", "via": "chat"}).json()["id"])
    time.sleep(0.5)
    hp = [r for r in client.get(f"/api/runs?agent_id={a['id']}").json() if r["trigger"] == "handoff" and r["handoff_from"] == first["id"]][0]
    assert client.post(f"/api/runs/{hp['id']}/approve", json={"account_id": acc["id"]}).status_code == 200
    h = wait_run(client, hp["id"])
    assert h["status"] == "succeeded", h
    assert h["handoff_from"] == first["id"] and h["account_id"] == acc["id"] and h["parent_run_id"] == first["id"]
    assert h["conversation_id"] == first["id"]                          # même conversation dans la page Chat
    assert "[compte=perso2]" in h["result_text"] and "[reprise=sess-1234]" in h["result_text"]
    assert (env.agent_home / ".roai-accounts" / "perso2" / "projects" / "-srv-projet" / "sess-1234.jsonl").is_file()
    accs = {x["id"]: x for x in client.get("/api/accounts").json()}
    assert accs["acc_default"]["limited"] is True and accs["acc_default"]["limit_window"] == "five_hour"
    # nouvelle demande : le compte limité est écarté d'office
    nxt = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "RATE_DEFAULT encore"}).json()["id"])
    assert nxt["status"] == "succeeded" and nxt["account_id"] == acc["id"]
    # la limite levée à la main, le compte prioritaire revient
    assert client.post("/api/accounts/acc_default/clear-limit").json()["limited"] is False
    ok = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "bonjour"}).json()["id"])
    assert ok["account_id"] == "acc_default"


def test_no_alternative_keeps_explicit_failure(client):
    a = _agent(client)
    r = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "FAIL_RATE"}).json()["id"])
    assert r["error_class"] == "rate_limited"
    time.sleep(0.5)
    assert not [x for x in client.get(f"/api/runs?agent_id={a['id']}").json() if x["trigger"] == "handoff"]
    # seul compte, même limité : les lancements suivants partent quand même (échec explicite plutôt qu'attente sans fin)
    r2 = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "bonjour"}).json()["id"])
    assert r2["status"] == "succeeded"


def test_preferred_account(client):
    acc = client.post("/api/accounts", json={"node_id": "node_local", "slug": "pro", "label": "Pro", "priority": 500}).json()
    a = _agent(client, account_id=acc["id"])
    r = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "salut"}).json()["id"])
    assert r["account_id"] == acc["id"] and "[compte=pro]" in r["result_text"]


def _node_post(client, token, path, body=None):
    return client.post(f"/api/node-agent/{path}", json=body or {}, headers={"authorization": f"Bearer {token}"})


def test_remote_node_rooms_projects(client, env):
    created = client.post("/api/nodes", json={"name": "PC portable"})
    assert created.status_code == 201
    node, token = created.json()["node"], created.json()["token"]
    assert token.startswith("roai_node_") and "token_hash" not in json.dumps(created.json()["node"])
    assert node["online"] is False
    assert _node_post(client, "roai_node_faux", "hello").status_code == 401
    accs = [a for a in client.get("/api/accounts").json() if a["node_id"] == node["id"]]
    assert [a["slug"] for a in accs] == ["default"]

    hello = _node_post(client, token, "hello", {"hostname": "laptop", "platform": "win32", "version": "0.2.0", "claude_version": "2.1.0",
                                                 "sandbox": False, "max_parallel": 1,
                                                 "accounts": [{"slug": "default", "state": "logged_in", "detail": "Connecté"}]})
    assert hello.status_code == 200 and hello.json()["accounts"][0]["slug"] == "default"
    n = next(x for x in client.get("/api/fleet").json()["nodes"] if x["id"] == node["id"])
    assert n["online"] and n["platform"] == "win32" and n["max_parallel"] == 1 and n["sandbox"] is False

    room = client.post("/api/rooms", json={"name": "Perso"}).json()
    codex = client.post("/api/agents", json={**AGENT, "name": "Codeur", "provider": "codex"}).json()
    bad = client.post("/api/projects", json={"room_id": room["id"], "name": "X", "node_id": node["id"], "path": "C:\\dev\\x", "agent_id": codex["id"]})
    assert bad.status_code == 422
    assert client.post("/api/projects", json={"room_id": room["id"], "name": "X", "node_id": node["id"], "path": "relatif"}).status_code == 422
    proj = client.post("/api/projects", json={"room_id": room["id"], "name": "Site", "node_id": node["id"], "path": "C:\\dev\\site"})
    assert proj.status_code == 201, proj.text
    proj = proj.json()
    rooms = client.get("/api/rooms").json()
    assert rooms[0]["projects"][0]["id"] == proj["id"] and rooms[0]["projects"][0]["node_online"] is True

    run = client.post(f"/api/projects/{proj['id']}/conversations", json={"prompt": "Corrige le bug"})
    assert run.status_code == 202, run.text
    run = run.json()
    assert run["agent_name"] == "Assistant projets" and run["node_id"] == node["id"] and run["project_id"] == proj["id"]
    job = None
    for _ in range(10):
        got = _node_post(client, token, "poll", {"running": []}).json()
        if got["jobs"]:
            job = got["jobs"][0]
            break
    assert job and job["run_id"] == run["id"] and job["cwd"] == "C:\\dev\\site" and job["account"] == "default"
    assert job["stdin"] == "Corrige le bug" and job["argv"][0] == "-p" and env.claude_bin not in job["argv"]
    settings = json.loads(job["argv"][job["argv"].index("--settings") + 1])
    assert settings["sandbox"] == {"enabled": False}                    # Windows : pas de sandbox Claude Code
    lines = [json.dumps({"type": "system", "subtype": "init", "session_id": "sess-remote-1", "model": "claude-x"}) + "\n",
             json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Corrigé."}]}}) + "\n",
             json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "result": "Corrigé.",
                         "session_id": "sess-remote-1", "usage": {"input_tokens": 10, "output_tokens": 2}}) + "\n"]
    assert _node_post(client, token, f"runs/{run['id']}/output", {"lines": lines}).json() == {"cancel": False}
    assert _node_post(client, token, f"runs/{run['id']}/done", {"returncode": 0}).json() == {"ok": True}
    done = wait_run(client, run["id"])
    assert done["status"] == "succeeded" and done["result_text"] == "Corrigé." and done["model"] == "claude-x"
    started = next(e for e in client.get(f"/api/runs/{run['id']}/events").json()["events"] if e["type"] == "run.started")
    assert started["payload"]["node_name"] == "PC portable"
    assert [r["id"] for r in client.get(f"/api/projects/{proj['id']}/runs").json()] == [run["id"]]

    # réponse dans la conversation : même machine, même projet, reprise de la session distante
    rep = client.post(f"/api/runs/{run['id']}/reply", json={"prompt": "Et les tests ?"}).json()
    assert rep["node_id"] == node["id"] and rep["project_id"] == proj["id"]
    job2 = None
    for _ in range(10):
        got = _node_post(client, token, "poll", {"running": []}).json()
        if got["jobs"]:
            job2 = got["jobs"][0]
            break
    assert job2 and "--resume" in job2["argv"] and job2["argv"][job2["argv"].index("--resume") + 1] == "sess-remote-1"
    # annulation depuis l'interface : transmise au nœud
    client.post(f"/api/runs/{rep['id']}/cancel")
    assert _node_post(client, token, f"runs/{rep['id']}/output", {"lines": []}).json()["cancel"] is True
    _node_post(client, token, f"runs/{rep['id']}/done", {"returncode": -15, "cancelled": True})
    assert wait_run(client, rep["id"])["status"] == "cancelled"

    # nouvelle clé : l'ancienne est refusée
    new_token = client.post(f"/api/nodes/{node['id']}/token").json()["token"]
    assert _node_post(client, token, "hello").status_code == 401 and _node_post(client, new_token, "hello", {"hostname": "laptop"}).status_code == 200


def test_offline_node_waits(client):
    node = client.post("/api/nodes", json={"name": "PC éteint"}).json()["node"]
    room = client.post("/api/rooms", json={"name": "Pro"}).json()
    proj = client.post("/api/projects", json={"room_id": room["id"], "name": "Api", "node_id": node["id"], "path": "/home/moi/api"}).json()
    run = client.post(f"/api/projects/{proj['id']}/conversations", json={"prompt": "go"}).json()
    time.sleep(1.0)
    r = client.get(f"/api/runs/{run['id']}").json()
    assert r["status"] == "queued"
    evs = [e["type"] for e in client.get(f"/api/runs/{run['id']}/events").json()["events"]]
    assert "run.waiting" in evs
    assert client.delete(f"/api/projects/{proj['id']}").status_code == 409
    client.post(f"/api/runs/{run['id']}/cancel")
    assert client.delete(f"/api/projects/{proj['id']}").status_code == 204
    assert client.delete(f"/api/nodes/{node['id']}").status_code == 204


def test_local_project_needs_existing_dir(client, tmp_path):
    room = client.post("/api/rooms", json={"name": "Serveur"}).json()
    (tmp_path / "proj").mkdir()
    ok = client.post("/api/projects", json={"room_id": room["id"], "name": "Ok", "node_id": "node_local", "path": str(tmp_path / "proj")}).json()
    r = wait_run(client, client.post(f"/api/projects/{ok['id']}/conversations", json={"prompt": "liste"}).json()["id"])
    assert r["status"] == "succeeded"
    ko = client.post("/api/projects", json={"room_id": room["id"], "name": "Ko", "node_id": "node_local", "path": str(tmp_path / "absent")}).json()
    r = wait_run(client, client.post(f"/api/projects/{ko['id']}/conversations", json={"prompt": "liste"}).json()["id"])
    assert r["status"] == "failed" and "introuvable" in r["error_message"]


def test_full_access_machine(client, env):
    from roai.executor import Executor
    from roai.providers.base import Command
    # agent restreint, avec approbation : sur une machine en accès complet, il part sans approbation, en mode libre
    a = _agent(client, require_approval=True)
    r = client.put("/api/nodes/node_local", json={"name": "Serveur", "full_access": True})
    assert r.status_code == 200 and r.json()["full_access"] is True
    notices = [e for e in client.get("/api/events?type_prefix=system.notice").json()["events"] if "Accès complet ACTIVÉ" in e["payload"]["message"]]
    assert notices
    run = client.post(f"/api/agents/{a['id']}/run", json={"prompt": "nettoie"}).json()
    assert run["status"] in ("queued", "running")                       # pas d'approbation
    done = wait_run(client, run["id"])
    assert done["status"] == "succeeded"
    started = next(e for e in client.get(f"/api/runs/{run['id']}/events").json()["events"] if e["type"] == "run.started")
    assert started["payload"]["full_access"] is True

    # PC relié en accès complet : le travail porte le mode libre et l'indication pour le nœud
    created = client.post("/api/nodes", json={"name": "Portable Linux"}).json()
    node, token = created["node"], created["token"]
    client.put(f"/api/nodes/{node['id']}", json={"name": "Portable Linux", "full_access": True})
    _node_post(client, token, "hello", {"hostname": "lap", "platform": "linux", "sandbox": True, "full_access_ok": True})
    room = client.post("/api/rooms", json={"name": "R"}).json()
    proj = client.post("/api/projects", json={"room_id": room["id"], "name": "P", "node_id": node["id"], "path": "/home/moi"}).json()
    rr = client.post(f"/api/projects/{proj['id']}/conversations", json={"prompt": "go"}).json()
    job = None
    for _ in range(10):
        got = _node_post(client, token, "poll", {"running": []}).json()
        if got["jobs"]:
            job = got["jobs"][0]
            break
    assert job and job["full_access"] is True and "--dangerously-skip-permissions" in job["argv"] and "--allowedTools" not in job["argv"]
    assert json.loads(job["argv"][job["argv"].index("--settings") + 1]) == {"sandbox": {"enabled": False}}
    client.post(f"/api/runs/{rr['id']}/cancel")
    _node_post(client, token, f"runs/{rr['id']}/done", {"returncode": -15, "cancelled": True})

    # serveur : le cgroup reste, les restrictions d'accès disparaissent
    ex = Executor(env); ex.mode = "systemd"
    argv, _ = ex._wrap(Command(argv=["claude"], env={}, full_access=True), "u", env.workspace_dir, 60)
    assert "NoNewPrivileges=yes" not in argv and not any(x.startswith("InaccessiblePaths") for x in argv) and f"MemoryMax={env.run_mem_max}" in argv
    argv, _ = ex._wrap(Command(argv=["claude"], env={}), "u", env.workspace_dir, 60)
    assert "NoNewPrivileges=yes" in argv
    # désactivé : l'approbation de l'agent revient
    client.put("/api/nodes/node_local", json={"name": "Serveur", "full_access": False})
    assert client.post(f"/api/agents/{a['id']}/run", json={"prompt": "x"}).json()["status"] == "awaiting_approval"


def test_migrate_session_shared_dirs(tmp_path):
    """Profils qui partagent leurs sessions par lien symbolique (scripts claude2/claude3) : la reprise suit sans copie."""
    from roai.fleet import migrate_session
    main = tmp_path / ".claude"
    (main / "projects" / "-home-moi").mkdir(parents=True)
    (main / "projects" / "-home-moi" / "sess-abcdef12.jsonl").write_text("{}\n")
    prof = tmp_path / "profiles" / "compte2"
    prof.mkdir(parents=True)
    (prof / "projects").symlink_to(main / "projects")
    assert migrate_session(main, prof, "sess-abcdef12") is True
    assert migrate_session(prof, main, "sess-abcdef12") is True


def test_choose_account_per_reply(client):
    acc2 = client.post("/api/accounts", json={"node_id": "node_local", "slug": "c2", "label": "Claude 2", "priority": 60}).json()
    a = _agent(client)
    first = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "bonjour", "via": "chat"}).json()["id"])
    assert first["account_id"] == "acc_default"
    # réponse sur un autre compte, choisi dans le Chat : la session suit
    rep = client.post(f"/api/runs/{first['id']}/reply", json={"prompt": "suite", "account_id": acc2["id"]}).json()
    done = wait_run(client, rep["id"])
    assert done["status"] == "succeeded" and done["account_id"] == acc2["id"] and "[compte=c2]" in done["result_text"]
    # sans choix : la réponse suivante garde le compte précédent
    nxt = wait_run(client, client.post(f"/api/runs/{done['id']}/reply", json={"prompt": "encore"}).json()["id"])
    assert nxt["account_id"] == acc2["id"]
    # compte d'une autre machine : refusé
    other = client.post("/api/nodes", json={"name": "Autre PC"}).json()["node"]
    oacc = next(x for x in client.get(f"/api/accounts?node_id={other['id']}").json())
    assert client.post(f"/api/runs/{nxt['id']}/reply", json={"prompt": "x", "account_id": oacc["id"]}).status_code == 422
    # lancement direct avec un compte choisi
    r = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "go", "account_id": acc2["id"]}).json()["id"])
    assert r["account_id"] == acc2["id"]



def test_allowed_accounts_per_agent(client):
    p2 = client.post("/api/accounts", json={"node_id": "node_local", "slug": "p2", "label": "Perso 2", "priority": 60}).json()
    p3 = client.post("/api/accounts", json={"node_id": "node_local", "slug": "p3", "label": "Perso 3", "priority": 70}).json()
    # agent limité à Perso 2 : jamais le compte principal, même prioritaire
    a = _agent(client, allowed_accounts=[p2["id"]])
    r = wait_run(client, client.post(f"/api/agents/{a['id']}/run", json={"prompt": "salut", "via": "chat"}).json()["id"])
    assert r["account_id"] == p2["id"]
    assert client.post(f"/api/agents/{a['id']}/run", json={"prompt": "x", "account_id": "acc_default"}).status_code == 422
    assert client.post(f"/api/runs/{r['id']}/reply", json={"prompt": "x", "account_id": p3["id"]}).status_code == 422
    # agent limité au compte principal : en limite, aucun relais proposé (pas d'autre compte autorisé)
    b = _agent(client, allowed_accounts=["acc_default"])
    ko = wait_run(client, client.post(f"/api/agents/{b['id']}/run", json={"prompt": "RATE_DEFAULT", "via": "chat"}).json()["id"])
    assert ko["error_class"] == "rate_limited"
    time.sleep(0.5)
    assert not [x for x in client.get(f"/api/runs?agent_id={b['id']}").json() if x["trigger"] == "handoff"]
    # agent autorisé sur principal + Perso 3 : le relais ne propose que Perso 3
    client.post("/api/accounts/acc_default/clear-limit")
    c = _agent(client, allowed_accounts=["acc_default", p3["id"]])
    ko = wait_run(client, client.post(f"/api/agents/{c['id']}/run", json={"prompt": "RATE_DEFAULT", "via": "chat"}).json()["id"])
    time.sleep(0.5)
    ev = next(e for e in client.get(f"/api/runs/{ko['id']}/events").json()["events"] if e["type"] == "run.handoff")
    assert [x["id"] for x in ev["payload"]["choices"]] == [p3["id"]]
    hp = next(x for x in client.get(f"/api/runs?agent_id={c['id']}").json() if x["trigger"] == "handoff")
    assert client.post(f"/api/runs/{hp['id']}/approve", json={"account_id": p2["id"]}).status_code == 422   # non autorisé
    assert client.post(f"/api/runs/{hp['id']}/approve", json={}).status_code == 200                       # automatique
    assert wait_run(client, hp["id"])["account_id"] == p3["id"]
    # aucun compte autorisé sur la machine : échec explicite
    d = _agent(client, allowed_accounts=[])
    r = wait_run(client, client.post(f"/api/agents/{d['id']}/run", json={"prompt": "x"}).json()["id"])
    assert r["status"] == "failed" and "autorisé" in r["error_message"]


def test_agent_goes_to_its_machine(client):
    """Un agent dont les comptes sont sur une autre machine y part même lancé hors projet."""
    node = client.post("/api/nodes", json={"name": "Portable"}).json()["node"]
    acc = next(x for x in client.get(f"/api/accounts?node_id={node['id']}").json())
    room = client.post("/api/rooms", json={"name": "Jeux"}).json()
    proj = client.post("/api/projects", json={"room_id": room["id"], "name": "Jeu", "node_id": node["id"], "path": "/home/moi/jeu"}).json()
    a = _agent(client, allowed_accounts=[acc["id"]], account_id=acc["id"])
    for r in (client.post(f"/api/agents/{a['id']}/run", json={"prompt": "go"}).json(),
              client.post("/api/runs", json={"agent_id": a["id"], "prompt": "go"}).json()):
        row = client.get(f"/api/runs/{r['id']}").json()
        assert row["node_id"] == node["id"] and row["project_id"] == proj["id"]
        client.post(f"/api/runs/{r['id']}/cancel")
    # agent par défaut d'un projet distant, sans liste de comptes : son projet
    b = _agent(client)
    client.put(f"/api/projects/{proj['id']}", json={"room_id": room["id"], "name": "Jeu", "node_id": node["id"], "path": "/home/moi/jeu", "agent_id": b["id"]})
    r = client.post(f"/api/agents/{b['id']}/run", json={"prompt": "go"}).json()
    assert client.get(f"/api/runs/{r['id']}").json()["node_id"] == node["id"]
    client.post(f"/api/runs/{r['id']}/cancel")
    # agent sans attache : reste sur le serveur
    c = _agent(client)
    r = client.post(f"/api/agents/{c['id']}/run", json={"prompt": "go"}).json()
    assert client.get(f"/api/runs/{r['id']}").json()["node_id"] == "node_local"
