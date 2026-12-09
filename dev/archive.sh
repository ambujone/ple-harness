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

# Encrypts a run folder for upload. The task folders the eval downloads (instruction, inputs and graders under
# <run>/eval/tasks) are left out, so the archive holds only our own outputs and logs.
#   RUN_ARCHIVE_KEY=... dev/archive.sh <run folder> <archive file>
# Decrypt with:
#   openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass env:RUN_ARCHIVE_KEY -in <archive file> | tar xz
set -euo pipefail
run="${1:?usage: archive.sh <run folder> <archive file>}"
out="${2:?usage: archive.sh <run folder> <archive file>}"
: "${RUN_ARCHIVE_KEY:?set RUN_ARCHIVE_KEY; nothing is archived unencrypted}"
name="$(basename "$run")"
tar czf - -C "$(dirname "$run")" --exclude "$name/eval/tasks" "$name" \
  | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:RUN_ARCHIVE_KEY -out "$out"
