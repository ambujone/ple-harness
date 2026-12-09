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

"""Time cap, deliverable gate and final check.

Nothing here knows any task. It reads the paths the instruction names, checks
the files at those paths by their format, and tells the model what is missing
or broken:

- The run stops itself early: after `CAP_SEC` (5 h), or `CAP_APPS_SEC` (4 h)
  when the task serves project applications over MCP.
- After `FIRST_TURNS` model turns or a fifth of that time, whichever comes
  first, and again at half and 85% of the time, a named output that is still
  missing, broken or unfilled is reported to the model with a request to write
  a complete first version now.
- When the model says it is done, it gets one round to check its files against
  the task's stated deliverables (two if the file check still finds problems).
- After the run, a still missing `.zip` is packed from the files beside it, and
  a still missing `.md` or `.txt` gets the final message, so the grader always
  has something to read.
- If the model never wrote a final summary, `summary` writes one from the file
  check, so the final message is never empty.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import time
from typing import Any

HOUR = 3600
CAP_SEC = float(os.environ.get("CAP_SEC", 5 * HOUR))
CAP_APPS_SEC = float(os.environ.get("CAP_APPS_SEC", 4 * HOUR))
CHECKPOINTS = (0.2, 0.5, 0.85)  # shares of the time at which outputs are checked
FIRST_TURNS = 15  # the first checkpoint also comes after this many model turns
VERIFY_ROUNDS = 2
# a verify round starts only with this much time left (or a tenth of the run)
VERIFY_MIN_SEC = 600

# Paths the instruction names: absolute ones anywhere, relative ones only when
# quoted. Each must end in a file extension.
EXT = r"\.[A-Za-z][A-Za-z0-9]{0,4}"
ABSOLUTE = re.compile(r"(?<![\w.~/-])(/(?:[\w.@+-]+/)*[\w@+-][\w.@+-]*" + EXT + r")(?![\w/-])")
QUOTED = re.compile(r"[`'\"]((?:[\w.@+-]+/)+[\w@+-][\w.@+-]*" + EXT + r")[`'\"]")


def capped(left: float | None, apps: bool) -> float:
  """Returns the seconds the run may use: the task's time, at most the cap."""
  cap = CAP_APPS_SEC if apps else CAP_SEC
  return cap if left is None else min(left, cap)


def named_paths(instruction: str, workdir: str) -> list[str]:
  """Returns the file paths `instruction` names, absolute, in order, once each."""
  found = ABSOLUTE.findall(instruction)
  ends = [posixpath.normpath(a.rstrip(".,;:")) for a in found]
  # a relative path that ends an absolute one names the same file
  found += [
      posixpath.join(workdir, p) for p in QUOTED.findall(instruction)
      if not any(a.endswith("/" + posixpath.normpath(p.rstrip(".,;:")))
                 for a in ends)
  ]
  out: list[str] = []
  for p in found:
    p = posixpath.normpath(p.rstrip(".,;:"))
    if p not in out:
      out.append(p)
  return out


