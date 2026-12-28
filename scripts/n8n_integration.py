"""Prove the n8n wiring end to end, locally and for free.

Starts an embedded PostgreSQL, the engine's HTTP API, and a local n8n instance with
workflows/whatsapp_to_crm.json imported and active. Then it posts a WhatsApp-shaped
payload to n8n's webhook (not to the engine) and checks that a workflow run reached
SUCCEEDED with exactly one CRM deal.

    python3 scripts/n8n_integration.py
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

N8N_BIN = pathlib.Path(os.environ.get("N8N_BIN", "/workspace/n8n-env/node_modules/.bin/n8n"))
ENGINE_PORT = 8000
N8N_PORT = 5678
WORKFLOW = ROOT / "workflows" / "whatsapp_to_crm.json"


def wait_for(host: str, port: int, timeout: float = 90.0, label: str = "") -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as s:
            s.settimeout(1)
            if s.connect_ex((host, port)) == 0:
                print(f"  {label or host}:{port} is up")
                return
        time.sleep(1)
    raise RuntimeError(f"{label or host}:{port} never opened")


def post_json(url: str, payload: dict, timeout: float = 20.0) -> tuple[int, str]:
    raw = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=raw, method="POST",
                                 headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def whatsapp_payload(msg_id="wamid.n8n.1"):
    return {"entry": [{"changes": [{"value": {"messages": [{
        "id": msg_id, "from": "919812345678", "type": "text",
        "text": {"body": "Hi, I would like a refund for my last order"},
        "timestamp": "1735000000"}]}}]}]}


def main() -> int:
    if not N8N_BIN.exists():
        print(f"n8n is not installed at {N8N_BIN}; run the install step first")
        return 2

    from engine.db import apply_schema, connect, truncate_all

    if os.environ.get("WORKFLOW_DSN"):
        # A hosted notebook may already have a PostgreSQL; use it instead of the
        # embedded build (pgserver has no wheel for every Python version).
        dsn = os.environ["WORKFLOW_DSN"]
        print(f"   using WORKFLOW_DSN={dsn}")
    else:
        import pgserver
        data = pathlib.Path(tempfile.mkdtemp(prefix="n8n-pg-"))
        dsn = pgserver.get_server(data).get_uri()
    conn = connect(dsn)
    apply_schema(conn)
    truncate_all(conn)

    env = dict(os.environ, WORKFLOW_DSN=dsn, WHATSAPP_APP_SECRET="test-secret",
               PYTHONPATH=str(ROOT))
    procs = []
    try:
        print("1. starting the engine")
        engine = subprocess.Popen([sys.executable, "-m", "uvicorn", "engine.api:app",
                                   "--host", "127.0.0.1", "--port", str(ENGINE_PORT),
                                   "--log-level", "warning"],
                                  cwd=ROOT, env=env,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        procs.append(engine)
        wait_for("127.0.0.1", ENGINE_PORT, label="engine")

        print("2. preparing n8n")
        n8n_env = dict(env, N8N_USER_FOLDER=tempfile.mkdtemp(prefix="n8n-data-"),
                       N8N_PORT=str(N8N_PORT), N8N_SECURE_COOKIE="false",
                       N8N_DIAGNOSTICS_ENABLED="false", N8N_PERSONALIZATION_ENABLED="false",
                       N8N_VERSION_NOTIFICATIONS_ENABLED="false",
                       N8N_RUNNERS_ENABLED="true", DB_SQLITE_POOL_SIZE="2")
        out = subprocess.run([str(N8N_BIN), "import:workflow", f"--input={WORKFLOW}"],
                             env=n8n_env, cwd=ROOT, capture_output=True, text=True, timeout=180)
        print(f"   n8n import:workflow: {out.returncode} {out.stdout.strip()[:300]} "
              f"{(out.stderr or '').strip()[:400]}")

        listed = subprocess.run([str(N8N_BIN), "list:workflow"], env=n8n_env, cwd=ROOT,
                                capture_output=True, text=True, timeout=120)
        print(f"   n8n list:workflow: {listed.stdout.strip()[:600]}")
        ids = [line.split("|")[0].strip() for line in listed.stdout.splitlines() if "|" in line]

        # n8n >= 1.1x replaced "update:workflow --active=true" with publish:workflow.
        published = False
        for wid in ids:
            pub = subprocess.run([str(N8N_BIN), "publish:workflow", f"--id={wid}"],
                                 env=n8n_env, cwd=ROOT, capture_output=True, text=True,
                                 timeout=180)
            print(f"   n8n publish:workflow {wid}: {pub.returncode} "
                  f"{(pub.stdout or pub.stderr).strip()[:200]}")
            published = published or pub.returncode == 0
        if not published and ids:
            legacy = subprocess.run([str(N8N_BIN), "update:workflow", "--all", "--active=true"],
                                    env=n8n_env, cwd=ROOT, capture_output=True, text=True,
                                    timeout=180)
            print(f"   n8n update:workflow (legacy): {legacy.returncode} "
                  f"{legacy.stdout.strip()[:200]}")

        print("3. starting n8n")
        log_path = pathlib.Path(tempfile.mkdtemp(prefix="n8n-log-")) / "n8n.log"
        log = open(log_path, "w")
        n8n = subprocess.Popen([str(N8N_BIN), "start"], env=n8n_env, cwd=ROOT,
                               stdout=log, stderr=subprocess.STDOUT)
        procs.append(n8n)
        try:
            wait_for("127.0.0.1", N8N_PORT, timeout=240, label="n8n")
        except RuntimeError:
            print("   n8n did not open its port; last lines of its log:")
            print("\n".join(log_path.read_text().splitlines()[-40:]))
            raise

        # A fresh n8n instance runs in first-run setup mode, where active workflows do
        # not register their webhook routes. Complete the local owner setup (this
        # account exists only inside this machine) and publish again.
        try:
            code, body = post_json(f"http://127.0.0.1:{N8N_PORT}/rest/owner/setup", {
                "email": "local@example.invalid", "firstName": "Local",
                "lastName": "Owner", "password": "LocalOnly1234"})
            print(f"   n8n owner setup: {code} {body[:160]}")
        except Exception as exc:  # already set up, or endpoint absent
            print(f"   n8n owner setup skipped: {exc}")
        for wid in ids:
            pub = subprocess.run([str(N8N_BIN), "publish:workflow", f"--id={wid}"],
                                 env=n8n_env, cwd=ROOT, capture_output=True, text=True,
                                 timeout=180)
            print(f"   re-publish {wid}: {pub.returncode}")
        time.sleep(3)

        print("4. posting to n8n's webhook (not to the engine)")
        status, body = post_json(f"http://127.0.0.1:{N8N_PORT}/webhook/whatsapp",
                                 whatsapp_payload())
        print(f"   n8n responded {status}: {body[:200]}")
        if status >= 400:
            print("   n8n log tail:")
            print("\n".join(log_path.read_text().splitlines()[-30:]))

        print("5. waiting for the engine to finish the run")
        deadline = time.time() + 60
        run = None
        while time.time() < deadline:
            run = conn.execute("select id, status from workflow_runs").fetchone()
            if run and run["status"] in ("SUCCEEDED", "DEAD", "FAILED"):
                break
            time.sleep(1)
        if run is None:
            print("FAIL: n8n never produced a run in the engine")
            print("   n8n log tail:")
            print("\n".join(log_path.read_text().splitlines()[-40:]))
            # n8n 2.x has no list:executions command; the execution rows are in its
            # own SQLite file, which is the only place the failure reason is written.
            import sqlite3
            db = pathlib.Path(n8n_env["N8N_USER_FOLDER"]) / ".n8n" / "database.sqlite"
            print(f"   n8n db: {db} exists={db.exists()}")
            if db.exists():
                con = sqlite3.connect(str(db))
                try:
                    rows = con.execute(
                        "select id, workflowId, status, startedAt, stoppedAt "
                        "from execution_entity order by id desc limit 3").fetchall()
                    print(f"   executions: {rows}")
                    if rows:
                        data = con.execute(
                            "select data from execution_data where executionId = ? "
                            "order by executionId desc limit 1", (rows[0][0],)).fetchone()
                        text = (data[0] if data else "") or ""
                        marker = text.find("error")
                        print(f"   execution data: {text[max(0, marker-200):marker+1200]}")
                finally:
                    con.close()
            return 1
        deals = conn.execute("select count(*) as n from crm_deals").fetchone()["n"]
        steps = conn.execute("select step_name, status from workflow_steps order by ordinal").fetchall()
        print(f"   run {run['id']} -> {run['status']}")
        print(f"   steps: {[(s['step_name'], s['status']) for s in steps]}")
        print(f"   deals: {deals}")
        ok = run["status"] == "SUCCEEDED" and deals == 1
        print("PASS: n8n -> signed ingest -> durable steps -> one deal" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        for p in reversed(procs):
            p.terminate()
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    raise SystemExit(main())
