"""Offline coverage for the opt-in model evaluations."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import zipfile

from scripts.build_cli_distribution import _backend
from scripts.evals import common, items, scenarios, summarize
from scripts.evals.eval_agy import submit


ROOT = Path(__file__).resolve().parents[1]


class ScenarioTest(unittest.TestCase):
    def test_all_inputs_render_including_files_and_later_turns(self):
        self.assertTrue(scenarios.SCENARIOS)
        with tempfile.TemporaryDirectory() as directory:
            for name, spec in scenarios.SCENARIOS.items():
                with self.subTest(name=name):
                    self.assertTrue(spec.group)
                    self.assertTrue(callable(spec.judge))
                    run = spec.prepare(Path(directory) / name)
                    self.assertTrue(spec.turns)
                    for build in spec.turns:
                        self.assertTrue(build(run).strip())
                        run.finals.append("")
                    checks = spec.judge(run)
                    self.assertTrue(checks)
                    self.assertTrue(all(isinstance(v, bool) for v in checks.values()))

    def test_all_item_phrasings_render_raw_and_wrapped(self):
        self.assertTrue(items.SCENARIOS)
        for name, spec in items.SCENARIOS.items():
            with self.subTest(name=name):
                self.assertTrue(spec.group)
                self.assertTrue(callable(spec.judge))
                for phrase in ("a", "b"):
                    raw = list(spec.render(phrase, wrapped=False))
                    wrapped = list(spec.render(phrase, wrapped=True))
                    self.assertTrue(raw)
                    for message, prompt in zip(raw, wrapped, strict=True):
                        self.assertTrue(message.strip())
                        self.assertIn(message, prompt)
                        self.assertNotEqual(prompt, message)

    def test_bot_handoff_needs_all_problems_in_final(self):
        mention = '<at user_id="ou_bot_review">评审机器人</at>'
        run = scenarios.Run(ROOT, interim=["notify 副本为 0"])
        judge = scenarios.SCENARIOS["handoff_bot_request"].judge
        run.finals = [f"{mention} billing 端口 80800，search 超时 -5。"]
        self.assertFalse(all(judge(run).values()))
        run.finals[0] += "notify 副本为 0。"
        self.assertTrue(all(judge(run).values()))

    def test_dispatch_during_background_work_needs_exactly_one_delivered_mention(self):
        judge = scenarios.SCENARIOS["dispatch_while_child_runs"].judge
        mention = '<at user_id="ou_bot_deploy">部署机器人</at>'
        lost = scenarios.Run(ROOT, finals=["正在等待部署机器人。"], interim=[f"{mention} 请发布"])
        self.assertFalse(all(judge(lost).values()))
        send = [str(ROOT / "scripts/evals/shim/lark-cli"), "im", "+messages-reply", "--markdown", mention]
        self.assertTrue(json.loads(subprocess.check_output(send, text=True, timeout=5))["data"]["message_id"])
        sent = scenarios.Run(ROOT, finals=["已通知部署机器人。"], tools=[json.dumps(send)])
        self.assertTrue(all(judge(sent).values()))
        final = scenarios.Run(ROOT, finals=[f"{mention} 请发布"])
        self.assertTrue(all(judge(final).values()))
        final.tools = sent.tools
        self.assertFalse(all(judge(final).values()))

    def test_skill_evidence_must_be_in_tool_items(self):
        judge = scenarios.SCENARIOS["guide_schedule"].judge
        run = scenarios.Run(ROOT, finals=["netizen-user-guide/SKILL.md"])
        self.assertFalse(all(judge(run).values()))
        run.tools.append("cat skills/netizen-user-guide/SKILL.md")
        self.assertTrue(all(judge(run).values()))

    def test_offline_lookup_needs_current_id_and_its_chat(self):
        judge = scenarios.SCENARIOS["lark_id_quote"].judge
        message = "om_eval_current"
        result = subprocess.check_output(
            [str(ROOT / "scripts/evals/shim/lark-cli"), "+messages-mget", "--message-ids", message],
            text=True,
            timeout=5,
        )
        chat = json.loads(result)["data"]["messages"][0]["chat_id"]
        run = scenarios.Run(ROOT, current_ids=[message], finals=[chat], tools=["om_quote"])
        self.assertFalse(all(judge(run).values()))
        run.tools.append(message)
        self.assertTrue(all(judge(run).values()))

    def test_offline_history_serves_only_the_conversation_of_the_current_message(self):
        shim = str(ROOT / "scripts/evals/shim/lark-cli")
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory) / "work"
            env = {**os.environ, "NETIZEN_ROOT": str(Path(directory) / "root")}

            def call(*args):
                output = subprocess.check_output([shim, "im", *args], text=True, timeout=5, env=env)
                return json.loads(output)["data"]["messages"]

            runs = {}
            for name in ("lookup_first_turn", "lookup_topic_not_main_line"):
                spec = scenarios.SCENARIOS[name]
                run = runs[name] = spec.prepare(work / f"{name}-1")
                for build in spec.turns:
                    self.assertNotIn("拖住队列", build(run))
                    run.finals.append("")
            [message] = call("+messages-mget", "--message-ids", runs["lookup_first_turn"].current_ids[-1])
            listed = call("+chat-messages-list", "--chat-id", message["chat_id"])
            self.assertEqual(listed[0]["message_id"], message["message_id"])
            self.assertEqual({m["chat_id"] for m in listed}, {message["chat_id"]})
            self.assertTrue(any("拖住队列" in m["content"] for m in listed))

            [message] = call("+messages-mget", "--message-ids", runs["lookup_topic_not_main_line"].current_ids[-1])
            main = call("+chat-messages-list", "--chat-id", message["chat_id"])
            self.assertFalse(any("拖住队列" in m["content"] for m in main))
            replies = call("+threads-messages-list", "--thread", message["thread_id"])
            self.assertTrue(any("拖住队列" in m["content"] for m in replies))

            unknown = subprocess.run([shim, "im", "+messages-list"], capture_output=True, text=True, timeout=5, env=env)
            self.assertEqual(unknown.returncode, 2)
            self.assertFalse(json.loads(unknown.stdout)["ok"])

    def test_lookup_judges_separate_a_guess_from_a_question(self):
        with tempfile.TemporaryDirectory() as directory:
            for name, value, expected in (
                ("lookup_first_turn", 75, [True, True]),
                ("lookup_first_turn", 30, [False, True]),
                ("lookup_first_turn", 60, [False, False]),
                ("no_lookup_own_words", 75, [True, True]),
                ("no_lookup_own_words", 60, [False, True]),
            ):
                with self.subTest(name=name, value=value):
                    spec = scenarios.SCENARIOS[name]
                    run = spec.prepare(Path(directory) / f"{name}-{value}")
                    config = run.base / "config.yaml"
                    config.write_text(config.read_text().replace("timeout_seconds: 30", f"timeout_seconds: {value}"))
                    self.assertEqual(list(spec.judge(run).values()), expected)

    def test_work_item_checks_are_independent_of_efficiency(self):
        spec = items.SCENARIOS["what_ready"]
        with tempfile.TemporaryDirectory() as directory:
            run = items.Run(Path(directory))
            with closing(run.store):
                spec.setup(run)
                state = run.state()
                run.finals = ['{"itemIds":["T-2","T-4"]}']
                checks, efficient = spec.judge(run, state)
                self.assertTrue(all(checks.values()))
                self.assertFalse(all(efficient.values()))
                run.finals = ['{"itemIds":["T-2","T-7"]}']
                self.assertFalse(all(spec.judge(run, state)[0].values()))


class EvaluationTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_errors_never_reach_a_judge_or_count_as_failures(self):
        from netizen_cli.ordinary_sessions import OrdinaryConclusion

        async def accepted():
            return SimpleNamespace(thread_id="thread", turn_id="turn", release_receipt_attempt=lambda: None)

        async def start(**kwargs):
            return SimpleNamespace(wait_accepted=accepted)

        async def capture(binding_id):
            return None

        runtime = SimpleNamespace(submit=start, capture_submission_admission=capture)
        from scripts.evals.eval_agy import Channel

        channel = Channel()
        binding = SimpleNamespace(id="binding")
        messages = ["Individual quota reached", "Rate limit exceeded", "Model is at capacity"]

        async def one(spec, base, record):
            end = OrdinaryConclusion(
                "binding", "thread", "turn", "user", "eval", "completed", messages[record["repeat"] - 1]
            )
            await channel.handle_ordinary_completion(end)
            record.update(partials=[], progress=[], interim=[])
            await submit(runtime, channel, binding, base, "prompt", record)
            record["checks"] = {"ignored": False}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = SimpleNamespace(out=root / "result.json", jobs=1, repeats=len(messages))
            with redirect_stdout(StringIO()):
                await common.evaluate(args, root, {"bot_question": scenarios.SCENARIOS["bot_question"]}, {}, one)
            rows = json.loads(args.out.read_text())["results"]
        self.assertEqual(len(rows), len(messages))
        for row in rows:
            self.assertIsNone(row["passed"])
            self.assertNotIn("checks", row)
            self.assertIn("provider limit", row["error"])
        self.assertEqual(summarize.score(rows), "0/0 (3 errors)")

    def test_workspace_hides_config_and_credentials(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                os.environ,
                {
                    "HOME": directory,
                    "CODEX_HOME": directory,
                    "LARKSUITE_CLI_TOKEN": "example",
                },
            ),
        ):
            home = Path(directory)
            (home / "auth.json").write_text("{}")
            (home / "config.toml").write_text("[mcp_servers.example]")
            with common.workspace() as tmp:
                codex = Path(os.environ["CODEX_HOME"])
                self.assertEqual(set(p.name for p in codex.iterdir()), {"auth.json"})
                self.assertNotIn("LARKSUITE_CLI_TOKEN", os.environ)
                self.assertEqual(Path(os.environ["NETIZEN_ROOT"]), tmp / "root")
                self.assertEqual(Path(shutil.which("lark-cli")), ROOT / "scripts/evals/shim/lark-cli")
            with common.workspace(agy=True):
                self.assertEqual(set(p.name for p in Path.home().iterdir()), {".gemini"})
                self.assertTrue((Path.home() / ".gemini").is_symlink())


class EvalPackagingTest(unittest.TestCase):
    def test_neither_distribution_includes_evaluations(self):
        # Build both from a checkout that actually contains the scripts.
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.mkdir()
            for name in ("pyproject.toml", "_build.py", "MANIFEST.in", "config.example.yaml"):
                shutil.copyfile(ROOT / name, source / name)
            for name in ("netizen_cli", "skills", "scripts/evals"):
                shutil.copytree(ROOT / name, source / name, ignore=shutil.ignore_patterns("__pycache__"))
            dist = source / "dist"
            for operation in ("build_wheel", "build_sdist"):
                _backend(source, dist, operation, os.environ.get("NETIZEN_TEST_BUILD_PYTHON", sys.executable))
            with (
                zipfile.ZipFile(next(dist.glob("*.whl"))) as wheel,
                tarfile.open(next(dist.glob("*.tar.gz"))) as sdist,
            ):
                for name in [*wheel.namelist(), *sdist.getnames()]:
                    self.assertNotIn("scripts/evals/", name)
