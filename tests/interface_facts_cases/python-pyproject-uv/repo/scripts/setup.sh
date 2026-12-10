#!/usr/bin/env bash
set -euo pipefail
pip install httpx==0.27.0 'rich>=13' # dev tools
npm install -g typescript@5.4.5
npm install -f acme-forced@2.0.0
uv tool install pre-commit==3.7.1
pip install -v acme-verbose
pip install -r requirements.txt
