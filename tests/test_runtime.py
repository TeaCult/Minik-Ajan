import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import server
import simple_robust_tools as tools
import wrapper


CFG = {"provider": "test", "model": "mock", "url": "https://example.invalid/chat", "api_key": "test"}


def reply(content="", *calls):
    return {"choices": [{"message": {"content": content, "tool_calls": list(calls)}}]}, 1


def tool(name, **arguments):
    return {"id": name, "function": {"name": name, "arguments": json.dumps(arguments)}}


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = patch.dict(os.environ, {
            "ALLOW_FOLDER_FALLBACK": "0", "INTERACTIVE_TTY": "0", "PERMISSION_MODE": "interactive",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        provider = patch("wrapper.resolve_llm_provider", return_value=CFG)
        provider.start()
        self.addCleanup(provider.stop)

    def session(self, **kwargs):
        session = wrapper.AgentSession(self.root / "workspace", session_dir=self.root / "chat", **kwargs)
        self.addCleanup(session.close)
        return session

    def test_default_turn_only_loads_core_services(self):
        code = """
import sys, tempfile
from pathlib import Path
from unittest.mock import patch
import wrapper
with tempfile.TemporaryDirectory() as root, patch("wrapper.call_llm") as llm:
    session = wrapper.AgentSession(Path(root), execution_mode="folder")
    llm.side_effect = [
        ({"choices": [{"message": {"tool_calls": [{"id": "a", "function": {"name": "list", "arguments": "{}"}}]}}]}, 1),
        ({"choices": [{"message": {"content": "done"}}]}, 1),
    ]
    result = session.send("inspect")
    assert result["status"] == "completed" and result["metrics"]["failed_tool_calls"] == 0
    assert llm.call_count == 2
    assert llm.call_args.args[1] == wrapper.BASE_TOOL_SCHEMAS
    assert not session.runtime.skills.pinned
    assert not session.gpu_monitoring and session.swarm_mode == "off"
    assert not session.fact_check_enabled and not session.meta_cog_enabled and not session.double_check
    assert not set(sys.modules).intersection("internal_tools." + name for name in ("resources", "review", "commands", "swarm", "server"))
"""
        env = {**os.environ, "MINIK_SWARM_MODE": "off", "MINIK_GPU_MONITOR": "0",
               "MINIK_META_COG": "0", "MINIK_FACT_CHECK": "0", "MINIK_VERIFY": "0"}
        subprocess.run([sys.executable, "-c", code], env=env, check=True, capture_output=True)

    def test_optional_settings_persist_and_toggle(self):
        session = self.session(execution_mode="folder")
        for command in ("gpu", "verify", "fact-check", "meta-cog", "swarm-research"):
            self.assertEqual(session.send(f"/{command} on")["status"], "completed")
        restored = self.session()
        self.assertTrue(restored.gpu_monitoring and restored.double_check)
        self.assertTrue(restored.fact_check_enabled and restored.meta_cog_enabled)
        self.assertEqual(restored.swarm_mode, "on")
        for command in ("gpu", "verify", "fact-check", "meta-cog", "swarm-research"):
            restored.send(f"/{command} off")
        self.assertFalse(restored.runtime.skills.pinned)
        self.assertEqual(restored._resource_snapshot, {})

    def test_grounding_and_critic_are_independent(self):
        session = self.session(execution_mode="folder", fact_check_enabled=True, meta_cog_enabled=True)
        fetch = tool("web_fetch_txt", url="https://unknown.test/feedback")
        with patch("wrapper.call_llm", side_effect=[reply("", fetch), reply("", tool("list"))]), \
             patch.object(session.runtime, "dispatch", wraps=session.runtime.dispatch) as dispatch, \
             patch("internal_tools.review.run_meta_critic", return_value=(
                 {"health": "abort", "issue": "bad evidence", "steer": "check sources"}, {}, 1
             )) as critic:
            result = session.send("Read https://known.test/news")
        self.assertEqual(result["status"], "meta_cog_aborted")
        self.assertIn("bad evidence", result["summary"])
        self.assertIn("CRITIC_GROUNDING_BLOCK", session.messages[-4]["content"])
        self.assertEqual([c.args[0] for c in dispatch.call_args_list], ["list"])
        critic.assert_called_once()

    def test_default_turn_rejects_unsolicited_worker(self):
        session = self.session(execution_mode="folder", swarm_mode="off")
        with patch("wrapper.call_llm", side_effect=[reply("", tool("invoke_subagent", task="test")), reply("ok")]), \
             patch.object(session, "spawn_subagent") as worker:
            session.send("inspect")
        worker.assert_not_called()
        self.assertIn("Unknown tool", session.messages[-2]["content"])

    def test_explicit_teamwork_and_verification(self):
        session = self.session(execution_mode="folder", swarm_mode="off", double_check=True)
        with patch.object(session, "spawn_subagent", return_value="worker") as worker:
            self.assertEqual(session.send("/teamwork inspect")["status"], "completed")
        self.assertEqual(worker.call_count, 3)
        with patch("wrapper.call_llm", side_effect=[reply("", tool("list")), reply("done")]), \
             patch("internal_tools.review.audit_goal_achievement", return_value=(True, "verified", {})) as audit:
            self.assertEqual(session.send("inspect")["status"], "completed")
        audit.assert_called_once()

    def test_extracted_commands_and_persistence(self):
        session = self.session(execution_mode="folder")
        for cmd in ("/steps 9", "/limit 32k", "/budget 2m", "/learn sample write clear notes", "/status"):
            self.assertEqual(session.send(cmd)["status"], "completed")
        self.assertIn("sample", session.runtime.skills.pinned)
        restored = self.session()
        self.assertEqual((restored.max_steps, restored.context_limit_tokens, restored.budget_override_s), (9, 32000, 120))
        self.assertIn("sample", restored.runtime.skills.pinned)

    def test_registry_matches_advertised_tools(self):
        for schemas in (wrapper.BASE_TOOL_SCHEMAS, wrapper.ALL_TOOL_SCHEMAS):
            names = [item["function"]["name"] for item in schemas]
            self.assertEqual(len(names), len(set(names)))
            self.assertEqual(names.count("finish"), 1)
            self.assertNotIn("http", names)
        self.assertEqual(set(names), set(tools.TOOL_REGISTRY))
        self.assertNotIn("invoke_subagent", [item["function"]["name"] for item in wrapper.BASE_TOOL_SCHEMAS])
        self.assertEqual(wrapper.FINISH_TOOL_SCHEMA["function"]["parameters"]["required"], ["status", "summary"])

        runtime = self.session(execution_mode="folder", agent_mode="plan").runtime
        for name in tools.MUTATING_TOOLS:
            self.assertIn("BLOCKED (PLAN MODE)", runtime.dispatch(name, {})[0])
        for name in ("http", "close", "set_execution_mode", "finish", "invoke_subagent"):
            self.assertIn("Unknown tool", runtime.dispatch(name, {})[0])
        self.assertIn("Unknown tool", runtime.dispatch("http", {"method": "POST", "url": "https://example.invalid"})[0])
        runtime.agent_mode = "edit"
        self.assertIn("Unknown tool", runtime.dispatch("http", {})[0])
        (runtime.workspace_dir / "demo.sh").write_text("echo demo")
        self.assertIn("STDOUT: demo", runtime.dispatch("run_shell_script", {"path": "demo.sh"})[0])

    def test_finish_closes_batch_and_persists_summary(self):
        session = self.session(execution_mode="folder", double_check=False)
        calls = [
            tool("list"), tool("finish", status="completed", summary="verified"),
            tool("write", path="skipped", content="bad"), tool("invoke_subagent", task="skipped"),
            tool("invoke_subagent", task="also skipped"),
        ]
        with patch("wrapper.call_llm", return_value=reply("", *calls)), patch.object(session, "spawn_subagent") as spawn:
            result = session.send("test")
        spawn.assert_not_called()
        self.assertFalse((session.workspace_dir / "skipped").exists())
        self.assertEqual(result["status"], "completed")
        saved = json.loads((session.session_dir / "messages.json").read_text())
        self.assertEqual([m["tool_call_id"] for m in saved[3:-1]], [call["id"] for call in calls])
        self.assertEqual(len({call["id"] for call in calls}), len(calls))
        self.assertTrue(all("Skipped" in m["content"] for m in saved[5:-1]))
        self.assertEqual(saved[-1], {"role": "assistant", "content": result["summary"]})

    def test_finish_delivers_full_answer_in_chat(self):
        report = "🔵 **Reporting findings in order to answer your request.**\n\n# Briefing\n\n" + "Detailed findings.\n\n" * 500
        finish = tool("finish", status="completed", summary="Report delivered.")
        session = self.session(execution_mode="folder", double_check=True)
        with patch("wrapper.call_llm", side_effect=[reply("", tool("list")), reply(report, finish)]), \
                patch("internal_tools.review.audit_goal_achievement", return_value=(True, "ok", {})) as audit:
            result = session.send("Show the full report here")
        self.assertEqual(audit.call_args.args[1], report.strip())
        self.assertEqual(result["summary"], report.strip())
        self.assertEqual(session.messages[-1]["content"], report.strip())
        events = [json.loads(line) for line in (session.session_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["text"] for e in events if e["type"] == "assistant"], [report.strip()])

    def test_finish_uses_summary_for_progress_or_json_call(self):
        args = {"status": "completed", "summary": "The result is 42."}
        for response in (reply("🔵 **Finalizing.**", tool("finish", **args)),
                         reply(json.dumps({"tool": "finish", "args": args}))):
            with self.subTest(response=response), patch("wrapper.call_llm", return_value=response):
                result = self.session(execution_mode="folder", double_check=False).send("test")
            self.assertTrue(result["summary"].endswith(args["summary"]))

    def test_steering_follows_entire_batch(self):
        session = self.session(execution_mode="folder", double_check=False)
        calls = [tool("list"), tool("finish", summary="early"), tool("git_status")]
        history = []

        def provider(messages, *args, **kwargs):
            history.append(list(messages))
            if len(history) == 1:
                session.enqueue_user_message("follow up")
                return reply("", *calls)
            return reply("final")

        with patch("wrapper.call_llm", side_effect=provider):
            result = session.send("test")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(history), 2)
        self.assertEqual([m["role"] for m in history[1][-5:]], ["assistant", "tool", "tool", "tool", "user"])
        self.assertIn("follow up", history[1][-1]["content"])
        self.assertIn("Skipped", history[1][-2]["content"])

    def test_legacy_history_repaired_without_replaying_tools(self):
        session = self.session(execution_mode="folder", double_check=False)
        calls = [tool("list"), tool("finish", summary="done"), tool("git_status")]
        old = [
            {"role": "system", "content": "system"}, {"role": "user", "content": "test"},
            {"role": "assistant", "tool_calls": calls, "content": ""},
            {"role": "tool", "tool_call_id": "list", "content": "files"},
            {"role": "user", "content": "steer"},
            {"role": "tool", "tool_call_id": "finish", "content": "accepted"},
        ]
        (session.session_dir / "messages.json").write_text(json.dumps(old))
        resumed = self.session(execution_mode="folder")
        self.assertEqual([m["role"] for m in resumed.messages[3:]], ["tool", "tool", "tool", "user"])
        self.assertEqual(resumed.messages[3], old[3])
        self.assertEqual(resumed.messages[4], old[5])
        self.assertEqual(resumed.messages[5]["tool_call_id"], "git_status")
        self.assertEqual(resumed.messages[-1], old[4])

    def test_hidden_http_cannot_run_from_model(self):
        session = self.session(execution_mode="folder", agent_mode="plan", double_check=False)
        request = tool("http", method="POST", url="https://example.invalid")
        with patch("wrapper.call_llm", side_effect=[reply("", request), reply("done")]), \
                patch.object(session.runtime.control, "request") as transport:
            result = session.send("test")
        transport.assert_not_called()
        self.assertTrue(result["tool_trace"][0]["error"])
        self.assertIn("Unknown tool", session.messages[-2]["content"])

    def test_worker_events_distinguish_repeated_roles(self):
        session = self.session(execution_mode="folder")
        with patch("wrapper.call_llm", side_effect=[reply("", tool("list")), reply("done")] * 2):
            for _ in range(2):
                session.spawn_subagent("Researcher", "inspect")
        events = [json.loads(line) for line in (session.session_dir / "events.jsonl").read_text().splitlines()]
        ids = {event["meta"]["worker_id"] for event in events}
        self.assertEqual(len(ids), 2)
        for worker in ids:
            kinds = [event["type"] for event in events if event["meta"]["worker_id"] == worker]
            self.assertEqual(kinds, ["team", "progress", "tool", "team"])

    def test_step_limit_above_200_and_off_survive_reload(self):
        session = self.session(execution_mode="folder", double_check=False)
        session.send("/steps 500")
        self.assertEqual(self.session().max_steps, 500)
        session.send("/steps off")
        restored = self.session()
        self.assertEqual(restored.max_steps, 0)
        self.assertTrue(restored.budget_enabled)
        with patch("wrapper.call_llm", side_effect=[reply("", tool("list")), reply("done")]):
            self.assertEqual(restored.send("inspect")["status"], "completed")
        restored.send("/steps 25")
        self.assertEqual(self.session().max_steps, 25)

    def test_max_steps_preserves_last_reply(self):
        session = self.session(execution_mode="folder", max_steps=1)
        with patch("wrapper.call_llm", return_value=reply("", tool("list"))):
            result = session.send("test")
        self.assertEqual(result["status"], "max_steps_reached")
        saved = json.loads((session.session_dir / "messages.json").read_text())
        self.assertEqual(saved[-1], {"role": "assistant", "content": result["summary"]})

    def test_parallel_readers_preserve_order_and_plan_mode(self):
        session = self.session(execution_mode="folder", agent_mode="plan", double_check=False, swarm_mode="auto")
        barrier = threading.Barrier(2)

        def worker(**kwargs):
            barrier.wait(timeout=2)
            return kwargs["task"]

        calls = [tool("invoke_subagent", task="first"), tool("invoke_subagent", task="second"),
                 tool("finish", status="completed", summary="done")]
        with patch("wrapper.call_llm", return_value=reply("", *calls)), \
                patch.object(session, "spawn_subagent", side_effect=worker), \
                patch.dict(os.environ, {"MINIK_MAX_PARALLEL_WORKERS": "2"}):
            result = session.send("test")
        self.assertEqual(result["status"], "completed")
        self.assertEqual([m["content"] for m in session.messages[-4:-2]], ["first", "second"])

    def test_interrupted_batch_closes_all_calls(self):
        session = self.session(execution_mode="folder")
        calls = [tool("list"), tool("timestamp"), tool("write", path="skipped", content="bad")]
        with patch("wrapper.call_llm", return_value=reply("", *calls)), \
                patch.object(session.runtime, "dispatch", side_effect=[("listed", 0), wrapper.RunCancelledError()]):
            result = session.send("test")
        self.assertEqual(result["status"], "stopped")
        self.assertEqual([m["content"] for m in session.messages[-3:]], ["listed", "stopped", "stopped"])
        self.assertEqual([m["tool_call_id"] for m in session.messages[-3:]], [call["id"] for call in calls])

    def test_rejected_finish_allows_repair(self):
        session = self.session(execution_mode="folder", double_check=False)
        calls = [tool("finish", status="completed", summary="too early"), tool("write", path="fixed", content="ok")]
        with patch("wrapper.call_llm", side_effect=[reply("", *calls), reply("fixed")]), \
                patch("wrapper.verify_before_finish", return_value=(False, "needs repair", [])):
            result = session.send("test")
        self.assertEqual(result["status"], "completed")
        self.assertEqual((session.workspace_dir / "fixed").read_text(), "ok")
        self.assertIn("needs repair", session.messages[-3]["content"])

    def test_docker_unavailable_fails_closed(self):
        for value in (None, "0"):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop("ALLOW_FOLDER_FALLBACK", None)
                else:
                    os.environ["ALLOW_FOLDER_FALLBACK"] = value
                session = self.session()
                with patch("simple_robust_tools.docker_available", return_value=False), \
                        patch.object(session.runtime.control, "run") as run:
                    self.assertIn("ERROR", session.runtime.run_shell_command("pwd"))
                    self.assertEqual(session.runtime.execution_mode, "docker")
                    run.assert_not_called()
                    self.assertIn("ERROR", session.spawn_subagent("reader", "inspect"))
                    run.assert_not_called()

    def test_failed_docker_start_and_mode_switch(self):
        session = self.session(execution_mode="folder")
        runtime = session.runtime
        runtime.docker_image = "test"
        failed = subprocess.CompletedProcess([], 1, "", "failed")
        with patch("simple_robust_tools.docker_available", return_value=True), \
                patch.object(runtime.control, "run", return_value=failed) as run:
            self.assertEqual(session.send("/docker")["status"], "error")
            self.assertEqual(runtime.execution_mode, "docker")
            self.assertIn("ERROR", runtime.run_shell_command("pwd"))
            self.assertTrue(all(c.args[0][:2] == ["docker", "run"] for c in run.call_args_list))

    def test_explicit_host_fallback(self):
        os.environ["ALLOW_FOLDER_FALLBACK"] = "1"
        runtime = self.session().runtime
        with patch("simple_robust_tools.docker_available", return_value=False):
            result = runtime.run_shell_command("pwd")
            if "requires Linux bubblewrap" not in result and "bwrap:" not in result:
                self.assertIn("Return Code: 0", result)
        self.assertEqual(runtime.execution_mode, "folder")

    def test_access_scope_and_command_environment(self):
        runtime = self.session(execution_mode="folder").runtime
        outside = self.root / "outside"
        outside.write_text("outside")
        self.assertIn("PERMISSION_DENIED", runtime.read("../outside"))
        self.assertIn("PERMISSION_DENIED", runtime.write("../outside", "changed"))
        with patch.dict(os.environ, {"DEEPINFRA_API_KEY": "example-secret-key", "MINIK_TEST": "test"}):
            result = runtime.run_shell_command("echo ok > inside; cat ../outside; echo changed > ../outside")
            if "requires Linux bubblewrap" in result or "bwrap:" in result:
                self.assertFalse((runtime.workspace_dir / "inside").exists())
            else:
                self.assertTrue((runtime.workspace_dir / "inside").is_file())
                self.assertNotIn("STDOUT: outside", result)
            self.assertEqual(outside.read_text(), "outside")
            runtime.access_scope = "host"
            self.assertIn("outside", runtime.read("../outside"))
            result = runtime.run_shell_command('cat ../outside; echo "$DEEPINFRA_API_KEY$MINIK_TEST"')
            self.assertIn("STDOUT: outside", result)
            self.assertNotIn("example-secret-key", result)
            self.assertNotIn("test", result)

    def test_scope_language_and_approval_modes_survive_resume(self):
        session = self.session(execution_mode="folder")
        session._refresh_system_message("Türkçe yanıt ver")
        for command in ("/access host", "/permissions strict", "/plan", "/edit"):
            self.assertEqual(session.send(command)["status"], "completed")
        self.assertIn(wrapper.SYSTEM_PROMPT_TR, session.messages[0]["content"])
        resumed = self.session()
        self.assertEqual(resumed.language, "tr")
        self.assertEqual(resumed.runtime.access_scope, "host")
        self.assertEqual(resumed.runtime.permission_policy, "strict")
        self.assertEqual(resumed.send("/access unknown")["status"], "error")
        self.assertEqual(resumed.runtime.access_scope, "host")
        self.assertEqual(self.session(access_scope="workspace").runtime.access_scope, "workspace")

    def test_skill_source_and_redirect_checks(self):
        runtime = self.session().runtime
        with patch.object(runtime.control, "request") as get:
            for url in ("https://skills.sh.example.org/test/SKILL.md",
                        "https://github.com/anthropics/skills-malicious/abc/SKILL.md",
                        "https://skills.sh/../SKILL.md", "https://skills.sh/%2e%2e/SKILL.md",
                        "https://skills.sh@invalid.org/safe/SKILL.md", "http://skills.sh/test/SKILL.md"):
                self.assertIn("SECURITY_BLOCK", runtime.skill_download(url))
            get.assert_not_called()
            get.return_value.status_code = 302
            get.return_value.headers = {"Location": "https://skills.sh.invalid/example/SKILL.md"}
            self.assertIn("SECURITY_BLOCK", runtime.skill_download("demo"))
            self.assertFalse(get.call_args.kwargs["allow_redirects"])
            self.assertFalse((runtime.workspace_dir / "SKILLS").exists())
            self.assertEqual(tools.verified_skill_url("https://github.com/anthropics/skills/blob/main/skills/demo/SKILL.md"),
                             ("https://raw.githubusercontent.com/anthropics/skills/main/skills/demo/SKILL.md", "demo"))

    def test_feed_links_and_summary_cleanup(self):
        atom = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>News</title>'
                '<link href="https://example.org/one"/></entry></feed>')
        self.assertIn("URL: https://example.org/one", tools._parse_rss_xml(atom))
        rss = ("<rss><channel><title>Daily</title><item><title>News</title>"
               "<description>News</description><link>https://example.org/two</link></item>"
               "<item><title>Later</title></item></channel></rss>")
        self.assertEqual(tools._parse_rss_xml(rss, 1), "Feed: Daily\nTitle: News\nURL: https://example.org/two\n---")

    def test_file_search_outline_and_edit_guards(self):
        runtime = self.session().runtime
        root = runtime.workspace_dir
        (root / "src").mkdir()
        (root / ".git").mkdir()
        (root / ".git" / "ignored.py").write_text("needle")
        (root / "src" / "data.py").write_bytes(b"needle\x00")
        file = root / "src" / "demo.py"
        file.write_text("class Demo:\n    async def run(self):\n        return 'needle needle'\n")
        self.assertEqual(runtime.find_files("src/*.py"), "src/data.py\nsrc/demo.py")
        self.assertIn("  L2-L3: def run(self)", runtime.file_outline("src/demo.py"))
        hits = runtime.grep_search("needle", file_glob="*.py", context_lines=1)
        self.assertIn(">     3 |", hits)
        self.assertNotIn("ignored.py", hits)
        self.assertNotIn("data.py", hits)
        self.assertIn("Read-before-edit", runtime.edit("src/demo.py", "needle", "new"))
        runtime.read("src/demo.py")
        self.assertIn("matches 2 times", runtime.edit("src/demo.py", "needle", "new"))
        self.assertIn("1 occurrence", runtime.edit("src/demo.py", "needle", "new", 1))
        file.write_text("needle needle")
        self.assertIn("Stale-file", runtime.edit("src/demo.py", "needle", "new", "all"))
        runtime.read_range("src/demo.py")
        self.assertIn("2 occurrence", runtime.edit("src/demo.py", "needle", "new", "all"))
        self.assertEqual(file.read_text(), "new new")

    def test_bounded_reads_and_netrc_redaction(self):
        runtime = self.session().runtime
        file = runtime.workspace_dir / "large"
        with file.open("wb") as stream:
            stream.truncate(tools.MAX_FILE_BYTES + 1)
        for read in (runtime.read, runtime.read_range, runtime.file_outline):
            self.assertIn("exceeds", read("large"))
        if hasattr(os, "mkfifo"):
            os.mkfifo(runtime.workspace_dir / "pipe")
            self.assertIn("regular file", runtime.read("pipe"))
        key = "example-plain-key-for-test"
        with patch.dict(os.environ, {"SERPER_API_KEY": ""}):
            tools._get_api_key_env_or_netrc("SERPER_API_KEY", lambda: key)
            self.assertFalse(os.environ["SERPER_API_KEY"])
            self.assertNotIn(key, tools.redact_secrets(key)[0])

    def test_lan_models_do_not_poll_local_gpu(self):
        from internal_tools.resources import _LocalResourceGovernor

        governor = _LocalResourceGovernor()
        url = "http://192.168.1.12:11434/v1"
        with patch.object(governor, "read_gpu_vram") as gpu, patch.object(
            governor, "read_ollama_ps", return_value=[{"name": "demo", "size_vram": 2**30}]
        ):
            self.assertEqual(governor.snapshot(url)["vram_used_gb"], 1)
            governor.recommend_parallel_workers(url, 4)
            governor.adjust_limits(url, 5000, 4000)
            gpu.assert_not_called()
            governor.snapshot("http://localhost:11434")
            gpu.assert_called_once()

    def test_literal_script_paths(self):
        runtime = self.session(execution_mode="folder").runtime
        for command, suffix, contents in (("bash", ".sh", "echo OK"), ("python3", ".py", "print('OK')")):
            name = "a 'ş' $HOME; [x]" + suffix
            (runtime.workspace_dir / name).write_text(contents)
            run = runtime.run_shell_script if command == "bash" else runtime.run_python_script
            result = run(name)
            if "requires Linux bubblewrap" not in result and "bwrap:" not in result:
                self.assertIn("STDOUT: OK", result)
            runtime.execution_mode = "docker"
            with patch.object(runtime, "run_shell_command") as shell:
                run(name)
                self.assertEqual(shlex.split(shell.call_args.args[0]), [command, "/workspace/" + name])
            runtime.execution_mode = "folder"

    def test_switch_aliases_and_inline_requests(self):
        session = self.session(execution_mode="folder", double_check=False)
        for command, attr in (("critic", "meta_cog_enabled"), ("factcheck", "fact_check_enabled"),
                              ("turncontrol", "turn_control_enabled"), ("urgency", "urgency_enabled")):
            for option, expected in (("false", False), ("1", True)):
                session.send(f"/{command} {option}")
                self.assertEqual(getattr(session, attr), expected)
        with patch("wrapper.call_llm", return_value=reply("ok")) as llm:
            session.send("/swarm auto inspect")
            session.send("/fact-check verify this")
            self.assertEqual(llm.call_count, 2)
        self.assertEqual(session.swarm_mode, "auto")
        self.assertTrue(session.fact_check_enabled)

    def test_sudo_password_only_reaches_direct_sudo_stdin(self):
        runtime = self.session(execution_mode="folder", access_scope="host").runtime
        with patch.object(runtime, "_check_permission", return_value=(True, "test-password")), \
             patch.object(runtime.control, "run", return_value=subprocess.CompletedProcess([], 0, "test-password", "")) as run:
            output = runtime.run_shell_command("/usr/bin/sudo\tid")
            self.assertNotIn("test-password", output)
            self.assertEqual(run.call_args.args[0], ["/usr/bin/sudo", "-S", "id"])
            self.assertEqual(run.call_args.kwargs["input"], "test-password\n")
            self.assertIn("ERROR", runtime.run_shell_command("echo hi | sudo cat"))
            run.assert_called_once()

    def test_no_host_fallback_and_no_unisolated_execution(self):
        runtime = self.session(access_scope="host", allow_folder_fallback=True).runtime
        with patch("simple_robust_tools.docker_available", return_value=False):
            self.assertIn("ERROR", runtime.run_shell_command("pwd"))
        self.assertEqual(runtime.execution_mode, "docker")
        runtime.execution_mode = "folder"
        runtime.access_scope = "workspace"
        with patch("simple_robust_tools.shutil.which", return_value=None), patch.object(runtime.control, "run") as run:
            self.assertIn("bubblewrap", runtime.run_shell_command("pwd"))
            run.assert_not_called()

    def test_duckduckgo_parser_and_public_fetch(self):
        runtime = self.session().runtime
        self.assertIn("blocked", runtime.web_fetch_txt("http://127.0.0.1:1/"))
        result = tools.requests.Response()
        result.status_code = 200
        result._content = b'<a class="result-link" href="https://example.org">Test</a><td class="result-snippet">Sample</td>'
        with patch.object(runtime.control, "request", return_value=result), patch("simple_robust_tools._next_search_order", return_value=["ddg"]):
            self.assertIn("Snippet: Sample", runtime.web_search("example"))

    def test_expired_deadline_skips_synthesis(self):
        session = self.session(budget_override_s=5)
        def expire(*args, **kwargs):
            session._turn_deadline = time.perf_counter() - 1
            raise wrapper.BudgetExceededError()
        with patch("wrapper.call_llm", side_effect=expire) as llm, patch("wrapper.call_ollama_fast_chat") as fast:
            self.assertEqual(session.send("test")["status"], "budget_reached")
            self.assertEqual(llm.call_count, 1)
            fast.assert_not_called()

    def test_command_reserves_synthesis_time_and_persists_tool_result(self):
        session = self.session(execution_mode="folder", access_scope="host", budget_override_s=1)
        command = tool("run_shell_command", cmd="sleep 10")
        with patch("wrapper.call_llm", side_effect=[reply("", command), reply("summary")]) as llm:
            result = session.send("test")
        self.assertEqual(result["status"], "budget_reached")
        self.assertLess(result["metrics"]["wall_time_s"], 1.5)
        first, final = [c.kwargs["deadline_ts"] for c in llm.call_args_list]
        self.assertAlmostEqual(final - first, 0.15, places=4)
        saved = json.loads((session.session_dir / "messages.json").read_text())
        self.assertEqual(saved[-2]["tool_call_id"], command["id"])
        self.assertEqual(saved[-1]["role"], "assistant")

    def test_subagent_deadline_is_capped(self):
        session = self.session(execution_mode="folder", budget_override_s=5, double_check=False, swarm_mode="auto")
        with patch("wrapper.call_llm", side_effect=[reply("", tool("invoke_subagent", task="inspect")),
                                                   reply("worker"), reply("complete")]) as llm:
            session.send("inspect")
        parent, child = [c.kwargs["deadline_ts"] for c in llm.call_args_list[:2]]
        self.assertLess(child, parent)

    def test_permission_wait_expires(self):
        runtime = self.session(execution_mode="folder", permission_policy="strict").runtime
        runtime.control.deadline = time.perf_counter() + 0.1
        with self.assertRaises(tools.BudgetExceededError):
            runtime.dispatch("write", {"path": "test", "content": "test"})
        self.assertFalse((runtime.permission_dir / "PERMISSION_REQUEST.json").exists())
        self.assertFalse((runtime.workspace_dir / "test").exists())

    def test_live_meta_cog_toggle_is_a_control_not_a_prompt(self):
        session = self.session(execution_mode="folder", meta_cog_enabled=False, budget_enabled=False)
        key = "test:live"
        server._SESSIONS[key] = session
        self.addCleanup(server._SESSIONS.pop, key, None)
        started, release = threading.Event(), threading.Event()

        responses = iter([reply("", tool("list")), reply("", tool("list", path=".")), reply("done")])

        def provider(*args, **kwargs):
            if len(session.messages) > 2 and not started.is_set():
                started.set()
                release.wait(3)
            return next(responses)

        verdict = {"health": "ok", "issue": "", "steer": ""}
        with patch("wrapper.call_llm", side_effect=provider), \
                patch("internal_tools.review.run_meta_critic", return_value=(verdict, {}, 1)) as critic:
            server._queue_turn(key, session, "inspect")
            worker = server._WORKERS[key]
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(server._queue_turn(key, session, "/meta-cog on"), {"ok": True, "applied": True})
                state = json.loads((session.session_dir / "session_state.json").read_text())
                self.assertTrue(state["meta_cog_enabled"])
                self.assertTrue(session._inbox.empty())
            finally:
                release.set()
                worker.join(3)
            self.assertFalse(worker.is_alive())
            critic.assert_called_once()
            self.assertIn("s1 list", critic.call_args.args[4])
            self.assertEqual([m["content"] for m in session.messages if m["role"] == "user"], ["inspect"])

    def test_web_stop_and_delete_join_workers(self):
        for delete in (False, True):
            with self.subTest(delete=delete):
                session = self.session(execution_mode="folder", access_scope="host", budget_enabled=False)
                key = "test:chat"
                server._SESSIONS[key] = session
                self.addCleanup(server._SESSIONS.pop, key, None)
                started = threading.Event()
                launch = subprocess.Popen

                def start_process(*args, launch=launch, started=started, **kwargs):
                    proc = launch(*args, **kwargs)
                    started.set()
                    return proc

                with patch("subprocess.Popen", side_effect=start_process), \
                        patch("wrapper.call_llm", return_value=reply("", tool("run_shell_command", cmd="sleep 10"))):
                    server._queue_turn(key, session, "test")
                    self.assertTrue(started.wait(2))
                    worker = server._WORKERS[key]
                    start = time.perf_counter()
                    self.assertTrue(server._stop_session(key, delete=session.session_dir if delete else None))
                    self.assertLess(time.perf_counter() - start, 2)
                    self.assertFalse(worker.is_alive())
                    self.assertNotIn(key, server._WORKERS)
                    self.assertEqual(session.session_dir.exists(), not delete)
                    self.assertEqual(session.status, "idle")

    def test_model_selection_persists_and_workers_use_only_selected_providers(self):
        from internal_tools import models

        with patch("wrapper.resolve_llm_provider", side_effect=tools.resolve_llm_provider), \
                patch.object(models, "_ollama_models", return_value=["qwen3:4b", "lfm3:latest"]), \
                patch.object(models.shutil, "which", return_value="/bin/test"):
            session = self.session(execution_mode="folder")
            session.send("/model ollama qwen3:4b")
            session.send("/model worker codex sol")
            self.assertEqual(session.send("/model ollama missing")["status"], "error")
            restored = self.session()
            self.assertEqual(restored.cfg["model"], "qwen3:4b")
            self.assertEqual(restored.worker_model, "codex sol")
            with patch("wrapper.call_llm", return_value=reply("done")) as call:
                restored.spawn_subagent("Researcher", "check")
                restored.spawn_subagent("Reviewer", "review", model="main")
                denied = restored.spawn_subagent("Other", "check", model="agy helium")
            self.assertIn("ERROR", denied)
            self.assertEqual([c.args[2]["provider"] for c in call.call_args_list], ["codex", "ollama"])
            self.assertEqual(restored.cfg["provider"], "ollama")
            restored.send("/model worker inherit")
            self.assertEqual(self.session().worker_model, "")

    def test_ollama_without_key_and_direct_cli_profiles(self):
        from internal_tools import llm

        cfg = tools.resolve_llm_provider("ollama", "qwen3:4b")
        headers, payload = llm._model_request(cfg, [], wrapper.BASE_TOOL_SCHEMAS, 512, 0.2)
        self.assertNotIn("Authorization", headers)
        self.assertEqual(payload["model"], "qwen3:4b")
        self.assertEqual(payload["tool_choice"], "auto")
        messages = [{"role": "system", "content": "unrelated fixed context"}, {"role": "user", "content": "check"}]
        usage = {"input_tokens": 123, "output_tokens": 9}
        responses = {
            "agy": [{"event": "result", "result": {"status": "SUCCESS", "response": "ready", "usage": usage}}],
            "codex": [{"type": "item.completed", "item": {"type": "agent_message", "text": "ready"}},
                      {"type": "turn.completed", "usage": usage}],
        }
        for provider, events in responses.items():
            with self.subTest(provider=provider):
                stdout = "\n".join(json.dumps(event) for event in events)
                result = subprocess.CompletedProcess([], 0, stdout, "")
                with patch.object(tools.TurnControl, "run", return_value=result) as run:
                    response, _ = llm.call_llm(messages, wrapper.BASE_TOOL_SCHEMAS, tools.resolve_llm_provider(provider))
                self.assertEqual(response["usage"]["total_tokens"], 132)
                self.assertEqual(response["choices"][0]["message"]["content"], "ready")
                argv = run.call_args.args[0]
                self.assertEqual(argv[0], provider)
                self.assertNotIn("unrelated fixed context", " ".join(argv) + run.call_args.kwargs["input"])
                if provider == "agy":
                    self.assertIn("--disable-slash-commands", argv)
                    self.assertIn("minik-lean", argv)
                else:
                    self.assertIn("--ephemeral", argv)
                    self.assertIn("--ignore-user-config", argv)
                    self.assertIn("check", run.call_args.kwargs["input"])

    def test_cli_budget_cutoff_reserves_time_for_synthesis(self):
        session = self.session(execution_mode="folder", budget_override_s=5)
        session.cfg = tools.resolve_llm_provider("agy", "helium")
        response = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "final summary"}})
        deadlines = []

        def process(control, args, **kwargs):
            deadlines.append(control.deadline)
            if len(deadlines) == 1:
                control.deadline = time.perf_counter() - 1
                raise subprocess.TimeoutExpired(args, 1)
            return subprocess.CompletedProcess(args, 0, response, "")

        with patch.object(tools.TurnControl, "run", autospec=True, side_effect=process):
            result = session.send("inspect")
        self.assertEqual(result["status"], "budget_reached")
        self.assertIn("final summary", result["summary"])
        self.assertAlmostEqual(deadlines[1] - deadlines[0], 0.75, places=4)

    def test_model_retry_and_cancellation(self):
        from internal_tools import llm

        stop = threading.Event()
        with patch.object(llm, "_request_model", side_effect=[
            (429, {"retry-after": "0"}, "busy"), (200, {}, '{"choices": []}'),
        ]) as request:
            result, _ = llm.call_llm([], [], CFG, cancel_event=stop)
            self.assertEqual(result, {"choices": []})
            self.assertEqual(request.call_count, 2)
        with patch.object(llm, "_request_model", return_value=(503, {}, "busy")) as request:
            with self.assertRaisesRegex(RuntimeError, "1 attempts"):
                llm.call_llm([], [], CFG, max_attempts=1)
            request.assert_called_once()
        stop.set()
        with self.assertRaises(wrapper.RunCancelledError):
            llm.call_llm([], [], CFG, cancel_event=stop)

    def test_model_cancellation_closes_pending_request(self):
        from internal_tools import llm

        started = threading.Event()
        release = threading.Event()
        stop = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"{")
                started.set()
                release.wait(3)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
            thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                cfg = dict(CFG, url=f"http://127.0.0.1:{http.server_port}/chat")
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(llm.call_llm, [], [], cfg, cancel_event=stop)
                    self.assertTrue(started.wait(2))
                    stop.set()
                    with self.assertRaises(wrapper.RunCancelledError):
                        future.result(1)
            finally:
                release.set()
                http.shutdown()
                thread.join()

    def test_slow_http_body_respects_deadline(self):
        release = threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"partial")
                release.wait(5)

        http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            runtime = self.session(execution_mode="folder").runtime
            start = time.perf_counter()
            runtime.control.deadline = start + 0.5
            with self.assertRaises(tools.BudgetExceededError):
                runtime.http("GET", f"http://127.0.0.1:{http.server_port}/")
            self.assertLess(time.perf_counter() - start, 1.5)
        finally:
            release.set()
            http.shutdown()
            thread.join()
            http.server_close()
