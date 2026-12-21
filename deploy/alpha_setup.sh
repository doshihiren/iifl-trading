#!/usr/bin/env bash
# Awelion Alpha: build an isolated virtualenv, run tests, install the worker unit.
# Touches ONLY /root/iifl-alpha-runtime and the two iifl-alpha-* services.
# Never modifies /root/iifl, /root/iifl/venv, iifl-web, iifl-bot or sbc-swing.
set -euo pipefail

BETA=/root/iifl-alpha-beta
RUNTIME=/root/iifl-alpha-runtime
VENV=$RUNTIME/venv

echo "== 1. Diagnose existing Python paths (read-only) =="
for p in /root/iifl/venv/bin/python /root/iifl/venv/bin/python3 /root/iifl/venv/bin/gunicorn; do
  if [ -e "$p" ]; then echo "  found   $p"; else echo "  MISSING $p"; fi
done
command -v python3 >/dev/null || { echo "python3 not installed"; exit 1; }
echo "  system: $(python3 --version)"

echo "== 2. Isolated Alpha virtualenv at $VENV =="
mkdir -p "$RUNTIME/data"
if [ ! -x "$VENV/bin/python" ]; then
  rm -rf "$VENV"
  if ! python3 -m venv "$VENV"; then
    echo "venv module missing. Run:  apt-get install -y python3-venv   then re-run this script."
    exit 1
  fi
fi
"$VENV/bin/python" -m pip install -q --upgrade pip
"$VENV/bin/python" -m pip install -q -r "$BETA/requirements.txt"
echo "  venv ok: $("$VENV/bin/python" --version)"

echo "== 3. Backend tests =="
cd "$BETA"
"$VENV/bin/python" -m unittest discover -s tests -p 'test_alpha*.py' -v

echo "== 4. Install Alpha worker unit =="
install -m 644 "$BETA/deploy/iifl-alpha-worker.service" /etc/systemd/system/iifl-alpha-worker.service

# Beta dashboard: only if its current executable is missing, point it at the Alpha venv.
WEB_EXEC=$(systemctl show -p ExecStart --value iifl-alpha-beta.service 2>/dev/null | sed -n 's/.*path=\([^ ;]*\).*/\1/p')
echo "  iifl-alpha-beta executable: ${WEB_EXEC:-<unknown>}"
if [ -n "${WEB_EXEC:-}" ] && [ ! -e "$WEB_EXEC" ]; then
  echo "  executable missing -> adding drop-in using Alpha venv gunicorn on 127.0.0.1:5016"
  mkdir -p /etc/systemd/system/iifl-alpha-beta.service.d
  cat > /etc/systemd/system/iifl-alpha-beta.service.d/alpha-venv.conf <<EOF
[Service]
WorkingDirectory=$BETA
Environment=IIFL_ENV_FILE=/root/iifl/.env
Environment=ALPHA_PAPER_DB=$RUNTIME/alpha-paper.sqlite3
ExecStart=
ExecStart=$VENV/bin/gunicorn --workers 1 --threads 4 --bind 127.0.0.1:5016 --timeout 120 --access-logfile - app:app
EOF
fi
systemctl daemon-reload
echo "== Setup done. Production services were not touched. =="