# Runs in the task container with python3. Prints one JSON object: for each
# path, whether it exists, its size, a problem if its format looks broken or
# its content looks unfilled, and the entries of an archive.
CHECK = r"""
import io, json, os, re, sys, zipfile
OFFICE = (".docx", ".xlsx", ".xlsm", ".pptx")
DOCS = (".md", ".tex", ".html", ".docx")
def xml_text(data):
  return re.sub(rb"<[^>]*>", b"", data).decode("utf-8", "replace")
def thin_sheets(z):
  # sheets with a header row only; empty sheets count only when all are empty
  import xml.etree.ElementTree as ET
  ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
  rel = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
  rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
  targets = {r.get("Id"): r.get("Target") for r in rels}
  rows = {}
  for sheet in ET.fromstring(z.read("xl/workbook.xml")).iter(ns + "sheet"):
    target = targets.get(sheet.get(rel), "")
    target = target.lstrip("/") if target.startswith("/") else "xl/" + target
    filled = 0
    for row in ET.fromstring(z.read(target)).iter(ns + "row"):
      if any(c.find(ns + t) is not None for c in row.iter(ns + "c") for t in ("v", "f", "is")):
        filled += 1
    rows[sheet.get("name")] = filled
  thin = [n for n, k in rows.items() if k == 1]
  return thin or ([] if any(rows.values()) else list(rows))
def content(name, data):
  # a problem with the content of a file whose format is fine, or None
  low = name.lower()
  if low.endswith((".xlsx", ".xlsm")):
    thin = thin_sheets(zipfile.ZipFile(io.BytesIO(data)))
    if thin:
      return "has sheets with no rows below the header: %s" % ", ".join(thin[:20])
  elif low.endswith(".csv") and len([l for l in data.splitlines() if l.strip()]) <= 1:
    return "has no rows below the header"
  elif low.endswith(DOCS):
    if low.endswith(".docx"):
      body = xml_text(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    else:
      body = data.decode("utf-8")
    if len("".join(body.split())) < 50:
      return "has almost no text"
  elif low.endswith(".zip"):
    z = zipfile.ZipFile(io.BytesIO(data))
    for n in z.namelist():
      if not n.endswith("/") and n.lower().endswith((".xlsx", ".xlsm", ".csv", ".zip") + DOCS):
        problem = content(n, z.read(n))
        if problem:
          return "has an entry %s that %s" % (n, problem)
  return None
def check(path):
  if EXISTS_ONLY:
    return {"exists": os.path.exists(path)}
  try:
    if os.path.getsize(path) > 300 * 2 ** 20:  # too big to read here
      return {"exists": True, "size": os.path.getsize(path)}
  except OSError:
    pass
  try:
    with open(path, "rb") as f:
      data = f.read()
  except FileNotFoundError:
    return {"exists": False}
  except IsADirectoryError:
    return {"exists": True, "dir": True}
  except OSError as e:
    return {"exists": True, "problem": "cannot be read: %s" % e}
  out = {"exists": True, "size": len(data)}
  low = path.lower()
  try:
    if not data:
      out["problem"] = "is empty"
    elif low.endswith((".zip",) + OFFICE):
      z = zipfile.ZipFile(io.BytesIO(data))
      bad = z.testzip()
      names = [n for n in z.namelist() if not n.endswith("/")]
      if bad:
        out["problem"] = "has a corrupt entry %s" % bad
      elif not names:
        out["problem"] = "is an empty archive"
      elif low.endswith(OFFICE) and "[Content_Types].xml" not in names:
        out["problem"] = "is a zip but not an Office file"
      if low.endswith(".zip"):
        out["entries"] = names[:60] + (["... %d more" % (len(names) - 60)] if len(names) > 60 else [])
    elif low.endswith(".pdf") and not data.startswith(b"%PDF-"):
      out["problem"] = "does not start with %PDF-"
    elif low.endswith(".ifc") and b"ISO-10303-21" not in data[:200]:
      out["problem"] = "has no ISO-10303-21 header"
    elif low.endswith(".json"):
      json.loads(data.decode("utf-8"))
    elif low.endswith(".py"):
      compile(data, path, "exec")
    elif low.endswith((".yaml", ".yml")):
      text = data.decode("utf-8")
      try:
        import yaml
      except ImportError:
        pass
      else:
        yaml.safe_load(text)
    elif low.endswith(".xml"):
      import xml.etree.ElementTree as ET
      ET.fromstring(data)
    elif low.endswith((".md", ".txt", ".csv", ".html", ".tex")):
      data.decode("utf-8")
  except Exception as e:
    out["problem"] = "does not parse: %s: %s" % (type(e).__name__, str(e)[:200])
  if "problem" not in out and data:
    try:
      problem = content(path, data)
    except Exception:  # a file it cannot look into is judged by its format
      problem = None
    if problem:
      out["problem"] = problem
  return out
print(json.dumps({p: check(p) for p in PATHS}))
"""


