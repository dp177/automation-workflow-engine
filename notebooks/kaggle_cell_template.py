"""The cell used to prove the n8n wiring in a hosted notebook (Kaggle).

n8n needs Node >= 24 and the Kaggle image ships Node 22, so the cell must install a
newer Node before npm install -g n8n. Everything else (PostgreSQL, the engine, the
workflow import) worked.

Regenerate the cell with the current repo inside it:

    cd /workspace && zip -qr /tmp/wf.zip automation-workflow-engine -x "*/.git/*" "*/node_modules/*" "*__pycache__*"
    python3 - <<'EOF'
    b64 = open('/tmp/wf.b64').read().strip()
    ...
    EOF

The cell body follows. It contains no credentials: the HMAC secret is the throwaway
test value and the database password is local to the notebook VM.
"""
# Prove the n8n wiring inside this notebook VM (n8n is already installed in this session).
import base64, io, os, subprocess, sys, zipfile, shutil, time

ZIP_B64 = """<base64 of the repo zip>"""

os.makedirs('/tmp/wf', exist_ok=True)
with zipfile.ZipFile(io.BytesIO(base64.b64decode(ZIP_B64))) as z:
    z.extractall('/tmp/wf')
ROOT = '/tmp/wf/automation-workflow-engine'

os.environ['WORKFLOW_DSN'] = 'postgresql://postgres:pg@127.0.0.1:5432/postgres'
n8n = shutil.which('n8n') or '/tools/node/bin/n8n'
os.environ['N8N_BIN'] = n8n
os.environ['PYTHONPATH'] = ROOT
print('n8n at', n8n, os.path.exists(n8n))

r = subprocess.run([sys.executable, os.path.join(ROOT, 'scripts', 'n8n_integration.py')],
                   cwd=ROOT, env=dict(os.environ), text=True, capture_output=True)
print(r.stdout[-8000:])
print('STDERR:', r.stderr[-2500:])
print('exit', r.returncode)
