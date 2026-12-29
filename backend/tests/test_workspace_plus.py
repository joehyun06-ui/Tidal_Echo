"""End-to-end Desk API, with disposable SQLite, local Pi, and fake external providers."""
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch, AsyncMock
import zipfile

from PIL import Image
from backend import web_workspace as d, workspace_cloud as cloud, workspace_tree as tree
from backend.tests import test_workspace_lab as lab, test_workspace_mcp as plugins

decision = lab.decision


class Extended(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = lab.Lab.asyncSetUp
    post = lab.Lab.post
    create = lab.Lab.create
    save = lab.Lab.save
    begin = lab.Lab.begin
    control = lab.Lab.control
    latest = lab.Lab.latest
    options = lab.Lab.options
    connect = lab.Lab.connect
    setup_plugin = plugins.Workbench.setup_plugin
    select = plugins.Workbench.select

    async def current(self):
        return (await self.post("read"))["current"]

    async def approve(self):
        job = await self.latest()
        self.assertEqual(job["state"], "paused", job)
        args = dict(ticket=self.ticket, nonce=job["approval"]["nonce"], target="", provider="")
        await self.post("approve", **args)
        await self.post("approve", 409, **args)

    async def write(self, path="app/src/main.js", body="const a = 1;\n", digest=""):
        await self.post("tree_write", path=path, digest=digest, body=body)
        return (await self.post("tree_read", path=path))["digest"]

    async def test_fork_switch_archive_distinct_history_and_freeze(self):
        await self.create()
        await self.begin(kind="consult", cap=1)
        await self.worker.tick()
        board = (await self.current())["timeline"]
        await self.post("hall_fork", seq=board[0]["seq"], title="分支")
        p = await self.current()
        self.assertEqual(len(p["timeline"]), 1)
        await self.post("clear_board")
        await self.post("hall_archive")
        self.assertEqual((await self.current())["timeline"], board)
        await self.post("hall_switch", room=p["room"])
        self.assertEqual((await self.current())["timeline"], [])
        await self.post("hall_shelve", archived=True)
        await self.begin(code=409)
        await self.post("hall_settings", 409, title="改", profile="", preferred="", extended=True)
        await self.post("hall_shelve", archived=False)
        self.assertFalse((await self.current())["archived"])

    async def test_room_materials_and_roles_are_isolated(self):
        await self.create()
        first = await self.save("river.md", "private-1")
        second = await self.save("lake.md", "shared-2")
        await self.options(share=True)
        await self.post("hall_settings", title="窗口甲", profile="甲的角色", preferred="a", extended=True)
        await self.begin(kind="consult", cap=1, files=[first])
        await self.worker.tick()  # verify selected file
        await self.worker.tick()
        before = await self.current()
        self.assertIn("river.md", str(before["timeline"][-1]["materials"]))
        self.assertNotIn("private-1", str(before["timeline"][-1]["materials"]))
        await self.post("hall_new", title="协作乙")
        await self.post("hall_settings", title="协作乙", profile="乙的角色", preferred="b", extended=True)
        await self.begin(kind="consult", cap=1, files=[second], sid="b")
        await self.worker.tick()  # verify selected file
        await self.worker.tick()
        room = await self.current()
        sent = json.loads(self.model.call_args.args[0][1]["content"])
        self.assertEqual(sent["history"], [])
        self.assertEqual(sent["profile"], "乙的角色")
        self.assertNotIn("private-1", str(sent))
        self.assertIn("lake.md", str(room["timeline"][-1]["materials"]))
        self.assertNotIn("river.md", str(room["timeline"]))
        self.assertTrue(room["jobs"][1]["isolated"])
        await self.post("hall_switch", room="")
        self.assertEqual((await self.current())["timeline"], before["timeline"])

    async def test_profile_and_cursor_respect_share(self):
        await self.create()
        await self.post("hall_settings", title="写作", profile="简洁", preferred="a", extended=True)
        await self.options(share=True)
        await self.begin(kind="consult", cap=1)
        await self.worker.tick()
        await self.latest()
        await self.begin(kind="consult", cap=1)
        await self.worker.tick()
        payload = json.loads(self.model.call_args.args[0][1]["content"])
        self.assertEqual(payload["profile"], "简洁")
        self.assertEqual(payload["history"], [])
        await self.latest()
        await self.options(share=False)
        await self.begin(kind="consult", cap=1, sid="b")
        await self.worker.tick()
        self.assertEqual(json.loads(self.model.call_args.args[0][1]["content"])["history"], [])

    async def test_reminder_durable_once_and_cross_project_context(self):
        await self.create()
        now = d.now()
        await self.post("hall_alarm", 400, body="过期", due=now-1)
        await self.post("hall_alarm", body="截止提醒", due=now+10000)
        self.assertEqual(d.notice(self.path)["active"], 1)
        first = self.pid
        await self.post("hall_new", title="阅读")
        with patch.object(d, "now", return_value=now+20000):
            await self.worker.tick()
            await self.worker.tick()
        self.model.assert_not_called()
        self.assertEqual(d.notice(self.path)["unread"], 1)
        self.assertFalse((await self.current())["timeline"])
        await self.create("另一个")
        args = dict(query="截止", start=now-1000, end=now+30000, before=0)
        self.assertFalse((await self.post("hall_search", range="project", **args))["results"])
        found = (await self.post("hall_search", range="all", **args))["results"]
        self.assertEqual(len(found), 1)
        seq = found[0]["seq"]
        self.assertEqual((await self.post("hall_context", project=first, seq=seq))["events"][0]["body"], "截止提醒")
        await self.post("hall_context", 404, project=self.pid, seq=seq)
        p = (await self.post("read", id=first))["current"]
        await self.post("hall_dismiss", alarm=p["reminders"][0]["id"])
        self.assertEqual(d.notice(self.path)["unread"], 0)

    async def test_alarm_proposal_has_no_effect_before_consent(self):
        await self.create()
        self.model.side_effect = [decision("schedule_reminder", message="检查", minutes="15"), decision("answer", text="ok")]
        await self.begin()
        await self.worker.tick()
        self.assertFalse((await self.current())["reminders"])
        await self.approve()
        await self.worker.tick()
        self.assertEqual((await self.current())["reminders"][0]["body"], "检查")

    async def test_steer_only_after_pause_and_fresh_budget(self):
        await self.create()
        await self.begin()
        args = dict(ticket=self.ticket, instruction="修改目标", budget=3)
        await self.post("steer", 409, **args)
        await self.control("pause")
        await self.post("steer", 400, **{**args, "budget": 9})
        await self.post("steer", **args)
        self.model.return_value = decision("answer", text="收到")
        await self.worker.tick()
        self.assertIn("修改目标", json.loads(self.model.call_args.args[0][1]["content"])["task"])
        self.assertEqual((await self.latest())["cap"], 3)

    async def photo(self):
        await self.create()
        buf = io.BytesIO()
        Image.new("RGB", (90, 60), "blue").save(buf, "JPEG", comment=b"discard-private")
        jpeg = base64.b64encode(buf.getvalue()).decode()
        await self.post("hall_photo", 400, title="图片", jpeg="YWJj")
        p = (await self.post("hall_photo", title="截图", jpeg=jpeg))["current"]
        self.assertNotIn(jpeg, json.dumps(p))
        photo = p["photos"][0]["id"]
        blob = (await self.post("hall_image", photo=photo))["jpeg"]
        self.assertNotIn(b"discard-private", base64.b64decode(blob))
        return photo

    async def test_private_photo_cross_room_block_and_api_opt_in(self):
        photo = await self.photo()
        await self.post("hall_new", title="私密")
        await self.post("hall_image", 404, photo=photo)
        await self.begin(photos=[photo], code=404)
        await self.post("hall_switch", room="")
        await self.begin(kind="consult", cap=1, photos=[photo])
        await self.post("hall_delete_photo", 409, photo=photo)
        await self.worker.tick()
        content = self.model.call_args.args[0][1]["content"]
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        await self.latest()
        await self.post("hall_delete_photo", photo=photo)
        self.assertFalse((await self.current())["photos"])

    async def test_native_photo_tempfile_removed_after_request(self):
        photo = await self.photo()
        self.provider = "codex"
        observed = []

        async def native(runtime, sid, rid, prompt, message):
            observed.append(message.images[0].path)
            self.assertTrue(observed[0].read_bytes().startswith(b"\xff\xd8"))
            return {"outcome": "success", "text": "蓝色"}

        self.native.side_effect = native
        await self.begin(kind="consult", cap=1, photos=[photo])
        await self.worker.tick()
        self.assertEqual((await self.latest())["state"], "done")
        self.assertFalse(observed[0].exists())

    async def test_tree_conflict_history_rename_and_copy(self):
        await self.create()
        for name in ("../src", "a/./b", "a//b", "/foo", "a\\b", "nul.txt", ".env", "a/.git/config"):
            await self.post("tree_write", 400, path=name, digest="", body="")
        path = "app/src/main.js"
        digest = await self.write()
        await self.post("tree_write", 409, path="app", digest="", body="collision")
        await self.post("tree_write", 409, path=path, digest="", body="stale")
        args = dict(path=path, digest=digest, match="1", replacement="2")
        req = await self.post("tree_diff", method="ws_edit", args=args)
        self.assertIn("+const a = 2;", req["diff"])
        updated = await self.write(path, req["body"], digest)
        versions = (await self.post("tree_versions"))["versions"]
        r = await self.post("tree_revision", version=versions[0]["rev"])
        self.assertEqual(r["digest"], updated)
        self.assertEqual(tree.digest(r["body"]), digest)
        await self.post("tree_rename", path=path, digest=updated, dest="app/b.js")
        await self.post("tree_read", 404, path=path)
        self.assertEqual((await self.post("tree_find", query="const"))["matches"][0][0], "app/b.js")
        result = await self.post("tree_copy", path="app/b.js", name="b.js")
        await self.post("tree_import", file=result["current"]["files"][0]["id"], path=path)
        await self.post("tree_remove", path=path, digest=updated)
        await self.create("独立")
        await self.post("tree_revision", 404, version=versions[0]["rev"])

    async def test_zip_paths_and_patch_roundtrip(self):
        await self.create()
        name = "程序/test.py"
        await self.write(name, "a\nb")
        for before, after in [("a\nb", "A\nB"), ("", "一\n"), ("x\n", ""), ("one\ntwo\n", "one\ntwo\nthree")]:
            self.assertEqual(tree.patch(before, tree.diff(name, before, after)), after)
        with self.assertRaises(d.Error):
            tree.patch("a\n", "@@ -1 +1 @@\n-x\n+y\n")
        r = await self.client.post("/app/workspace", json=dict(id=self.pid, sid="a", op="tree_bundle", rev=self.rev))
        self.assertEqual(zipfile.ZipFile(io.BytesIO(r.content)).read(name), b"a\nb")

    async def test_web_dependency_state_and_stale_write(self):
        await self.create()
        path = "view/home.html"
        digest = await self.write(path, "<script src='../dep.js'></script>")
        await self.write("dep.js", "x()")
        await self.write("other.md", "private")
        await self.post("tree_open", 400, path=path, names=["other.md"])
        self.assertEqual((await self.post("tree_open", path=path, names=["dep.js"]))["extra"], [["dep.js", "x()"]])
        await self.post("tree_state", path=path, value={"n": 1}, version=0)
        await self.post("tree_state", 409, path=path, value={}, version=0)
        await self.post("tree_event", path=path, body="新成绩")
        self.assertEqual((await self.current())["timeline"][-1]["body"], "新成绩")
        await self.write(path, "changed", digest)
        self.assertIsNone((await self.post("tree_open", path=path, names=[]))["value"])

    async def test_pi_reads_only_selected_and_approval_is_one_shot(self):
        await self.create()
        name = "src/a.txt"
        digest = await self.write(name, "blue")
        await self.write("other.txt", "hidden text")
        self.model.side_effect = [
            decision("ws_read", path="other.txt", offset="0"), decision("ws_grep", query="blue"),
            decision("ws_edit", path=name, digest=digest, match="blue", replacement="red"),
            decision("answer", text="修正完毕")]
        await self.begin(tree=[name])
        await self.worker.tick()
        j = await self.latest()
        self.assertEqual(j["approval"]["action"], "change")
        self.assertEqual((await self.post("tree_read", path=name))["body"], "blue")
        await self.approve()
        await self.worker.tick()
        await self.latest()
        self.assertEqual((await self.post("tree_read", path=name))["body"], "red")
        payload = self.model.call_args.args[0][1]["content"]
        self.assertNotIn("hidden text", payload)
        self.assertEqual(json.loads(payload)["previous"][0]["failure"], "tree_denied")
        self.assertEqual((await self.latest())["state"], "done")

    async def test_agent_mcp_search_load_and_wait(self):
        await self.setup_plugin()
        await self.select()
        self.model.side_effect = [decision("mcp_search", query="stats"), decision("mcp_load", uid=self.uid),
                                  decision("mcp_call", uid=self.uid, arguments='{"text":"hello"}')]
        await self.begin()
        await self.worker.tick()
        self.assertEqual((await self.latest())["approval"]["action"], "mcp")
        previous = json.loads(self.model.call_args.args[0][1]["content"])["previous"]
        self.assertEqual(previous[0]["data"][0]["uid"], self.uid)
        self.assertIn("text_stats", json.dumps(previous[1]["data"]))

    async def test_agent_shell_shows_source_inputs_and_cancel(self):
        await self.create()
        await self.connect()
        await self.write("src/a.py", "print(1)")
        self.model.return_value = decision("shell_exec", script="python3 src/a.py")
        await self.begin(tree=["src/a.py"])
        with patch.object(cloud, "sandbox", new_callable=AsyncMock) as vm:
            await self.worker.tick()
            j = await self.latest()
            self.assertEqual(j["inputs"], ["src/a.py"])
            self.assertEqual(j["approval"]["source"], "python3 src/a.py")
            await self.control("cancel")
            await self.worker.tick()
            vm.assert_not_awaited()

    async def test_bash_only_selected_paths_deny_all_and_archive(self):
        from render.sandbox import SandboxExecOutput, SandboxExecExit
        await self.create()
        await self.connect()
        await self.write("src/a.txt", "ok")
        await self.write("src/b.txt", "private")
        args = dict(kind="vm", cap=0, file="", packages="", shell="cat src/a.txt > out.txt", tree=["src/a.txt"])
        await self.begin(**args, outputs=["../a"], code=400)
        await self.begin(**args, outputs=["out.txt"])

        async def upload(sid, tmp, remote):
            self.assertFalse((Path(tmp)/"src/b.txt").exists())
            self.assertEqual((Path(tmp)/"src/a.txt").read_text(), "ok")
            self.assertTrue((Path(tmp)/"task.sh").is_file())

        async def execute(sid, command):
            if "bash --noprofile" in command:
                yield SandboxExecOutput("stdout", "log")
            else:
                self.assertIn("python3 -I", command)
                yield SandboxExecOutput("stdout", '{"out.txt":"b2s="}')
            yield SandboxExecExit(0)

        box = SimpleNamespace(create=AsyncMock(return_value=SimpleNamespace(id="mock")),
                              wait_until_running=AsyncMock(), copy_to=upload, exec=execute, terminate=AsyncMock())
        with patch("render.RenderAsync", return_value=SimpleNamespace(sandboxes=box)):
            await self.worker.tick()
        self.assertEqual(box.create.call_args.kwargs["network_policy"], "deny-all")
        box.terminate.assert_awaited_once()
        j = await self.latest()
        self.assertEqual(j["state"], "done", j)
        raw = await self.post("download", file=j["output"])
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            self.assertEqual(z.read("artifacts/out.txt"), b"ok")
            self.assertEqual(z.read("run.log"), b"log")

    async def test_github_multi_file_atomic_review_and_stale_submit(self):
        await self.create()
        await self.connect("github")
        writes = []
        base, ref, commit = ("a"*40, "b"*40, "c"*40)

        def stub(client, route, body=None):
            if body:
                writes.append((route, body))
            return {"": {"default_branch": "main"},
                    "commits/main": {"sha": base, "commit": {"tree": {"sha": ref}}},
                    "git/trees/"+ref: {"truncated": False, "tree": [
                        dict(path="a.js", type="blob", mode="100755", size=1, sha=ref)]},
                    "git/blobs/"+ref: {"content": "YQ==", "encoding": "base64"},
                    "git/trees": {"sha": ref}, "git/commits": {"sha": commit}, "git/refs": {},
                    "pulls": {"head": {"sha": commit}, "base": {"sha": base}, "number": 9}}[route]

        with patch.object(cloud, "request", stub):
            await self.post("repo_pull", 404, paths=["a.js", "b.js"])
            self.assertFalse((await self.current())["tree"])
            await self.post("repo_pull", 400, paths=[".github/workflows/test.yml"])
            await self.post("repo_pull", paths=["a.js"])
            await self.write("a.js", "new", tree.digest("a"))
            await self.write("sub/a.md", "docs")
            names = ["a.js", "sub/a.md"]
            diff = await self.post("repo_compare", paths=names)
            self.assertEqual(len(diff["entries"]), 2)
            await self.write("extra.txt", "local")
            await self.post("repo_submit", 409, nonce=diff["nonce"])
            self.assertFalse(writes)
            diff = await self.post("repo_compare", paths=names)
            await self.post("repo_submit", nonce=diff["nonce"])
            self.assertEqual([x["path"] for x in writes[0][1]["tree"]], names)
            self.assertEqual(writes[0][1]["tree"][0]["mode"], "100755")

    async def test_room_specific_models_do_not_alter_session_or_credentials(self):
        await self.create()
        await self.post("hall_models", 400, api="", codex="", effort="high")
        await self.post("hall_models", api="local/a", codex="fixture-codex", effort="high")
        route = dict(url="https://example.invalid", key="fixture-only", model="normal")
        self.worker.legacy.main_chain = lambda: [route]
        await self.begin(kind="consult", cap=1)
        await self.worker.tick()
        self.assertEqual(self.model.call_args.kwargs["selected_route"]["model"], "local/a")
        self.assertEqual(route["model"], "normal")
        self.assertNotIn(route["key"], self.model.call_args.args[0][1]["content"])
        self.provider = "codex"
        self.worker.runtime.config = SimpleNamespace(store_path=self.path)
        await self.latest()
        await self.begin(kind="consult", cap=1)
        original = dict(model="pinned", reasoning_effort="low", api_session="a", model_provider="fixture")
        with patch("backend.web_codex_fork._pin", return_value=original):
            await self.worker.tick()
        self.assertEqual(self.native.call_args.kwargs["owned_session"]["reasoning_effort"], "high")
        self.assertEqual(original["model"], "pinned")
        await self.latest()
        p = (await self.post("hall_new", title="独立"))["current"]
        self.assertFalse(any(p["models"].values()))

    async def test_tree_batch_all_or_nothing_and_null_rejected(self):
        await self.create()
        one = dict(path="site/home.html", body="<b>hi</b>")
        await self.post("tree_batch", 409, files=[one, one])
        self.assertFalse((await self.current())["tree"])
        await self.post("tree_batch", files=[one, dict(path="site/index.js", body="start()")])
        await self.post("tree_write", 400, path=one["path"], digest=tree.digest(one["body"]), body=None)
        self.assertEqual(len((await self.current())["tree"]), 2)

    async def test_interactive_task_replies_to_exact_app_only(self):
        await self.create()
        fid = await self.save("example.html", "<p>private code</p>")
        await self.options(share=True, rules="private rules")
        await self.post("web_save", file=fid, version=0, value={"turn": 1})
        target = dict(file=fid, path="", version=1)
        await self.begin(kind="consult", cap=1, reply_app=target)
        await self.worker.tick()
        self.assertEqual((await self.latest())["state"], "done")
        self.assertEqual((await self.post("web_open", file=fid))["reply"], "模拟成果")
        payload = self.model.call_args.args[0][1]["content"]
        self.assertEqual(json.loads(payload)["app_state"]["turn"], 1)
        self.assertNotIn("private", payload)
        self.assertNotIn("目标", payload)
        await self.post("web_save", file=fid, version=1, value={"turn": 2})
        self.assertEqual((await self.post("web_open", file=fid))["reply"], "")
        await self.begin(kind="consult", cap=1, reply_app=target, code=409)

    async def test_engineering_app_reply_and_stale_task(self):
        await self.create()
        name = "a/home.html"
        await self.write(name, "<p>Hello</p>")
        target = dict(file="", path=name, version=0)
        await self.begin(kind="consult", cap=1, reply_app=target)
        await self.post("tree_state", path=name, version=0, value=["ok"])
        await self.worker.tick()
        self.assertEqual((await self.latest())["reason"], "app_changed")
        self.model.assert_not_awaited()
        await self.begin(kind="consult", cap=1, reply_app={**target, "version": 1})
        await self.worker.tick()
        await self.latest()
        self.assertEqual((await self.post("tree_open", path=name, names=[]))["reply"], "模拟成果")
        await self.post("tree_state", path=name, version=1, value=[])
        self.assertFalse((await self.post("tree_open", path=name, names=[]))["reply"])

    async def test_agent_checkpoint_inspection_uses_only_its_own_steps(self):
        await self.create()
        self.model.side_effect = [decision("plan", text="先看进度"), decision("ws_job"), decision("answer", text="ok")]
        await self.begin()
        await self.worker.tick()
        self.assertEqual((await self.latest())["state"], "done")
        previous = json.loads(self.model.call_args.args[0][1]["content"])["previous"]
        self.assertEqual(previous[-1]["events"], ["plan"])
