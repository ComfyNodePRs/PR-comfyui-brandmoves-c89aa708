"""The BrandMoves add-on, against a fake ComfyUI and a fake BrandMoves.

Both fakes are real HTTP servers on this machine's loopback (aiohttp), speaking what the
real ones speak: ComfyUI's /prompt, /history, /queue, /view, /upload/image, /interrupt;
BrandMoves' /computer/pair, the /computer/link socket, /computer/out and /computer/in.
Run:  python -m unittest discover -s addons/comfyui-brandmoves/tests -v
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import link as linkmod  # noqa: E402
import machine  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\nfake-picture"
KEY = "k" * 43
CODE = "KQ74HM"
BUILT_IN = {"EmptyImage", "SaveImage", "LoadImage", "Explode", "Slow"}


class FakeComfy:
    """ComfyUI's classic local API, enough of it: jobs finish after a moment, as the real one does."""

    def __init__(self):
        self.history, self.running, self.pending, self.uploads, self.interrupted, self.deleted, self.prompts = {}, [], [], [], [], [], []
        self.app = web.Application()
        self.app.add_routes([
            web.post("/prompt", self.prompt), web.get("/history/{pid}", self.read_history), web.get("/queue", self.queue),
            web.get("/view", self.view), web.post("/upload/image", self.upload), web.post("/interrupt", self.interrupt), web.post("/queue", self.queue_change),
        ])

    async def prompt(self, request):
        body = await request.json()
        wf = body["prompt"]
        bad = {nid: {"errors": [{"message": "unknown", "details": f"{n['class_type']} is not in this ComfyUI"}], "class_type": n["class_type"]} for nid, n in wf.items() if n["class_type"] not in BUILT_IN}
        if bad:
            return web.json_response({"error": {"type": "prompt_outputs_failed_validation", "message": "Prompt outputs failed validation"}, "node_errors": bad}, status=400)
        pid = f"p{len(self.prompts) + 1}"
        self.prompts.append((pid, wf))
        self.pending.append(pid)
        asyncio.get_running_loop().create_task(self._run(pid, wf))
        return web.json_response({"prompt_id": pid, "number": len(self.prompts), "node_errors": {}})

    async def _run(self, pid, wf):
        await asyncio.sleep(0.15)
        if pid not in self.pending:
            return
        self.pending.remove(pid)
        self.running.append(pid)
        await asyncio.sleep(2.0 if any(n["class_type"] == "Slow" for n in wf.values()) else 0.25)
        if pid not in self.running:
            return
        self.running.remove(pid)
        if any(n["class_type"] == "Explode" for n in wf.values()):
            self.history[pid] = {"status": {"status_str": "error", "completed": False, "messages": [["execution_error", {"exception_message": "Not enough memory on the graphics card.\n"}]]}, "outputs": {}}
            return
        outputs = {nid: {"images": [{"filename": "first_00001_.png", "subfolder": "BrandMoves", "type": "output"}]} for nid, n in wf.items() if n["class_type"] == "SaveImage"}
        self.history[pid] = {"status": {"status_str": "success", "completed": True, "messages": []}, "outputs": outputs}

    async def read_history(self, request):
        pid = request.match_info["pid"]
        return web.json_response({pid: self.history[pid]} if pid in self.history else {})

    async def queue(self, _request):
        return web.json_response({"queue_running": [[0, p, {}, {}, []] for p in self.running], "queue_pending": [[0, p, {}, {}, []] for p in self.pending]})

    async def view(self, request):
        assert request.query["type"] == "output" and request.query["subfolder"] == "BrandMoves"
        return web.Response(body=PNG, content_type="image/png")

    async def upload(self, request):
        form = await request.post()
        f = form["image"]
        self.uploads.append((f.filename, f.file.read()))
        return web.json_response({"name": f.filename, "subfolder": "", "type": "input"})

    async def interrupt(self, request):
        body = await request.json()
        self.interrupted.append(body.get("prompt_id"))
        for pid in list(self.running):
            if pid == body.get("prompt_id"):
                self.running.remove(pid)
                self.history[pid] = {"status": {"status_str": "error", "messages": [["execution_interrupted", {}]]}, "outputs": {}}
        return web.Response()

    async def queue_change(self, request):
        body = await request.json()
        for pid in body.get("delete", []):
            self.deleted.append(pid)
            if pid in self.pending:
                self.pending.remove(pid)
        return web.Response()