def check_command(paths: list[str], exists_only: bool = False) -> str:
  """Returns a bash command that checks `paths` in the task container."""
  script = f"PATHS = {json.dumps(paths)}\nEXISTS_ONLY = {exists_only}\n{CHECK}"
  return "python3 - <<'GATE_EOF'\n" + script + "\nGATE_EOF"


def describe(path: str, fact: dict[str, Any]) -> str:
  """Returns one line about a checked file for the model."""
  if not fact.get("exists"):
    return f"- {path}: missing"
  if fact.get("dir"):
    return f"- {path}: is a folder"
  if fact.get("problem"):
    return f"- {path}: {fact['problem']}"
  line = f"- {path}: ok, {fact.get('size', 0)} bytes"
  if fact.get("entries"):
    line += "; contains " + ", ".join(fact["entries"])
  return line


def broken(fact: dict[str, Any]) -> bool:
  return not fact.get("exists") or bool(fact.get("problem"))


# Packs a missing archive from the files beside it, or writes the final message
# into a missing text file. Never replaces a file that exists.
RESCUE = r'''
import os, sys, zipfile
path = sys.argv[1]
with open(sys.argv[2], encoding="utf-8") as f:
  message = f.read()
if os.path.exists(path):
  sys.exit(0)
folder = os.path.dirname(path)
if path.lower().endswith(".zip"):
  # a zip named at the top of the file system would pack the whole container
  if folder in ("", "/", "/tmp", "/root", "/home"):
    sys.exit(0)
  files, size = [], 0
  for root, _, names in os.walk(folder):
    for n in names:
      full = os.path.join(root, n)
      # skip placeholders such as .keep: a zip of only those is no deliverable
      if (os.path.isfile(full) and not os.path.islink(full) and full != path
          and not n.startswith(".") and os.path.getsize(full) > 0):
        files.append(full)
        size += os.path.getsize(full)
    if len(files) > 5000 or size > 400 * 2 ** 20:
      print("not packing %s: too many or too large files beside it" % path)
      sys.exit(0)
  if files:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
      for f in sorted(files):
        z.write(f, os.path.relpath(f, folder))
    print("packed %d files into %s" % (len(files), path))
elif message.strip():
  os.makedirs(folder, exist_ok=True)
  with open(path, "w", encoding="utf-8") as f:
    f.write(message)
  print("wrote the final message to %s" % path)
'''
RESCUABLE = (".zip", ".md", ".txt")
SCRATCH = "/tmp/.gate"


def quote(text: str) -> str:
  return "'" + text.replace("'", "'\\''") + "'"


