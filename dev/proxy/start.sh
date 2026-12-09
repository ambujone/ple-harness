#!/usr/bin/env bash

# Copyright 2026 Ambuj A.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Serves the google-cloud model names from the Gemini API, for local and CI runs.
#   export GEMINI_API_KEY=... MODEL_PROXY_KEY=$(openssl rand -hex 24)
#   dev/proxy/start.sh <path to the google-research/ple kit> &
#   export MODEL_PROXY_URL=http://localhost:4000
set -euo pipefail
kit="${1:?usage: start.sh <path to the ple kit clone>}"
: "${GEMINI_API_KEY:?set GEMINI_API_KEY}"
: "${MODEL_PROXY_KEY:?set MODEL_PROXY_KEY to the key clients will present}"
work="$(mktemp -d)"
cp "$(dirname "$0")/config.yaml" "$work/"
cp "$kit/kit/model_proxy/effort_default.py" "$kit/kit/model_proxy/judge_fallback.py" "$work/"
exec uv run --no-project --python 3.11 --with 'litellm[proxy,google]==1.90.0' litellm \
  --config "$work/config.yaml" --host "${MODEL_PROXY_HOST:-0.0.0.0}" --port "${MODEL_PROXY_PORT:-4000}"