class FakeApp:
    """BrandMoves as the add-on meets it: the pairing, the socket, the pictures back, the pictures in."""

    def __init__(self):
        self.key_known = True
        self.hellos, self.said, self.outputs, self.inputs_asked = [], [], [], []
        self.sockets = []
        self.connected = asyncio.Event()
        self.app = web.Application()
        self.app.add_routes([web.post("/computer/pair", self.pair), web.get("/computer/link", self.link), web.put("/computer/out/{job}", self.out), web.get("/computer/in", self.picture_in)])

    def authorised(self, request):
        return self.key_known and request.headers.get("Authorization") == f"Bearer {KEY}"

    async def pair(self, request):
        body = await request.json()
        self.paired_machine = body.get("machine")
        if str(body.get("code", "")).replace(" ", "").upper() != CODE:
            return web.json_response({"says": "That code is not right, or it is more than ten minutes old."}, status=404)
        return web.json_response({"key": KEY})

    async def link(self, request):
        if not self.authorised(request):
            return web.json_response({"says": "not connected"}, status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        self.connected.set()
        async for msg in ws:
            if msg.data == "ping":
                await ws.send_str("pong")
                continue
            m = json.loads(msg.data)
            (self.hellos if m["t"] == "hello" else self.said).append(m)
        return ws

    async def out(self, request):
        if not self.authorised(request):
            return web.Response(status=401)
        self.outputs.append((request.match_info["job"], request.query.get("name"), request.headers.get("Content-Type"), await request.read()))
        return web.json_response({"id": "x"})

    async def picture_in(self, request):
        if not self.authorised(request):
            return web.Response(status=401)
        self.inputs_asked.append(request.query["id"])
        return web.Response(body=b"the-brand-photo", content_type="image/jpeg")

    async def send(self, message):
        await self.sockets[-1].send_str(json.dumps(message))

    def statuses(self, job):
        return [m["status"] for m in self.said if m.get("job") == job]


async def until(check, seconds=5.0):
    for _ in range(int(seconds / 0.02)):
        if check():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("waited and it did not happen")


MACHINE = {"name": "TEST-PC", "system": "linux", "card": {"name": "NVIDIA GeForce RTX 4070", "memory": 12 * 1024**3}, "memory": 32 * 1024**3, "models": {"checkpoints": []}, "packs": ["comfyui-brandmoves"]}


class LinkTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.comfy, self.bm = FakeComfy(), FakeApp()
        self.comfy_server, self.app_server = TestServer(self.comfy.app), TestServer(self.bm.app)
        await self.comfy_server.start_server()
        await self.app_server.start_server()
        self.dir = tempfile.mkdtemp()
        self.store = linkmod.KeyStore(os.path.join(self.dir, "brandmoves", "link.json"))
        linkmod.POLL_SECONDS = 0.05
        linkmod.BACKOFF = [0.05]
        self.link = linkmod.Link(str(self.app_server.make_url("")).rstrip("/"), lambda: str(self.comfy_server.make_url("")).rstrip("/"), lambda: MACHINE, self.store)
        self.runner = asyncio.create_task(self.link.run_forever())

    async def asyncTearDown(self):
        await self.link.close()
        self.runner.cancel()
        await self.comfy_server.close()
        await self.app_server.close()

    async def paired(self):
        said = await self.link.pair("kq7 4hm")
        self.assertTrue(said["ok"], said)
        await asyncio.wait_for(self.bm.connected.wait(), 5)
        await until(lambda: self.bm.hellos)

    async def test_pairs_with_the_code_and_says_the_machine(self):
        self.assertEqual(self.link.status()["state"], "not-paired")
        wrong = await self.link.pair("ZZZ ZZZ")
        self.assertFalse(wrong["ok"])
        self.assertIn("not right", wrong["says"], "BrandMoves' own words reach the person")
        await self.paired()
        self.assertEqual(self.bm.paired_machine, MACHINE)
        self.assertEqual(self.bm.hellos[0]["machine"]["card"]["name"], "NVIDIA GeForce RTX 4070")
        await until(lambda: self.link.status()["state"] == "connected")
        self.assertEqual(self.store.read()["key"], KEY, "the key is kept on this computer")

    async def test_runs_a_job_and_sends_the_picture_back(self):
        await self.paired()
        wf = {"1": {"class_type": "EmptyImage", "inputs": {"width": 512, "height": 512, "batch_size": 1, "color": 0}}, "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "BrandMoves/first"}}}
        await self.bm.send({"t": "run", "job": "job-1", "workflow": wf})
        await until(lambda: "succeeded" in self.bm.statuses("job-1"))
        self.assertEqual(self.bm.statuses("job-1")[0], "queued")
        self.assertIn("running", self.bm.statuses("job-1"))
        self.assertEqual(self.bm.outputs, [("job-1", "first_00001_.png", "image/png", PNG)], "the picture went back before it was said done")
        self.assertEqual(self.comfy.prompts[0][1], wf, "ComfyUI got the workflow as it was sent")

    async def test_a_brand_picture_goes_to_comfyui_as_an_input_file(self):
        await self.paired()
        wf = {"1": {"class_type": "LoadImage", "inputs": {"image": {"__type": "core/ASSET", "info": {"id": "computers/u/in/a/photo.jpg", "file_path": "photo.jpg"}}}}, "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}}}
        await self.bm.send({"t": "run", "job": "job-2", "workflow": wf})
        await until(lambda: "succeeded" in self.bm.statuses("job-2"))
        self.assertEqual(self.bm.inputs_asked, ["computers/u/in/a/photo.jpg"])
        name, data = self.comfy.uploads[0]
        self.assertEqual(data, b"the-brand-photo")
        self.assertEqual(self.comfy.prompts[0][1]["1"]["inputs"]["image"], name, "the reference became ComfyUI's own file name")

    async def test_a_refused_workflow_and_a_failed_run_are_said_in_plain_words(self):
        await self.paired()
        await self.bm.send({"t": "run", "job": "job-3", "workflow": {"1": {"class_type": "MadeUpNode", "inputs": {}}}})
        await until(lambda: "failed" in self.bm.statuses("job-3"))
        failed = [m for m in self.bm.said if m["job"] == "job-3"][-1]
        self.assertEqual(failed["error"]["message"], "ComfyUI could not run it: MadeUpNode is not in this ComfyUI")
        await self.bm.send({"t": "run", "job": "job-4", "workflow": {"1": {"class_type": "Explode", "inputs": {}}}})
        await until(lambda: "failed" in self.bm.statuses("job-4"))
        failed = [m for m in self.bm.said if m["job"] == "job-4"][-1]
        self.assertEqual(failed["error"]["message"], "ComfyUI stopped: Not enough memory on the graphics card.")

    async def test_a_job_is_stopped_when_brandmoves_asks(self):
        await self.paired()
        await self.bm.send({"t": "run", "job": "job-5", "workflow": {"1": {"class_type": "Slow", "inputs": {}}, "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0]}}}})
        await until(lambda: "running" in self.bm.statuses("job-5"))
        await self.bm.send({"t": "cancel", "job": "job-5"})
        await until(lambda: "canceled" in self.bm.statuses("job-5"))
        self.assertEqual(self.comfy.interrupted, ["p1"])
        self.assertNotIn("succeeded", self.bm.statuses("job-5"))

    async def test_comes_back_by_itself_when_the_link_drops(self):
        await self.paired()
        self.bm.connected.clear()
        await self.bm.sockets[-1].close()
        await asyncio.wait_for(self.bm.connected.wait(), 5)
        await until(lambda: len(self.bm.hellos) == 2)
        await until(lambda: self.link.status()["state"] == "connected")

    async def test_disconnected_in_brandmoves_asks_for_a_new_code(self):
        await self.paired()
        self.bm.key_known = False
        await self.bm.sockets[-1].close()
        await until(lambda: self.link.status()["state"] == "not-paired")
        self.assertEqual(self.link.status()["says"], linkmod.Says.ENDED)
        self.assertNotIn("key", self.store.read(), "the old key is forgotten on this computer")


class AddressTest(unittest.TestCase):
    def test_a_key_paired_with_another_address_is_not_used(self):
        store = linkmod.KeyStore(os.path.join(tempfile.mkdtemp(), "link.json"))
        store.write({"key": KEY, "address": "https://elsewhere.example"})
        self.assertEqual(linkmod.Link("https://app.brandmoves.ai", lambda: "", lambda: {}, store).status()["state"], "not-paired")
        store.write({"key": KEY, "address": "https://app.brandmoves.ai"})
        self.assertEqual(linkmod.Link("https://app.brandmoves.ai", lambda: "", lambda: {}, store).status()["state"], "connecting")

    def test_the_box_sends_only_the_code(self):
        with open(os.path.join(os.path.dirname(HERE), "web", "brandmoves.js"), encoding="utf-8") as f:
            box = f.read()
        self.assertIn("JSON.stringify({ code })", box)
        self.assertNotIn("address", box.split("app.registerExtension")[1], "no address setting is shown to a person")


class MachineTest(unittest.TestCase):
    def test_reports_the_machine_without_asking(self):
        class Folders:
            folder_names_and_paths = {k: ([HERE], set()) for k in ("checkpoints", "background_removal", "inpaint", "custom_nodes", "configs")}

            def get_filename_list(self, kind):
                return ["sd_xl_base_1.0.safetensors"] if kind == "checkpoints" else []

            def get_folder_paths(self, kind):
                return [HERE]

            def get_output_directory(self):
                return HERE

        r = machine.report(Folders(), None)
        self.assertEqual(r["models"]["checkpoints"], ["sd_xl_base_1.0.safetensors"])
        self.assertEqual(sorted(r["models"]), ["background_removal", "checkpoints", "inpaint"], "every models folder ComfyUI knows, and only those")
        self.assertIn(r["system"], ("windows", "mac", "linux", "other"))
        self.assertIsInstance(r["diskFree"], int)
        self.assertEqual(set(r), {"name", "system", "card", "memory", "diskFree", "comfy", "models", "packs", "packCommits", "nodes"})
        self.assertEqual(r["nodes"], [])
        self.assertIsInstance(machine.report(None, None)["models"], dict, "outside ComfyUI it still answers")

    def test_reports_the_node_classes_and_the_commit_of_each_pack_brandmoves_installed(self):
        root = tempfile.mkdtemp()
        for name, marker in (("ours", {"commit": "a" * 40, "ready": True}), ("half", {"commit": "b" * 40, "ready": False}), ("theirs", None)):
            os.makedirs(os.path.join(root, name))
            if marker:
                with open(os.path.join(root, name, machine.MARKER), "w", encoding="utf-8") as f:
                    json.dump(marker, f)

        class Folders:
            folder_names_and_paths = {"custom_nodes": ([root], set())}

            def get_folder_paths(self, kind):
                return [root]

            def get_output_directory(self):
                return root

        r = machine.report(Folders(), None, {"VAELoader": object, "INPAINT_LoadInpaintModel": object, "KSampler": object})
        self.assertEqual(r["packs"], ["half", "ours", "theirs"])
        self.assertEqual(r["packCommits"], {"ours": "a" * 40}, "only a pack BrandMoves finished installing names a commit")
        self.assertEqual(r["nodes"], ["INPAINT_LoadInpaintModel", "KSampler", "VAELoader"])


if __name__ == "__main__":
    unittest.main()
