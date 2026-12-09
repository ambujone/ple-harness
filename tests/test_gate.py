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

"""Tests for gate.py and its hooks in serve.py, without a model or Docker.

Run from the repository root: python -m unittest discover tests
A fake session runs the harness's commands with the local bash and python3.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gate  # pylint: disable=g-import-not-at-top
import serve  # pylint: disable=g-import-not-at-top

gate.SCRATCH = tempfile.mkdtemp()  # the rescue script's folder


class FakeSession:
  """Runs requests on this machine, like the task container would."""

  def __init__(self, instruction, workdir, left=None, mcp=False):
    self.instruction = instruction
    self.workdir = workdir
    self.limits = {"exec_timeout_sec": 600}
    self.mcp_servers = [{"name": "apps", "url": "http://x/mcp/"}] if mcp else []
    self.deadline = None if left is None else time.monotonic() + left
    self.final_message = ""
    self.cancelled = asyncio.Event()
    self.logs = []

  def time_left(self):
    return None if self.deadline is None else self.deadline - time.monotonic()

  async def exec(self, command, timeout_sec=120):
    done = subprocess.run(
        ["bash", "-c", command], cwd=self.workdir, capture_output=True,
        text=True, timeout=timeout_sec, check=False,
    )
    return {"exit_code": done.returncode, "output": done.stdout + done.stderr,
            "truncated": False, "timed_out": False}

  async def read_file(self, path):
    with open(os.path.join(self.workdir, path), "rb") as f:
      return f.read()

  async def write_file(self, path, data, append=False):
    path = os.path.join(self.workdir, path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = data.encode() if isinstance(data, str) else data
    with open(path, "ab" if append else "wb") as f:
      f.write(data)
    return os.path.getsize(path)

  async def log(self, text):
    self.logs.append(text)

  async def usage(self, *args):
    pass


def run(coro):
  return asyncio.run(coro)


class PureTest(unittest.TestCase):

  def test_capped(self):
    self.assertEqual(gate.capped(None, False), 5 * 3600)
    self.assertEqual(gate.capped(None, True), 4 * 3600)
    self.assertEqual(gate.capped(21600, False), 5 * 3600)
    self.assertEqual(gate.capped(21600, True), 4 * 3600)
    self.assertEqual(gate.capped(600, True), 600)

  def test_named_paths(self):
    text = (
        "Read /app/files/spec.pdf and the server at http://127.0.0.1:8000/mcp/."
        " Save the memo as `output/memo.docx`, then zip everything to"
        " /filesystem/job/output/submission.zip. Also see"
        " https://example.com/a/b.pdf and /filesystem/job/output/submission.zip;"
        " the folder /app/output/ is yours."
    )
    self.assertEqual(
        gate.named_paths(text, "/app"),
        ["/app/files/spec.pdf", "/filesystem/job/output/submission.zip",
         "/app/output/memo.docx"],
    )

  def test_relative_path_that_ends_an_absolute_one(self):
    text = ("Zip the results as `output/submission.zip` and save it to"
            " /filesystem/job/output/submission.zip.")
    self.assertEqual(gate.named_paths(text, "/filesystem"),
                     ["/filesystem/job/output/submission.zip"])


class ContainerScriptTest(unittest.TestCase):
  """The check and rescue scripts, run with this machine's python3."""

  def setUp(self):
    self.dir = tempfile.mkdtemp()

  def path(self, name, data=None):
    p = os.path.join(self.dir, name)
    if data is not None:
      os.makedirs(os.path.dirname(p), exist_ok=True)
      with open(p, "wb") as f:
        f.write(data)
    return p

  def facts(self, paths, exists_only=False):
    session = FakeSession("", self.dir)
    out = run(session.exec(gate.check_command(paths, exists_only)))["output"]
    return json.loads(out.strip().splitlines()[-1])

  def test_formats(self):
    good_zip = self.path("good.zip")
    with zipfile.ZipFile(good_zip, "w") as z:
      z.writestr("a.csv", "x,y\n1,2\n")
    fake_docx = self.path("memo.docx")
    with zipfile.ZipFile(fake_docx, "w") as z:
      z.writestr("word/document.xml", "<w/>")
    paths = {
        "good": good_zip,
        "docx": fake_docx,
        "corrupt": self.path("bad.zip", b"PK\x03\x04 not really"),
        "empty": self.path("e.md", b""),
        "json": self.path("x.json", b"{oops"),
        "py": self.path("s.py", b"def f(:\n"),
        "pdf": self.path("r.pdf", b"%PDF-1.7\n..."),
        "notpdf": self.path("n.pdf", b"hello"),
        "ifc": self.path("m.ifc", b"ISO-10303-21;\nHEADER;"),
        "missing": self.path("nothing.xlsx"),
    }
    facts = self.facts(list(paths.values()))
    f = {k: facts[p] for k, p in paths.items()}
    self.assertEqual(f["good"].get("problem"), None)
    self.assertEqual(f["good"]["entries"], ["a.csv"])
    self.assertIn("not an Office file", f["docx"]["problem"])
    self.assertIn("does not parse", f["corrupt"]["problem"])
    self.assertEqual(f["empty"]["problem"], "is empty")
    self.assertIn("JSONDecodeError", f["json"]["problem"])
    self.assertIn("SyntaxError", f["py"]["problem"])
    self.assertNotIn("problem", f["pdf"])
    self.assertIn("%PDF-", f["notpdf"]["problem"])
    self.assertNotIn("problem", f["ifc"])
    self.assertEqual(f["missing"], {"exists": False})
    self.assertTrue(all(gate.broken(f[k]) for k in
                        ("docx", "corrupt", "empty", "json", "py", "notpdf",
                         "missing")))
    self.assertEqual(self.facts([good_zip], exists_only=True),
                     {good_zip: {"exists": True}})

  def test_rescue(self):
    out = self.path("job/output/submission.zip")
    self.path("job/output/notes.md", b"# notes\n")
    self.path("job/output/data/results.csv", b"a,b\n")
    self.path("job/output/.keep", b"")
    memo = self.path("job/report/memo.md")
    kept = self.path("job/keep.txt", b"mine")
    session = FakeSession("", self.dir)
    checks = gate.Gate(session)
    checks.outputs = [out, memo, kept, self.path("job/model.ifc")]
    run(checks.rescue("Summary: done."))
    with zipfile.ZipFile(out) as z:
      self.assertEqual(sorted(z.namelist()),
                       ["data/results.csv", "notes.md"])
    with open(memo, encoding="utf-8") as f:
      self.assertEqual(f.read(), "Summary: done.")
    with open(kept, "rb") as f:
      self.assertEqual(f.read(), b"mine")
    self.assertFalse(os.path.exists(self.path("job/model.ifc")))

  def test_rescue_skips_top_level_zip(self):
    top = "/ple-gate-test-%d.zip" % os.getpid()
    checks = gate.Gate(FakeSession("", self.dir))
    checks.outputs = [top]
    run(checks.rescue("Summary: done."))
    self.assertFalse(os.path.exists(top))