class Gate:
  """Checks a session's named outputs at checkpoints and at the end."""

  def __init__(self, session: Any):
    self.session = session
    self.outputs: list[str] = []  # named paths that did not exist at the start
    self.total: float | None = None
    self.start = time.monotonic()
    self.passed: set[float] = set()
    self.rounds = 0
    self.written: list[str] = []  # paths the model wrote with write_file

  def cap(self) -> None:
    """Moves the session's deadline to the capped time."""
    left = self.session.time_left()
    self.total = capped(left, bool(self.session.mcp_servers))
    self.start = time.monotonic()
    self.session.deadline = self.start + self.total

  async def check(
      self, paths: list[str], exists_only: bool = False
  ) -> dict[str, dict[str, Any]] | None:
    """Checks `paths` in the container; `None` if the check could not run."""
    if not paths:
      return {}
    try:
      result = await self.session.exec(check_command(paths, exists_only), 60)
      facts = json.loads(result["output"].strip().splitlines()[-1])
    except Exception as exc:  # pylint: disable=broad-except
      await self.session.log(f"gate: file check failed: {exc}"[:300])
      return None
    return facts if isinstance(facts, dict) else None

  async def begin(self) -> None:
    """Records which named paths do not exist yet: those are the outputs."""
    paths = named_paths(self.session.instruction, self.session.workdir)
    facts = await self.check(paths, exists_only=True)
    if facts is None:
      self.outputs = []
    else:
      self.outputs = [p for p in paths if not facts.get(p, {}).get("exists")]
    await self.session.log(f"gate: outputs named in the task: {self.outputs}")

  def used(self) -> float:
    if not self.total:
      return 0.0
    return (time.monotonic() - self.start) / self.total

  async def checkpoint(self, turns: int = 0) -> str:
    """Returns a note for the model when a checkpoint finds missing outputs."""
    used = self.used()
    due = [
        c for c in CHECKPOINTS if c not in self.passed
        and (c <= used or (c == CHECKPOINTS[0] and turns >= FIRST_TURNS))
    ]
    if not due or not self.outputs:
      return ""
    self.passed.update(due)
    facts = await self.check(self.outputs)
    if not facts:
      return ""
    bad = [p for p in self.outputs if broken(facts.get(p, {}))]
    if not bad:
      return ""
    lines = "\n".join(describe(p, facts.get(p, {})) for p in bad)
    return (
        f"\n\n[{int(used * 100)}% of your time is used, in {turns} turns."
        f" These paths named in the task are not ready:\n{lines}\nIf they"
        " are deliverables, write a complete first version of each now, in"
        " the stated format and with real values, not placeholders, then keep"
        " improving it.]"
    )

  async def review(self) -> str:
    """Returns a request to check the work, or "" to accept the answer."""
    left = self.session.time_left()
    floor = VERIFY_MIN_SEC if self.total is None else min(VERIFY_MIN_SEC, self.total / 10)
    if self.rounds >= VERIFY_ROUNDS or (left is not None and left < floor):
      return ""
    facts = await self.check(self.outputs) if self.outputs else {}
    bad = [p for p in self.outputs if facts and broken(facts.get(p, {}))]
    if self.rounds >= 1 and not bad:
      return ""
    self.rounds += 1
    report = ""
    if facts:
      report = "\n\nA file check of the paths the task names:\n" + "\n".join(
          describe(p, facts.get(p, {})) for p in self.outputs
      )
    return (
        "Before you finish, check your work against the task once more."
        " Reread what it asks you to deliver: every file, at the exact path"
        " and name, in the stated format, with every section, table, column"
        " or field it lists, and any record it asks you to update in its"
        " applications. Open your files and fix anything missing or wrong."
        " Do not start new work beyond that."
        + report
        + "\n\nThen answer with your final summary: each deliverable's path"
        " and the key results."
    )

  async def summary(self) -> str:
    """Returns a final message from the file check, for a model that wrote none."""
    paths = self.outputs + [p for p in self.written if p not in self.outputs]
    facts = await self.check(paths[:50]) if paths else {}
    lines = [describe(p, facts.get(p, {})) for p in paths[:50]] if facts else []
    return "\n".join(
        ["The run ended before the model wrote a final summary."]
        + (["Files the task names or the model wrote, at the end:"] + lines
           if lines else [])
    )

  async def rescue(self, message: str) -> None:
    """Fills in still missing outputs where a generic fallback exists."""
    left = self.session.time_left()
    todo = [p for p in self.outputs if p.lower().endswith(RESCUABLE)]
    if not todo or self.session.cancelled.is_set() or (
        left is not None and left < 15
    ):
      return
    facts = await self.check(todo, exists_only=True)
    if facts is None:
      return
    script, note = f"{SCRATCH}/rescue.py", f"{SCRATCH}/message.txt"
    for p in todo:
      if facts.get(p, {}).get("exists"):
        continue
      try:
        await self.session.write_file(script, RESCUE)
        await self.session.write_file(note, message or "")
        result = await self.session.exec(
            f"python3 {script} {quote(p)} {note}", 30
        )
        await self.session.log(f"gate: rescue {p}: {result['output'][:300]}")
      except Exception as exc:  # pylint: disable=broad-except
        await self.session.log(f"gate: rescue {p} failed: {exc}"[:300])
