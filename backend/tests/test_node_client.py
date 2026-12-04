"""Bout en bout : le client roai_node.py (bibliothèque standard) relié au serveur web, qui relaie vers le noyau."""
import asyncio
import importlib.util
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(app, **kw) -> uvicorn.Server:
    srv = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on", **kw))
    threading.Thread(target=srv.run, daemon=True).start()
    t0 = time.time()
    while not srv.started:
        assert time.time() - t0 < 15, "serveur non démarré"
        time.sleep(0.05)
    return srv


def test_roai_node_end_to_end(env, tmp_path, monkeypatch):
    from dataclasses import replace
    from roai.core_api import create_app
    from roai.web import create_web_app

    sock = str(tmp_path / "core.sock")
    s = replace(env, core_socket=sock)
    core = _serve(create_app(s), uds=sock)
    port = _free_port()
    web = _serve(create_web_app(s, allowed_hosts={"127.0.0.1"}), host="127.0.0.1", port=port)
    try:
        api = httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://core", timeout=10)
        created = api.post("/api/nodes", json={"name": "Portable"}).json()
        token, nid = created["token"], created["node"]["id"]
        projdir = tmp_path / "dev" / "site"
        projdir.mkdir(parents=True)
        room = api.post("/api/rooms", json={"name": "Perso"}).json()
        proj = api.post("/api/projects", json={"room_id": room["id"], "name": "Site", "node_id": nid, "path": str(projdir)}).json()
        outside = api.post("/api/projects", json={"room_id": room["id"], "name": "Hors racine", "node_id": nid, "path": str(tmp_path)}).json()

        # le nœud, configuré comme sur un PC : seule la racine tmp/dev est autorisée
        monkeypatch.setenv("ROAI_NODE_HOME", str(tmp_path / "nodehome"))
        spec = importlib.util.spec_from_file_location("roai_node", ROOT / "node" / "roai_node.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["roai_node"] = mod
        spec.loader.exec_module(mod)
        cfg = {"server": f"http://127.0.0.1:{port}", "token": token, "roots": [str(tmp_path / "dev")], "claude_bin": env.claude_bin,
               "max_parallel": 2}
        node = mod.Node(cfg)
        threading.Thread(target=node.loop, daemon=True).start()

        def wait(rid):
            t0 = time.time()
            while time.time() - t0 < 30:
                r = api.get(f"/api/runs/{rid}").json()
                if r["status"] in ("succeeded", "failed", "cancelled"):
                    return r
                time.sleep(0.2)
            raise AssertionError(r)

        t0 = time.time()
        while not next(n for n in api.get("/api/fleet").json()["nodes"] if n["id"] == nid)["online"]:
            assert time.time() - t0 < 15
            time.sleep(0.1)
        run = api.post(f"/api/projects/{proj['id']}/conversations", json={"prompt": "Fais le ménage"}).json()
        done = wait(run["id"])
        assert done["status"] == "succeeded", done
        assert done["result_text"].startswith("Terminé : Fais le ménage") and done["session_id"] == "sess-1234"
        types = [e["type"] for e in api.get(f"/api/runs/{run['id']}/events").json()["events"]]
        assert "tool.call" in types and "run.succeeded" in types
        acc = next(a for a in api.get("/api/accounts").json() if a["node_id"] == nid)
        assert acc["auth_state"] == "logged_in"                             # sonde des comptes faite par le nœud

        refused = wait(api.post(f"/api/projects/{outside['id']}/conversations", json={"prompt": "x"}).json()["id"])
        assert refused["status"] == "failed" and "Dossier refusé" in (refused["error_message"] or "")

        slow = api.post(f"/api/projects/{proj['id']}/conversations", json={"prompt": "SLOW"}).json()
        t0 = time.time()
        while api.get(f"/api/runs/{slow['id']}").json()["status"] != "running":
            assert time.time() - t0 < 15
            time.sleep(0.1)
        time.sleep(1.0)
        api.post(f"/api/runs/{slow['id']}/cancel")
        assert wait(slow["id"])["status"] == "cancelled"
    finally:
        web.should_exit = True
        core.should_exit = True
        time.sleep(0.5)


def test_node_refuses_full_access_without_consent(env, tmp_path, monkeypatch):
    monkeypatch.setenv("ROAI_NODE_HOME", str(tmp_path / "nh"))
    spec = importlib.util.spec_from_file_location("roai_node2", ROOT / "node" / "roai_node.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    sent = []

    class FakeNode:
        cfg = {"roots": [], "claude_bin": env.claude_bin}
        def forget(self, rid): pass
    job = mod.Job(FakeNode(), {"run_id": "run_0000000000", "argv": ["-p"], "cwd": str(tmp_path), "full_access": True})
    job._send = lambda path, body: sent.append((path, body)) or {}
    job.run()
    assert sent[-1][0].endswith("/done") and "refusé par ce PC" in sent[-1][1]["stderr_tail"]
    FakeNode.cfg = {"roots": [], "claude_bin": env.claude_bin, "full_access": True}   # accepté : tout dossier existant
    sent.clear()
    job = mod.Job(FakeNode(), {"run_id": "run_0000000001", "argv": ["-p", "--output-format", "stream-json"], "stdin": "salut",
                               "cwd": str(tmp_path), "full_access": True, "timeout_s": 20})
    job._send = lambda path, body: sent.append((path, body)) or {}
    job.run()
    assert sent[-1][1]["returncode"] == 0 and any("salut" in l for p, b in sent if p.endswith("output") for l in b["lines"])