class GateTest(unittest.TestCase):

  def setUp(self):
    self.dir = tempfile.mkdtemp()
    self.out = os.path.join(self.dir, "output", "submission.zip")
    self.spec = os.path.join(self.dir, "spec.md")
    with open(self.spec, "w", encoding="utf-8") as f:
      f.write("spec")
    self.instruction = f"Read {self.spec}. Deliver {self.out}."

  def test_cap_moves_the_deadline(self):
    session = FakeSession(self.instruction, self.dir, left=6 * 3600, mcp=True)
    gate.Gate(session).cap()
    self.assertAlmostEqual(session.time_left(), 4 * 3600, delta=5)
    session = FakeSession(self.instruction, self.dir, left=6 * 3600)
    gate.Gate(session).cap()
    self.assertAlmostEqual(session.time_left(), 5 * 3600, delta=5)
    session = FakeSession(self.instruction, self.dir, left=120)
    gate.Gate(session).cap()
    self.assertAlmostEqual(session.time_left(), 120, delta=5)

  def test_checkpoints_and_review(self):
    session = FakeSession(self.instruction, self.dir, left=1000)
    checks = gate.Gate(session)
    checks.cap()
    run(checks.begin())
    self.assertEqual(checks.outputs, [self.out])  # the spec exists: an input
    self.assertEqual(run(checks.checkpoint()), "")  # too early
    checks.start -= 520  # 52% used
    note = run(checks.checkpoint())
    self.assertIn("50% of your time is used", note)
    self.assertIn(f"{self.out}: missing", note)
    self.assertEqual(run(checks.checkpoint()), "")  # once per checkpoint
    # first review always runs and reports the file check
    first = run(checks.review())
    self.assertIn("check your work against the task", first)
    self.assertIn(f"{self.out}: missing", first)
    # still broken: a second round; then no more
    self.assertIn("missing", run(checks.review()))
    self.assertEqual(run(checks.review()), "")

  def test_review_stops_when_fixed(self):
    session = FakeSession(self.instruction, self.dir, left=1000)
    checks = gate.Gate(session)
    checks.cap()
    run(checks.begin())
    self.assertTrue(run(checks.review()))
    os.makedirs(os.path.dirname(self.out))
    with zipfile.ZipFile(self.out, "w") as z:
      z.writestr("a.md", "x")
    self.assertEqual(run(checks.review()), "")

  def test_review_skipped_near_the_end(self):
    session = FakeSession(self.instruction, self.dir, left=1000)
    checks = gate.Gate(session)
    checks.cap()
    session.deadline = time.monotonic() + 30
    self.assertEqual(run(checks.review()), "")


def reply(text="", calls=None, finish="stop"):
  r = serve.Reply()
  r.text, r.finish = text, finish
  for n, (name, args) in enumerate(calls or []):
    r.calls[n] = {"id": f"c{n}", "name": name, "arguments": json.dumps(args),
                  "extra": {}, "function_extra": {}}
  if calls:
    r.finish = "tool_calls"
  return r


class LoopTest(unittest.TestCase):
  """serve.solve with a scripted model: the hooks fire where expected."""

  def test_verify_round_and_rescue(self):
    folder = tempfile.mkdtemp()
    out = os.path.join(folder, "output", "submission.zip")
    part = os.path.join(folder, "output", "basis.md")
    session = FakeSession(f"Write the package to {out}.", folder, left=3600)
    script = [
        reply(calls=[("write_file", {"path": part, "content": "# basis"})]),
        reply("Done: wrote basis.md."),  # forgot the zip: review asks again
        reply("Checked. basis.md is the deliverable."),  # still no zip
        reply("Final: basis.md."),  # the second round's answer is accepted
    ]
    seen = []

    async def complete(agent, tool_choice="auto", reserve=None, head=None):
      seen.append(agent.messages[-1]["content"])
      return script.pop(0)

    with mock.patch.object(serve.Agent, "complete", complete), \
         mock.patch.object(serve.Agent, "connect_mcp",
                           mock.AsyncMock(return_value="")):
      answer = run(serve.solve(session))
    self.assertEqual(answer, "Final: basis.md.")
    self.assertFalse(script)
    self.assertIn("check your work against the task", seen[2])
    self.assertIn(f"{out}: missing", seen[3])
    with zipfile.ZipFile(out) as z:  # packed by the rescue
      self.assertEqual(z.namelist(), ["basis.md"])


if __name__ == "__main__":
  unittest.main()
