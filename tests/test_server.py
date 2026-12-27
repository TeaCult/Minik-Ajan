import http.client
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import server


class ServerPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "approved project"
        self.other = self.root / "unapproved"
        self.users = self.root / "sessions" / "users"
        self.runs = self.root / "runs"
        self.db = self.users.parent / "users.json"
        for folder in (self.project, self.other, self.users, self.runs):
            folder.mkdir(parents=True)

        self.enterContext(patch.dict(os.environ, {
            "MINIK_ALLOWED_WORKSPACE_ROOTS": str(self.project),
            "MINIK_ALLOW_LAN": "0", "MINIK_HOST": "127.0.0.1",
        }))
        self.enterContext(patch.multiple(
            server, _HERE=self.root, USERS_ROOT=self.users, SESSIONS_ROOT=self.users.parent,
            USERS_DB=self.db, RUNS_ROOT=self.runs, _SESSIONS={}, _WORKERS={}, _STOPPING=set(),
        ))
        self.enterContext(patch("wrapper._HERE", self.root))
        self.enterContext(patch.object(server, "POLICY", server.WebPolicy.from_env()))
        self.enterContext(patch("wrapper.resolve_llm_provider", return_value={
            "url": "https://example.invalid", "provider": "test", "model": "demo", "api_key": "dummy",
        }))
        self.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.MinikHandler)
        self.thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.start()
        self.addCleanup(self.stop_server)
        self.cookie = ""

    def stop_server(self):
        self.http.shutdown()
        self.thread.join()
        self.http.server_close()
        server._cleanup_all()

    def request(self, method, path, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=3)
        try:
            conn.request(method, path, json.dumps(data) if data is not None else None,
                         {"Cookie": self.cookie, "Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read()
            if response.getheader("Set-Cookie"):
                self.cookie = response.getheader("Set-Cookie").split(";")[0]
            if response.getheader("Content-Type", "").startswith("application/json"):
                body = json.loads(body)
            return response.status, body
        finally:
            conn.close()

    def register(self, name="owner"):
        return self.request("POST", "/api/auth/register", {"username": name, "password": "test-only"})

    def create(self, **data):
        status, state = self.request("POST", "/api/sessions", data)
        self.assertEqual(status, 201, state)
        return state

    def test_bind_and_project_configuration(self):
        os.environ.pop("MINIK_HOST")
        self.assertEqual(server.WebPolicy.from_env().host, "127.0.0.1")
        os.environ["MINIK_HOST"] = "0.0.0.0"
        with self.assertRaises(server.PolicyError):
            server.WebPolicy.from_env()
        os.environ["MINIK_ALLOW_LAN"] = "1"
        self.assertEqual(server.WebPolicy.from_env().host, "0.0.0.0")
        self.assertFalse(server.POLICY.can_register("192.168.1.4", {}))
        for path in ("/", str(Path.home()), "relative", str(self.runs), str(self.users.parent)):
            with self.subTest(path=path):
                os.environ["MINIK_ALLOWED_WORKSPACE_ROOTS"] = path
                with self.assertRaises(server.PolicyError):
                    server.WebPolicy.from_env()
        os.environ["MINIK_ALLOWED_WORKSPACE_ROOTS"] = os.pathsep.join(map(str, [self.project, self.other, self.project]))
        self.assertEqual(server.WebPolicy.from_env().projects, (self.project, self.other))

    def test_only_first_owner_and_authenticated_projects(self):
        self.assertEqual(self.request("GET", "/api/me")[0], 401)
        self.assertEqual(self.request("GET", "/api/auth/status"), (200, {"registration_open": True}))
        status, profile = self.register()
        self.assertEqual(status, 200)
        self.assertEqual(profile["projects"], [str(self.project)])
        self.assertEqual(self.request("GET", "/api/auth/status"), (200, {"registration_open": False}))
        self.assertEqual(self.register("another")[0], 403)
        self.cookie = ""
        self.assertEqual(self.request("POST", "/api/auth/login", {"username": "owner", "password": "test-only"})[0], 200)
        self.assertEqual(self.request("GET", "/api/me"), (200, profile))
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_registration_is_serialized(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.register, ["first", "second"]))
        self.assertEqual(sorted(status for status, _ in results), [200, 403])
        self.assertEqual(len(json.loads(self.db.read_text())), 1)

    def test_corrupt_accounts_do_not_reopen_registration(self):
        self.db.write_text("{")
        self.assertEqual(self.register()[0], 503)
        self.assertEqual(self.request("GET", "/api/auth/status")[0], 503)
        self.assertEqual(self.db.read_text(), "{")

    def test_fresh_and_approved_workspaces_in_both_modes(self):
        self.register()
        for mode in ("docker", "folder"):
            for workspace in ("", str(self.project)):
                with self.subTest(mode=mode, workspace=workspace):
                    state = self.create(execution_mode=mode, workspace=workspace)
                    sid = state["id"]
                    expected = self.project if workspace else self.runs / "owner" / sid
                    self.assertEqual(state["workspace_dir"], str(expected))
                    self.assertEqual(state["execution_mode"], mode)
                    self.assertTrue(expected.is_dir())
                    server._SESSIONS.pop(f"owner:{sid}").close()
                    restored = server._get_session("owner", sid)
                    self.assertEqual(restored.workspace_dir, expected)
                    self.assertEqual(restored.runtime.execution_mode, mode)
                    self.assertEqual(self.request("GET", f"/api/sessions/{sid}")[0], 200)

    def test_saved_workspace_follows_project_move(self):
        self.register()
        sid = self.create()["id"]
        server._SESSIONS.pop(f"owner:{sid}").close()
        chat = self.users / "owner" / "chats" / sid
        state_path = chat / "session_state.json"
        state = json.loads(state_path.read_text())
        relative = Path("runs") / "owner" / sid
        self.assertEqual(state["workspace_dir"], str(relative))

        moved = self.root / "moved"
        moved.mkdir()
        self.runs.rename(moved / "runs")
        with patch.multiple(server, _HERE=moved, RUNS_ROOT=moved / "runs"):
            _, workspace = server._session_state("owner", sid, chat)
            self.assertEqual(workspace, moved / relative)
            for path in (f"../{relative}", f"runs/other/{sid}"):
                state["workspace_dir"] = path
                state_path.write_text(json.dumps(state))
                with self.assertRaises(server.PolicyError):
                    server._session_state("owner", sid, chat)

    def test_parallel_permissions_are_bound_to_request_ids(self):
        self.register()
        state = self.create(execution_mode="folder", access_scope="ask")
        path = f"/api/sessions/{state['id']}"
        runtime = server._SESSIONS[f"owner:{state['id']}"].runtime
        control = runtime.control
        def pending():
            for _ in range(100):
                request = self.request("GET", path + "?meta_only=1&diff=0")[1]["pending_permission"]
                if request:
                    return request
                time.sleep(0.01)
            self.fail("Permission prompt missing")
        with ThreadPoolExecutor(2) as pool:
            try:
                first = pool.submit(server.PermissionQueue.wait, control.permissions,
                                    {"id": "a", "category": "sudo", "detail": "command", "requires_sudo": True}, control)
                self.assertEqual(pending()["detail"], "command")
                second = pool.submit(runtime.read, "../outside")
                self.assertEqual(self.request("POST", path + "/permission", {"id": "wrong", "allow": True})[0], 409)
                answer = {"id": "a", "allow": True, "sudo_password": "fake-password"}
                self.assertEqual(self.request("POST", path + "/permission", answer)[0], 200)
                self.assertEqual(first.result(2), (True, "fake-password"))
                request = pending()
                self.assertIn("outside", request["detail"])
                self.assertEqual(self.request("POST", path + "/permission", answer)[0], 409)
                self.assertEqual(self.request("POST", path + "/permission", {"id": request["id"], "allow": False})[0], 200)
                self.assertIn("PERMISSION_DENIED", second.result(2))
                self.assertFalse(list(runtime.permission_dir.glob("PERMISSION*.json")))
                self.assertFalse(list(runtime.workspace_dir.glob("PERMISSION*.json")))
            finally:
                control.stop.set()

    def test_markdown_is_rendered_only_for_model_output(self):
        self.register()
        state = self.create()
        path = f"/api/sessions/{state['id']}"
        session = server._SESSIONS[f"owner:{state['id']}"]
        text = (
            "# Result\n\n**bold** and *italic*\n\n- item\n\n"
            "| Name | Value |\n| --- | --- |\n| a | 3 |\n\n"
            "```python\nprint('hello')\n```\n\n"
            "[source](https://example.org) [bad](javascript:alert(1))\n\n"
            "<script>alert(1)</script> ![photo](https://example.org/image.png)"
        )
        session.emit("user", text)
        session.emit("assistant", text)
        log = session.session_dir / "events.jsonl"
        self.assertNotIn("markdown", json.loads(log.read_text().splitlines()[-1]))
        user, reply = self.request("GET", path)[1]["events"]
        self.assertNotIn("markdown", user)
        self.assertEqual(reply["text"], text)
        tags = {node.get("tag") for node in reply["markdown"]}
        self.assertTrue({"h1", "strong", "em", "li", "table", "td", "pre", "a"} <= tags)
        self.assertFalse({"script", "img"} & tags)
        self.assertEqual([node["href"] for node in reply["markdown"] if "href" in node], ["https://example.org"])
        self.assertIn({"tag": "pre", "text": "print('hello')\n", "language": "python"}, reply["markdown"])

        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=3)
        try:
            conn.request("GET", path + "/stream?offset=1", headers={"Cookie": self.cookie})
            result = conn.getresponse()
            self.assertEqual(result.readline(), b"id: 2\n")
            self.assertEqual(json.loads(result.readline().removeprefix(b"data: ")), reply)
            self.assertEqual(result.readline(), b"\n")  # EventSource dispatches on the blank line.
        finally:
            conn.close()
            self.request("DELETE", path)

    def test_full_team_markdown_preserves_preview(self):
        from internal_tools.markdown import browser_event

        event = {"type": "team", "text": "Preview", "meta": {"full_text": "Preview\n\n**Details**"}}
        result = browser_event(event)
        self.assertNotIn("full_markdown", event)
        self.assertIn({"tag": "strong"}, result["full_markdown"])
        self.assertNotIn({"tag": "strong"}, result["markdown"])

    def test_sse_snapshot_and_resume(self):
        self.register()
        state = self.create()
        path = f"/api/sessions/{state['id']}"
        session = server._SESSIONS[f"owner:{state['id']}"]
        log = session.session_dir / "events.jsonl"
        log.write_text("".join(json.dumps({"text": str(i)}) + "\n" for i in range(305)) + '{"text":')
        snapshot = self.request("GET", path)[1]
        self.assertEqual(len(snapshot["events"]), 300)
        self.assertEqual(snapshot["total_events"], 305)
        with log.open("a") as out:
            out.write('"next"}\n')
        for offset, last, expected in (("0", "305", 306), ("bad", "", 1), ("-4", "", 1)):
            conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=3)
            try:
                conn.request("GET", path + "/stream?offset=" + offset, headers={"Cookie": self.cookie, "Last-Event-ID": last})
                result = conn.getresponse()
                self.assertEqual(result.readline(), f"id: {expected}\n".encode())
                self.assertTrue(result.readline().startswith(b"data: "))
            finally:
                conn.close()
        self.request("DELETE", path)

    def test_model_catalog_is_authenticated_and_credential_free(self):
        self.assertEqual(self.request("GET", "/api/models")[0], 401)
        self.register()
        with patch("internal_tools.models.model_catalog", return_value={"ollama": ["local:latest"]}):
            status, data = self.request("GET", "/api/models")
        self.assertEqual(status, 200)
        self.assertEqual(data["models"], {"ollama": ["local:latest"]})
        self.assertIn("model", data["commands"])
        self.assertIn("meta-cog", data["commands"])
        self.assertEqual(set(data), {"commands", "models"})

    def test_full_transcript_and_edit_branch(self):
        self.register()
        state = self.create(execution_mode="folder", max_steps=500)
        path = f"/api/sessions/{state['id']}"
        source = server._SESSIONS[f"owner:{state['id']}"]
        log = source.session_dir / "events.jsonl"
        log.write_text("".join(json.dumps({"type": "progress", "text": str(i)}) + "\n" for i in range(305)))
        source.emit("user", "question")
        source.emit("tool", "read", {"full_output": "complete output"})
        source.emit("assistant", "old answer")
        source.emit("user", "later")
        before = log.read_bytes()
        events = self.request("GET", path + "/transcript")[1]["events"]
        self.assertEqual(len(events), 309)
        self.assertEqual(events[306]["meta"]["full_output"], "complete output")
        self.assertEqual(self.request("GET", path)[1]["events"][-2]["event_id"], 308)
        self.assertEqual(self.request("POST", path + "/branch", {"event_id": 307, "text": "bad"})[0], 409)
        status, branch = self.request("POST", path + "/branch", {"event_id": 308, "text": "new answer"})
        self.assertEqual(status, 201)
        session = server._SESSIONS[f"owner:{branch['id']}"]
        self.assertNotEqual(session.workspace_dir, source.workspace_dir)
        self.assertEqual(session.max_steps, 500)
        self.assertEqual(session.messages[1:], [
            {"role": "user", "content": "question"}, {"role": "assistant", "content": "new answer"},
        ])
        self.assertEqual(log.read_bytes(), before)
        self.assertEqual(self.request("GET", f"/api/sessions/{branch['id']}")[1]["events"][-1]["text"], "new answer")

    def test_reject_unapproved_workspaces_and_symlinked_runs(self):
        self.register()
        link = self.project / "link"
        link.symlink_to(self.other, target_is_directory=True)
        for path in ("/", str(self.other), str(self.other / "new"), str(link), str(self.project / ".."),
                     str(self.runs / "other" / "chat_deadbeef"), "relative", None):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", "/api/sessions", {"workspace": path})[0], 403)
        self.assertFalse((self.other / "new").exists())
        (self.runs / "owner").symlink_to(self.other, target_is_directory=True)
        self.assertEqual(self.request("POST", "/api/sessions", {})[0], 403)
        self.assertEqual(list(self.other.iterdir()), [])

    def test_revalidate_cached_and_saved_sessions_before_access(self):
        self.register()
        state = self.create(workspace=str(self.project))
        sid = state["id"]
        base = f"/api/sessions/{sid}"
        (self.other / "PAYLOAD.zip").write_bytes(b"private")
        state["workspace_dir"] = str(self.other)
        state_path = self.users / "owner" / "chats" / sid / "session_state.json"
        state_path.write_text(json.dumps(state))
        with patch("server._git_diff_safe") as diff, patch("server._queue_turn") as queue:
            self.assertEqual(self.request("GET", base)[0], 403)
            self.assertEqual(self.request("GET", base + "/payload")[0], 403)
            self.assertEqual(self.request("POST", base + "/send", {"text": "test"})[0], 403)
            diff.assert_not_called()
            queue.assert_not_called()
        server._SESSIONS.pop(f"owner:{sid}").close()
        self.assertEqual(self.request("POST", base + "/send", {"text": "test"})[0], 403)
        self.assertEqual(self.request("GET", "/api/sessions")[1][0]["status"], "unavailable")
        self.assertEqual(self.request("DELETE", base)[0], 200)
        self.assertTrue((self.other / "PAYLOAD.zip").exists())

    def test_git_diff_and_archive_respect_workspace(self):
        self.register()
        state = self.create(workspace=str(self.project), execution_mode="folder")
        base = f"/api/sessions/{state['id']}"
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        tracked = self.project / "demo.txt"
        tracked.write_text("first")
        subprocess.run(["git", "add", "demo.txt"], cwd=self.project, check=True)
        tracked.write_text("second")
        self.assertIn("+second", self.request("GET", base)[1]["git_diff"])
        external = self.other / "external.txt"
        external.write_text("outside")
        (self.project / "link.txt").symlink_to(external)
        archive = self.project / "PAYLOAD.zip"
        archive.symlink_to(external)
        self.assertEqual(self.request("GET", base + "/payload")[0], 403)
        session = server._get_session("owner", state["id"])
        self.assertIn("ERROR", session.pack_deliverables())
        self.assertEqual(external.read_text(), "outside")
        archive.unlink()
        session.pack_deliverables()
        status, payload = self.request("GET", base + "/payload")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
            self.assertIn("demo.txt", bundle.namelist())
            self.assertNotIn("link.txt", bundle.namelist())
