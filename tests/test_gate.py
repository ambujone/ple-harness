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
import types
import unittest
import zipfile
from unittest import mock

import openai

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gate  # pylint: disable=g-import-not-at-top
import serve  # pylint: disable=g-import-not-at-top

gate.SCRATCH = tempfile.mkdtemp()  # the rescue script's folder
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def workbook(path, sheets):
  """Writes a minimal .xlsx with `sheets`: {name: rows of inline strings}."""
  main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
  rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
  with zipfile.ZipFile(path, "w") as z:
    z.writestr("[Content_Types].xml", "<Types/>")
    z.writestr("xl/workbook.xml", f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets>' + "".join(
        f'<sheet name="{n}" sheetId="{i}" r:id="rId{i}"/>'
        for i, n in enumerate(sheets, 1)) + "</sheets></workbook>")
    z.writestr("xl/_rels/workbook.xml.rels", "<Relationships>" + "".join(
        f'<Relationship Id="rId{i}" Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheets) + 1)) + "</Relationships>")
    for i, rows in enumerate(sheets.values(), 1):
      z.writestr(f"xl/worksheets/sheet{i}.xml", f'<worksheet xmlns="{main}"><sheetData>' + "".join(
          "<row>" + "".join(f'<c t="inlineStr"><is><t>{v}</t></is></c>' for v in r) + "</row>"
          for r in rows) + "</sheetData></worksheet>")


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

  def test_unfilled_content(self):
    header = [["item", "value"]]
    filled = header + [["load", "12.5"]]
    workbook(self.path("full.xlsx"), {"loads": filled, "notes": []})
    workbook(self.path("thin.xlsx"), {"loads": filled, "checks": header})
    workbook(self.path("blank.xlsx"), {"Sheet": []})
    package = self.path("package.zip")
    with zipfile.ZipFile(package, "w") as z:
      z.write(self.path("thin.xlsx"), "out/thin.xlsx")
      z.writestr("out/report.md", "# Report\n" + "The checks pass with margin. " * 5)
    paths = {
        "full": self.path("full.xlsx"),
        "thin": self.path("thin.xlsx"),
        "blank": self.path("blank.xlsx"),
        "package": package,
        "csv": self.path("t.csv", b"item,value\n"),
        "csv_ok": self.path("u.csv", b"item,value\nload,12.5\n"),
        "md": self.path("m.md", b"# Calculation report\n\nTBD\n"),
        "txt": self.path("a.txt", b"42 kN"),
    }
    facts = self.facts(list(paths.values()))
    f = {k: facts[p].get("problem") for k, p in paths.items()}
    self.assertIsNone(f["full"])
    self.assertEqual(f["thin"], "has sheets with no rows below the header: checks")
    self.assertIn("Sheet", f["blank"])
    self.assertEqual(f["package"], "has an entry out/thin.xlsx that has sheets"
                     " with no rows below the header: checks")
    self.assertEqual(f["csv"], "has no rows below the header")
    self.assertIsNone(f["csv_ok"])
    self.assertEqual(f["md"], "has almost no text")
    self.assertIsNone(f["txt"])  # a short answer can be the whole deliverable

  def test_archive_leaves_out_task_folders(self):
    run_dir = os.path.join(self.dir, "run")
    for name in ("eval/tasks/t1/instruction.md", "eval/tasks/t1/tests/test.py",
                 "eval/attempt1/jobs/dev/t1/agent/serve.log",
                 "eval/artifacts/t1/final_message.md", "proxy.log"):
      self.path(os.path.join("run", name), b"x")
    archive = os.path.join(self.dir, "run.tar.gz.enc")
    env = dict(os.environ, RUN_ARCHIVE_KEY="test-only")
    subprocess.run([os.path.join(ROOT, "dev", "archive.sh"), run_dir, archive],
                   env=env, check=True)
    listing = subprocess.run(
        "openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000"
        f" -pass env:RUN_ARCHIVE_KEY -in {archive} | tar tzf -",
        shell=True, env=env, capture_output=True, text=True, check=True,
    ).stdout.split()
    files = sorted(n for n in listing if not n.endswith("/"))
    self.assertEqual(files, ["run/eval/artifacts/t1/final_message.md",
                             "run/eval/attempt1/jobs/dev/t1/agent/serve.log",
                             "run/proxy.log"])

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
    self.assertEqual(run(checks.checkpoint(3)), "")  # too early
    note = run(checks.checkpoint(gate.FIRST_TURNS))  # early by turns
    self.assertIn(f"0% of your time is used, in {gate.FIRST_TURNS} turns", note)
    self.assertIn(f"{self.out}: missing", note)
    self.assertEqual(run(checks.checkpoint(20)), "")  # once per checkpoint
    checks.start -= 520  # 52% used
    self.assertIn("52% of your time is used", run(checks.checkpoint(21)))
    self.assertEqual(run(checks.checkpoint(22)), "")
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
      z.writestr("a.md", "The design checks pass. " * 4)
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


  def test_summary_without_the_model(self):
    """A run whose wrap-up call fails still ends with a final message."""
    folder = tempfile.mkdtemp()
    out = os.path.join(folder, "output", "report.xlsx")
    part = os.path.join(folder, "work", "calc.py")
    session = FakeSession(f"Write the report to {out}.", folder, left=3600)
    calls = []

    async def complete(agent, tool_choice="auto", reserve=None, head=None):
      calls.append(tool_choice)
      if len(calls) == 1:
        return reply(calls=[("write_file", {"path": part, "content": "x = 1"})])
      raise serve.OutOfTime("quota used up")

    with mock.patch.object(serve.Agent, "complete", complete), \
         mock.patch.object(serve.Agent, "connect_mcp",
                           mock.AsyncMock(return_value="")):
      answer = run(serve.solve(session))
    self.assertEqual(calls, ["auto", "auto", "none"])  # the wrap-up call failed
    self.assertEqual(answer, "\n".join([
        "The run ended before the model wrote a final summary.",
        "Files the task names or the model wrote, at the end:",
        f"- {out}: missing",
        f"- {part}: ok, 5 bytes",
    ]))


class RetryTest(unittest.TestCase):

  DAILY = ('{"error": {"code": 429, "details": [{"violations": [{"quotaId":'
           ' "GenerateRequestsPerDayPerProjectPerModel-FreeTier", "quotaValue":'
           ' "20"}]}, {"retryDelay": "82804s"}]}}')
  MINUTE = ('{"error": {"code": 429, "details": [{"violations": [{"quotaId":'
            ' "GenerateContentInputTokensPerModelPerMinute-FreeTier",'
            ' "quotaValue": "16000"}]}, {"retryDelay": "20s"}]}}')

  def test_used_up(self):
    self.assertTrue(serve.used_up(self.DAILY))
    self.assertTrue(serve.used_up('\\"retryDelay\\": \\"7200s\\"'))
    self.assertFalse(serve.used_up(self.MINUTE))
    self.assertFalse(serve.used_up("Error code: 429 - rate limited"))

  def error(self, body):
    response = mock.Mock(status_code=429, headers={})
    return openai.RateLimitError(f"Error code: 429 - {body}", response=response,
                                 body=None)

  def test_daily_quota_stops_at_once(self):
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    sleep = mock.AsyncMock()
    with mock.patch.object(serve.Agent, "stream",
                           mock.AsyncMock(side_effect=self.error(self.DAILY))), \
         mock.patch.object(serve.asyncio, "sleep", sleep):
      with self.assertRaises(serve.OutOfTime):
        run(agent.complete())
    sleep.assert_not_called()

  def test_minute_quota_is_retried(self):
    """It waits the retry delay and then paces calls by the quota."""
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    stream = mock.AsyncMock(side_effect=[self.error(self.MINUTE), reply("ok")])
    with mock.patch.object(serve.Agent, "stream", stream), \
         mock.patch.object(serve.Agent, "record", mock.AsyncMock()), \
         mock.patch.object(serve.asyncio, "sleep", mock.AsyncMock()) as sleep:
      self.assertEqual(run(agent.complete()).text, "ok")
    sleep.assert_called_once_with(21)
    self.assertEqual(agent.pace.limit, 16000)
    self.assertEqual(agent.compact_at(), 12000)

  def passed_on(self, body, status=403):
    """A quota error as LiteLLM passed one on from a streamed call."""
    response = mock.Mock(status_code=status, headers={})
    return openai.PermissionDeniedError(
        f"Error code: {status} - {{'error': {{'message': 'litellm."
        f"BadRequestError: {body}'}}}}", response=response, body=None)

  def test_minute_quota_under_another_status(self):
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    stream = mock.AsyncMock(
        side_effect=[self.passed_on(self.MINUTE), reply("ok")])
    with mock.patch.object(serve.Agent, "stream", stream), \
         mock.patch.object(serve.Agent, "record", mock.AsyncMock()), \
         mock.patch.object(serve.asyncio, "sleep", mock.AsyncMock()) as sleep:
      self.assertEqual(run(agent.complete()).text, "ok")
    sleep.assert_called_once_with(21)
    self.assertEqual(agent.pace.limit, 16000)

  def test_daily_quota_under_another_status(self):
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    stream = mock.AsyncMock(side_effect=self.passed_on(self.DAILY))
    with mock.patch.object(serve.Agent, "stream", stream), \
         mock.patch.object(serve.asyncio, "sleep", mock.AsyncMock()) as sleep:
      with self.assertRaises(serve.OutOfTime):
        run(agent.complete())
    sleep.assert_not_called()

  def test_other_refusals_end_the_call(self):
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    denied = self.passed_on("API key not valid")
    with mock.patch.object(serve.Agent, "stream",
                           mock.AsyncMock(side_effect=denied)), \
         mock.patch.object(serve.asyncio, "sleep", mock.AsyncMock()) as sleep:
      with self.assertRaises(openai.PermissionDeniedError):
        run(agent.complete())
    sleep.assert_not_called()

  def test_quota_error_inside_the_stream_is_retried(self):
    said = {"message": self.MINUTE, "type": "invalid_request_error"}
    self.assertIsInstance(serve.stream_error(said), serve.StreamCut)

  def test_busy_server_waits_grow(self):
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    busy = openai.InternalServerError(
        "Error code: 503 - high demand",
        response=mock.Mock(status_code=503, headers={}), body=None)
    stream = mock.AsyncMock(side_effect=[busy, busy, reply("ok")])
    with mock.patch.object(serve.Agent, "stream", stream), \
         mock.patch.object(serve.Agent, "record", mock.AsyncMock()), \
         mock.patch.object(serve.asyncio, "sleep", mock.AsyncMock()) as sleep:
      self.assertEqual(run(agent.complete()).text, "ok")
    self.assertEqual([c.args[0] for c in sleep.call_args_list],
                     list(serve.RETRY_WAITS[:2]))


  def test_thinking_refused(self):
    """A model without thinking gets the call again without an effort."""
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    refused = openai.BadRequestError(
        'Error code: 400 - {"error": {"message": "Thinking budget is not'
        ' supported for this model.", "status": "INVALID_ARGUMENT"}}',
        response=mock.Mock(status_code=400, headers={}), body=None)
    stream = mock.AsyncMock(side_effect=[refused, reply("ok")])
    with mock.patch.object(serve.Agent, "stream", stream), \
         mock.patch.object(serve.Agent, "record", mock.AsyncMock()):
      self.assertEqual(run(agent.complete()).text, "ok")
    self.assertEqual(agent.effort, {})


class PacerTest(unittest.TestCase):

  def test_waits_for_room_in_the_last_minute(self):
    pace = serve.Pacer(15000)
    pace.add(0, 6000)
    pace.add(20, 6000)
    self.assertEqual(pace.delay(3000, now=30), 0)
    self.assertEqual(pace.delay(4000, now=30), 30)  # until the first leaves
    self.assertEqual(pace.delay(10000, now=30), 50)  # until both leave
    self.assertEqual(pace.delay(20000, now=30), 50)  # too big: a clear minute
    self.assertEqual(pace.delay(10000, now=81), 0)
    self.assertEqual(len(pace.sent), 0)

  def test_no_limit(self):
    pace = serve.Pacer(0)
    pace.add(0, 10**6)
    self.assertEqual(pace.delay(10**6, now=1), 0)

  def test_stream_waits(self):
    """A call waits when the last minute's prompts leave no room for it."""
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    agent.pace.limit = 1000
    agent.pace.add(serve.time.monotonic(), 900)
    usage = types.SimpleNamespace(prompt_tokens=500, completion_tokens=1,
                                  prompt_tokens_details=None)
    chunk = types.SimpleNamespace(usage=usage, choices=[types.SimpleNamespace(
        finish_reason="stop",
        delta=types.SimpleNamespace(content="ok", tool_calls=None))])

    async def chunks():
      yield chunk

    create = mock.AsyncMock(return_value=chunks())
    with mock.patch.object(serve.client.chat.completions, "create", create), \
         mock.patch.object(serve.asyncio, "sleep", mock.AsyncMock()) as sleep:
      got = run(agent.stream([{"role": "user", "content": "hi"}], "auto", 0))
    self.assertEqual(got.text, "ok")
    self.assertGreater(sleep.call_args.args[0], 55)
    self.assertEqual(agent.pace.sent[-1][1], 500)  # the measured prompt

  def test_failed_call_counts(self):
    """A prompt the endpoint failed on still counts toward the minute."""
    agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
    agent.pace.limit = 1000
    busy = openai.InternalServerError(
        "Error code: 503 - high demand",
        response=mock.Mock(status_code=503, headers={}), body=None)
    create = mock.AsyncMock(side_effect=busy)
    messages = [{"role": "user", "content": "hi " * 400}]
    with mock.patch.object(serve.client.chat.completions, "create", create):
      with self.assertRaises(openai.InternalServerError):
        run(agent.stream(messages, "auto", 0))
    self.assertEqual(len(agent.pace.sent), 1)
    self.assertEqual(agent.pace.sent[0][1], agent.estimate_tokens(messages))


class BudgetTest(unittest.TestCase):
  """Trimming keeps the prompt under a small COMPACT_AT_TOKENS budget."""

  BUDGET = 12000

  def setUp(self):
    patch = mock.patch.object(serve, "COMPACT_AT_TOKENS", self.BUDGET)
    patch.start()
    self.addCleanup(patch.stop)
    self.agent = serve.Agent(
        FakeSession("", tempfile.mkdtemp(), left=3600), None)
    self.head = [{"role": "system", "content": "system prompt"},
                 {"role": "user", "content": "the task " * 400}]

  def turns(self, count, argument, result):
    """`count` tool rounds with `argument` and `result` characters each."""
    messages = []
    for n in range(count):
      messages += [
          {"role": "assistant", "content": "", "tool_calls": [{
              "id": f"c{n}", "type": "function", "function": {
                  "name": "bash", "arguments": "x" * argument}}]},
          {"role": "tool", "tool_call_id": f"c{n}", "content": "y" * result},
      ]
    messages.append({"role": "assistant", "content": "next"})
    return messages

  def test_old_results_cut_first(self):
    self.agent.messages = self.head + self.turns(14, 100, 4000)
    newest = self.agent.messages[-2]["content"]
    self.assertGreater(self.agent.next_prompt_tokens(), self.BUDGET)
    stream = mock.AsyncMock()
    with mock.patch.object(serve.Agent, "stream", stream):
      self.assertTrue(run(self.agent.compact()))
    stream.assert_not_called()  # no notes needed
    self.assertEqual(self.agent.messages[:2], self.head)
    self.assertEqual(self.agent.messages[-2]["content"], newest)
    self.assertLessEqual(self.agent.next_prompt_tokens(), self.BUDGET)
    results = [m["content"] for m in self.agent.messages if m["role"] == "tool"]
    self.assertIn("removed to save context", results[0])
    # the newest results stay whole while the prompt fits
    self.assertLess(sum("removed" in r for r in results), len(results) - 1)

  def test_notes_replace_old_turns(self):
    """Above the small-context budget, a notes call stands in for old turns."""
    budget = 60000
    self.agent.messages = self.head + self.turns(20, 15000, 300)
    tail = self.agent.messages[-7:]  # from the call of the oldest kept result
    notes = reply("notes: wrote out/a.csv, next check units")
    stream = mock.AsyncMock(return_value=notes)
    with mock.patch.object(serve, "COMPACT_AT_TOKENS", budget), \
         mock.patch.object(serve.Agent, "stream", stream), \
         mock.patch.object(serve.Agent, "report", mock.AsyncMock()):
      self.assertTrue(run(self.agent.compact()))
    sent = stream.call_args.args[0]
    self.assertEqual(sent[:2], self.head)
    self.assertEqual(sent[-1]["content"], serve.SUMMARY_PROMPT)
    self.assertEqual(self.agent.messages[:2], self.head)
    self.assertIn("notes: wrote out/a.csv", self.agent.messages[2]["content"])
    self.assertEqual(self.agent.messages[3:], tail)
    with mock.patch.object(serve, "COMPACT_AT_TOKENS", budget):
      self.assertLessEqual(self.agent.next_prompt_tokens(), budget)

  def calls(self, count):
    """`count` rounds that each run a script and write one file."""
    messages = []
    for n in range(count):
      messages += [
          {"role": "assistant", "content": "", "tool_calls": [
              {"id": f"r{n}", "type": "function", "function": {
                  "name": "bash",
                  "arguments": json.dumps({"command": f"python3 read{n}.py"})}},
              {"id": f"w{n}", "type": "function", "function": {
                  "name": "write_file", "arguments": json.dumps(
                      {"path": f"/w/step{n}.py", "content": "x" * 3000})}}]},
          {"role": "tool", "tool_call_id": f"r{n}", "content": "y" * 300},
          {"role": "tool", "tool_call_id": f"w{n}", "content": "ok"},
      ]
    messages.append({"role": "assistant", "content": "next"})
    return messages

  def test_small_budget_lists_the_removed_calls(self):
    """Under a small budget, old turns become a list of their calls, no model call."""
    self.agent.messages = self.head + self.calls(20)
    tail = self.agent.messages[-7:]  # from the call of the oldest kept result
    stream = mock.AsyncMock()
    with mock.patch.object(serve.Agent, "stream", stream):
      self.assertTrue(run(self.agent.compact()))
    stream.assert_not_called()
    self.assertEqual(self.agent.messages[:2], self.head)
    listed = self.agent.messages[2]
    self.assertEqual(listed["role"], "user")
    self.assertTrue(listed["content"].startswith(serve.CALL_LIST))
    self.assertIn("- bash: python3 read0.py (result: 300 characters)",
                  listed["content"])
    self.assertIn("- write_file: /w/step17.py (result: 2 characters)",
                  listed["content"])
    self.assertNotIn("xxx", listed["content"])  # file contents are not kept
    self.assertEqual(self.agent.messages[3:], tail)
    self.assertLessEqual(self.agent.next_prompt_tokens(), self.BUDGET)
    # a second drop keeps the calls of the first
    self.agent.messages += self.calls(20)[6:]
    with mock.patch.object(serve.Agent, "stream", stream):
      run(self.agent.compact())
    self.assertIn("- bash: python3 read0.py", self.agent.messages[2]["content"])
    self.assertEqual(
        sum(serve.CALL_LIST in m["content"] for m in self.agent.messages
            if isinstance(m.get("content"), str)), 1)

  def test_long_call_list_keeps_the_newest(self):
    self.agent.dropped_calls = [f"- bash: step {n}" for n in range(5000)]
    self.agent.messages = self.head + self.calls(20)
    run(self.agent.drop_turns(len(self.agent.messages) - 7))
    content = self.agent.messages[2]["content"]
    self.assertIn("earlier calls not listed", content)
    self.assertIn("- write_file: /w/step14.py", content)
    self.assertNotIn("- bash: step 0\n", content)
    self.assertLessEqual(len(content), self.BUDGET * 4 // 6 + 500)

  def test_quota_refusal_gets_the_prompt_under_the_quota(self):
    """A history that outgrew a per-minute quota is trimmed on the refusal.

    Run 48475057792 refused every call for its last two hours: notes calls
    failed or came back empty, so the turns were kept and the prompt stayed
    over the quota.
    """
    with mock.patch.object(serve, "COMPACT_AT_TOKENS", 150000):
      agent = serve.Agent(FakeSession("", tempfile.mkdtemp(), left=3600), None)
      agent.messages = self.head + self.calls(30)
      self.assertGreater(agent.next_prompt_tokens(), 16000)
      stream = mock.AsyncMock(side_effect=[
          RetryTest.error(None, RetryTest.MINUTE), reply("ok")])
      with mock.patch.object(serve.Agent, "stream", stream), \
           mock.patch.object(serve.Agent, "record", mock.AsyncMock()), \
           mock.patch.object(serve.asyncio, "sleep", mock.AsyncMock()):
        self.assertEqual(run(agent.complete()).text, "ok")
      self.assertEqual(stream.call_count, 2)  # no notes call in between
      self.assertLessEqual(agent.next_prompt_tokens(), 12000)

  def test_estimate_learns_from_the_measured_prompt(self):
    self.agent.messages = self.head
    estimate = self.agent.estimate_prompt_tokens()
    measured = reply("ok")
    measured.usage = types.SimpleNamespace(
        prompt_tokens=estimate + 700, completion_tokens=1,
        prompt_tokens_details=None)
    run(self.agent.record(measured))
    self.agent.messages = self.head + [{"role": "user", "content": "z" * 400}]
    self.assertEqual(self.agent.next_prompt_tokens(),
                     self.agent.estimate_prompt_tokens() + 700)

  def test_gate_note_is_a_message_of_its_own(self):
    """The gate's note is a user message after the trimming, never cut."""
    folder = tempfile.mkdtemp()
    out = os.path.join(folder, "output", "report.xlsx")
    session = FakeSession(f"Write the report to {out}.", folder, left=3600)
    script = [reply(calls=[("bash", {"command": "echo hi"})])] + [
        reply("Done.") for _ in range(3)]  # the review asks twice
    seen = []

    async def complete(agent, tool_choice="auto", reserve=None, head=None):
      seen.append([dict(m) for m in agent.messages])
      return script.pop(0)

    with mock.patch.object(serve.Agent, "complete", complete), \
         mock.patch.object(serve.Agent, "connect_mcp",
                           mock.AsyncMock(return_value="")), \
         mock.patch.object(gate, "FIRST_TURNS", 1):
      run(serve.solve(session))
    self.assertIn("Your context is small", seen[0][0]["content"])
    tool, note = seen[1][-2:]
    self.assertEqual(tool["role"], "tool")
    self.assertNotIn("not ready", tool["content"])
    self.assertEqual(note["role"], "user")
    self.assertIn(f"{out}: missing", note["content"])

  def test_settings_from_the_environment(self):
    env = dict(os.environ, COMPACT_AT_TOKENS="12000",
               INPUT_TOKENS_PER_MINUTE="15000")
    out = subprocess.run(
        [sys.executable, "-c", "import serve; print(serve.TOOL_RESULT_CHARS,"
         " serve.INPUT_TOKENS_PER_MINUTE)"],
        cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    self.assertEqual(out.stdout.split(), ["12000", "15000"])

if __name__ == "__main__":
  unittest.main()
