"""Equip, against a fake Hugging Face and a fake GitHub: real HTTP servers on this machine's loopback (aiohttp).

The fake serves files with Range requests as Hugging Face does, can drop a connection part way, answer busy, send a
file at the wrong size, redirect to its "CDN", stream slowly, and serve a pack's zip as codeload.github.com does.
Run:  python -m unittest discover -s addons/comfyui-brandmoves/tests -v
"""

import asyncio
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import equip as eq  # noqa: E402
import link as linkmod  # noqa: E402
import machine  # noqa: E402
from test_link import KEY, MACHINE, FakeApp, FakeComfy, until  # noqa: E402

BODY = bytes(range(256)) * 1200  # 307,200 bytes
SHA = hashlib.sha256(BODY).hexdigest()
NAME = "z_image_turbo_int8_convrot.safetensors"
REV = "6fc90a3b1b653e935a0d175e260736de25b84df5"
RESOLVE = f"/o/repo/resolve/{REV}/"
COMMIT = eq.PACKS["comfyui-inpaint-nodes"]["commit"]
WORDS_NEVER_SAID = ("vram", "gpu", "model file")


def pack_zip(top="comfyui-inpaint-nodes-" + COMMIT, extra=None, requirements="opencv-python\n"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"{top}/__init__.py", "NODE_CLASS_MAPPINGS = {}\n")
        if requirements is not None:
            z.writestr(f"{top}/requirements.txt", requirements)
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


def local_rule(base):
    """The rule, pointed at the fakes on this machine: a pinned Hugging Face path and a GitHub release path."""
    return eq.Rule(
        schemes={"http"},
        sources=[eq.Source("127.0.0.1", r"^/o/repo/resolve/[0-9a-f]{40}/[^?#]+$", {"127.0.0.1"}), eq.Source("127.0.0.1", r"^/o/repo/releases/download/[^/]+/[^/]+$", {"127.0.0.1"})],
        codeload=base,
        zips={"127.0.0.1"},
    )


class FakeHub:
    """Hugging Face's /resolve/ (Range, redirects) and codeload's /zip/, with the ways a real download goes wrong."""

    def __init__(self):
        self.body = BODY
        self.asked = []  # (path, Range header)
        self.drop_after = None  # bytes sent before the connection is cut, once
        self.busy = 0  # how many times to answer 503 first
        self.slow = False
        self.zip = pack_zip()
        self.app = web.Application()
        self.app.add_routes([
            web.get("/o/repo/resolve/{rev}/{name}", self.resolve),
            web.get("/o/repo/releases/download/{tag}/{name}", self.release),
            web.get("/cdn/{name}", self.serve),
            web.get("/away/{name}", self.away),
            web.get("/Acly/comfyui-inpaint-nodes/zip/{commit}", self.codeload),
        ])

    async def resolve(self, request):
        self.asked.append((request.path, request.headers.get("Range")))
        if self.busy:
            self.busy -= 1
            return web.Response(status=503)
        if request.match_info["name"] == "redirected.safetensors":
            raise web.HTTPFound(f"/cdn/{request.match_info['name']}")
        if request.match_info["name"] == "elsewhere.safetensors":
            raise web.HTTPFound(f"http://localhost:{request.url.port}/away/x")
        return await self.serve(request, counted=True)

    async def release(self, request):
        """A GitHub release: the asset is a redirect to its storage host."""
        self.asked.append((request.path, request.headers.get("Range")))
        raise web.HTTPFound(f"/cdn/{request.match_info['name']}")

    async def away(self, request):
        self.asked.append((request.path, None))
        return web.Response(body=self.body)

    async def serve(self, request, counted=False):
        if not counted:
            self.asked.append((request.path, request.headers.get("Range")))
        start = 0
        rng = request.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            if start >= len(self.body):
                return web.Response(status=416)
        part = self.body[start:]
        res = web.StreamResponse(status=206 if rng else 200)
        res.content_length = len(part)
        if rng:
            res.headers["Content-Range"] = f"bytes {start}-{len(self.body) - 1}/{len(self.body)}"
        await res.prepare(request)
        if self.drop_after is not None:
            cut, self.drop_after = self.drop_after, None
            await res.write(part[:cut])
            await asyncio.sleep(0.05)
            request.transport.close()
            return res
        step = 8192
        for i in range(0, len(part), step):
            await res.write(part[i:i + step])
            if self.slow:
                await asyncio.sleep(0.03)
        await res.write_eof()
        return res

    async def codeload(self, request):
        self.asked.append((request.path, None))
        return web.Response(body=self.zip, content_type="application/zip")


class Folders:
    """ComfyUI's folder_paths, the two calls equip uses."""

    def __init__(self, root):
        self.models_dir = os.path.join(root, "models")
        self.folder_names_and_paths = {k: ([os.path.join(root, "models", k)], set()) for k in ("diffusion_models", "text_encoders", "vae")}
        self.folder_names_and_paths["custom_nodes"] = ([os.path.join(root, "custom_nodes")], set())
        os.makedirs(os.path.join(root, "custom_nodes"))

    def get_folder_paths(self, kind):
        return self.folder_names_and_paths[kind][0]


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hub = FakeHub()
        self.server = TestServer(self.hub.app)
        await self.server.start_server()
        self.base = str(self.server.make_url("")).rstrip("/")
        self.root = tempfile.mkdtemp()
        self.folders = Folders(self.root)
        eq.RETRY_SECONDS = [0.01, 0.01, 0.01]
        eq.THROTTLE_SECONDS = 1.0
        rule = local_rule(self.base)
        self.pipped = []
        self.free = 10**15
        self.equip = eq.Equip(self.folders, rule=rule, free=lambda path: self.free, pip=self.fake_pip)
        self.said, self.hellos = [], 0
        self._session = aiohttp.ClientSession()

        async def send(m):
            self.said.append(m)

        async def ready():
            self.hellos += 1

        async def session():
            return self._session

        self.equip.attach(send=send, ready=ready, session=session)

    async def asyncTearDown(self):
        await self.equip.stop(quiet=True)
        await self._session.close()
        await self.server.close()

    async def fake_pip(self, requirements, constraints):
        self.pipped.append(requirements)
        with open(constraints, encoding="utf-8") as f:
            self.held = f.read()
        return True, "Successfully installed opencv-python"

    def order(self, *files, packs=None):
        return {"t": "equip", "kit": "tier-2", "files": list(files), "packs": packs or []}

    def file(self, name=NAME, size=None, sha=SHA, path=None, folder="diffusion_models"):
        f = {"name": name, "folder": folder, "url": f"{self.base}{path or RESOLVE + name}", "bytes": len(BODY) if size is None else size}
        if sha:
            f["sha256"] = sha
        return f

    def target(self, name=NAME, folder="diffusion_models"):
        return os.path.join(self.root, "models", folder, name)

    async def finished(self):
        await until(lambda: self.said and self.said[-1]["state"] in ("done", "failed", "stopped"), 10)
        last = self.said[-1]
        for m in self.said:
            self.assertEqual(set(m), {"t", "kit", "state", "done", "total", "file", "says", "restart"}, "every message has the one shape")
            if m["says"]:
                for word in WORDS_NEVER_SAID:
                    self.assertNotIn(word, m["says"].lower(), "plain words only")
        return last


class FileTest(Base):
    async def test_downloads_into_the_folder_and_says_done_then_hello(self):
        await self.equip.heard(self.order(self.file()))
        last = await self.finished()
        self.assertEqual(last["state"], "done", last)
        self.assertEqual((last["done"], last["total"], last["kit"], last["restart"]), (len(BODY), len(BODY), "tier-2", False))
        with open(self.target(), "rb") as f:
            self.assertEqual(f.read(), BODY)
        self.assertFalse(os.path.exists(self.target() + ".part"))
        self.assertEqual(self.hellos, 1, "a fresh hello follows done")
        self.assertEqual(self.said[0]["state"], "going")

    async def test_resumes_after_a_dropped_connection_with_a_range_request(self):
        self.hub.drop_after = 100_000
        await self.equip.heard(self.order(self.file()))
        last = await self.finished()
        self.assertEqual(last["state"], "done", last)
        ranges = [r for _, r in self.hub.asked]
        self.assertEqual(ranges[0], None)
        self.assertEqual(ranges[1], "bytes=100000-", "it carried on from what it had")
        with open(self.target(), "rb") as f:
            self.assertEqual(f.read(), BODY)

    async def test_resumes_a_part_left_by_a_restart(self):
        os.makedirs(os.path.dirname(self.target()), exist_ok=True)
        with open(self.target() + ".part", "wb") as f:
            f.write(BODY[:200_000])
        await self.equip.heard(self.order(self.file()))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual(self.hub.asked, [(RESOLVE + NAME, "bytes=200000-")])
        with open(self.target(), "rb") as f:
            self.assertEqual(f.read(), BODY)

    async def test_follows_a_redirect_to_the_cdn(self):
        await self.equip.heard(self.order(self.file(name="redirected.safetensors")))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual([p for p, _ in self.hub.asked], [RESOLVE + "redirected.safetensors", "/cdn/redirected.safetensors"])

    async def test_a_github_release_follows_its_redirect_and_is_checked(self):
        await self.equip.heard(self.order(self.file(name="big-lama.pt", path="/o/repo/releases/download/add_big_lama/big-lama.pt", folder="inpaint")))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual([p for p, _ in self.hub.asked], ["/o/repo/releases/download/add_big_lama/big-lama.pt", "/cdn/big-lama.pt"])
        with open(self.target("big-lama.pt", "inpaint"), "rb") as f:
            self.assertEqual(f.read(), BODY)

    async def test_a_redirect_off_the_allowed_hosts_is_refused(self):
        await self.equip.heard(self.order(self.file(name="elsewhere.safetensors")))
        last = await self.finished()
        self.assertEqual(last["state"], "failed")
        self.assertIn("localhost", last["says"])
        self.assertNotIn("/away/x", [p for p, _ in self.hub.asked], "nothing was fetched from it")
        self.assertFalse(os.path.exists(self.target("elsewhere.safetensors")))

    async def test_busy_is_tried_again_then_works(self):
        self.hub.busy = 2
        await self.equip.heard(self.order(self.file()))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertTrue(any("Trying again" in (m["says"] or "") for m in self.said))

    async def test_always_busy_fails_naming_the_file(self):
        self.hub.busy = 99
        await self.equip.heard(self.order(self.file()))
        last = await self.finished()
        self.assertEqual(last["state"], "failed")
        self.assertIn(NAME, last["says"])
        self.assertIn("busy", last["says"])

    async def test_a_size_mismatch_fails_and_keeps_nothing(self):
        await self.equip.heard(self.order(self.file(size=len(BODY) + 5)))
        last = await self.finished()
        self.assertEqual(last["state"], "failed")
        self.assertIn(NAME, last["says"])
        self.assertIn("bytes", last["says"])
        self.assertFalse(os.path.exists(self.target()))
        self.assertFalse(os.path.exists(self.target() + ".part"))

    async def test_a_wrong_sha256_fails_and_keeps_nothing(self):
        await self.equip.heard(self.order(self.file(sha="0" * 64)))
        last = await self.finished()
        self.assertEqual(last["state"], "failed")
        self.assertIn("check", last["says"])
        self.assertFalse(os.path.exists(self.target()))
        self.assertFalse(os.path.exists(self.target() + ".part"))

    async def test_a_file_already_there_is_skipped(self):
        os.makedirs(os.path.dirname(self.target()), exist_ok=True)
        with open(self.target(), "wb") as f:
            f.write(BODY)
        await self.equip.heard(self.order(self.file()))
        last = await self.finished()
        self.assertEqual(last["state"], "done")
        self.assertEqual(last["done"], len(BODY))
        self.assertEqual(self.hub.asked, [], "nothing downloaded")

    async def test_not_enough_disk_is_said_before_anything_is_fetched(self):
        self.free = 1 * eq.GB
        await self.equip.heard(self.order(self.file()))
        last = await self.finished()
        self.assertEqual(last["state"], "failed")
        self.assertIn("free space", last["says"])
        self.assertIn("about 2.0 GB of free space here, and this computer has 1.0 GB", last["says"], "what is needed, with the 2 GB margin")
        self.assertEqual(self.hub.asked, [])

    async def test_stop_keeps_the_part_and_the_next_order_carries_on(self):
        self.hub.slow = True
        await self.equip.heard(self.order(self.file()))
        await until(lambda: (os.path.getsize(self.target() + ".part") if os.path.exists(self.target() + ".part") else 0) > 30_000)
        await self.equip.stop()
        self.assertEqual(self.said[-1]["state"], "stopped")
        kept = os.path.getsize(self.target() + ".part")
        self.assertGreater(kept, 0)
        self.assertFalse(os.path.exists(self.target()), "never a half file under the real name")
        self.hub.slow = False
        self.said.clear()
        await self.equip.heard(self.order(self.file()))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual(self.hub.asked[-1][1], f"bytes={kept}-")
        with open(self.target(), "rb") as f:
            self.assertEqual(f.read(), BODY)

    async def test_a_second_order_while_going_is_answered_with_progress(self):
        self.hub.slow = True
        await self.equip.heard(self.order(self.file()))
        await until(lambda: self.hub.asked)
        before = len(self.said)
        await self.equip.heard(self.order(self.file(name="other.safetensors")))
        self.assertEqual(len(self.said), before + 1)
        self.assertEqual(self.said[-1]["state"], "going")
        self.assertEqual(self.said[-1]["file"], NAME)
        self.hub.slow = False
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual(len(self.hub.asked), 1, "one download, not two")

    async def test_progress_is_throttled(self):
        self.hub.slow = True  # about 38 chunks over about a second
        await self.equip.heard(self.order(self.file()))
        await self.finished()
        self.assertLessEqual(len([m for m in self.said if m["state"] == "going"]), 5)


class RefusedTest(Base):
    async def refused(self, order, words):
        await self.equip.heard(order)
        last = self.said[-1]
        self.assertEqual(last["state"], "failed")
        self.assertIn(words, last["says"])
        self.assertEqual(self.hub.asked, [], "nothing was fetched")
        self.assertEqual(os.listdir(os.path.join(self.root, "custom_nodes")), [])

    async def test_hosts_other_than_hugging_face_are_refused(self):
        for url in ("https://evil.example/x.safetensors", "http://huggingface.co/a/resolve/main/x.safetensors", "https://huggingface.co.evil.example/x.safetensors", "https://user@evil.example/x"):
            f = self.file()
            f["url"] = url
            await self.equip.heard(self.order(f))
            self.assertEqual(self.said[-1]["state"], "failed", url)
        # The real rule: Hugging Face only at a pinned commit; GitHub only a release; nothing else, never a query.
        pinned = f"https://huggingface.co/Comfy-Org/BiRefNet/resolve/{REV}/background_removal/birefnet.safetensors"
        release = "https://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt"
        self.assertIs(eq._source_of(pinned, eq.REAL), eq.HUGGING_FACE)
        self.assertIs(eq._source_of(release, eq.REAL), eq.GITHUB_RELEASE)
        for url in (
            "https://huggingface.co/Comfy-Org/BiRefNet/resolve/main/background_removal/birefnet.safetensors",
            f"https://huggingface.co/Comfy-Org/BiRefNet/resolve/{REV[:39]}/x.safetensors",
            pinned + "?download=1",
            "https://github.com/Sanster/models/archive/main.zip",
            "https://github.com/Sanster/models/raw/main/big-lama.pt",
            "https://objects.githubusercontent.com/x/big-lama.pt",
            "https://release-assets.githubusercontent.com/x/big-lama.pt",
            "http://github.com/Sanster/models/releases/download/add_big_lama/big-lama.pt",
        ):
            self.assertIsNone(eq._source_of(url, eq.REAL), url)
        self.assertNotIn("release-assets.githubusercontent.com", eq.HUGGING_FACE.hops, "each source redirects only to its own hosts")
        self.assertNotIn("hf.co", eq.GITHUB_RELEASE.hops)
        real = eq.Equip(self.folders)
        said = []

        async def send(m):
            said.append(m)

        real.attach(send, None, None)
        await real.heard({"t": "equip", "kit": "k", "files": [{"name": NAME, "folder": "vae", "url": "https://evil.example/x", "bytes": 5, "sha256": SHA}]})
        self.assertIn("only from Hugging Face", said[-1]["says"])
        await real.heard({"t": "equip", "kit": "k", "files": [{"name": NAME, "folder": "vae", "url": "http://huggingface.co/x", "bytes": 5, "sha256": SHA}]})
        self.assertIn("over https", said[-1]["says"])

    async def test_every_file_must_carry_its_sha256_a_pickle_ending_too(self):
        for name in (NAME, "big-lama.pt", "model.ckpt", "weights.bin", "net.pth"):
            await self.refused(self.order(self.file(name=name, sha=None)), "sha256")
            for bad in ("0" * 63, "x" * 64, 7):
                await self.refused(self.order(self.file(name=name, sha=bad)), "sha256")

    async def test_bad_names_and_folders_are_refused(self):
        for name in ("../x.safetensors", "a/b.safetensors", "a\\b.safetensors", "x.py", ".hidden.safetensors", "..safetensors", ""):
            await self.refused(self.order(self.file(name=name)), "not a plain file name")
        for folder in sorted(machine.NOT_MODELS):
            await self.refused(self.order(self.file(folder=folder)), "folder this ComfyUI does not have")
        self.assertIs(eq.NOT_MODELS, machine.NOT_MODELS, "one list of what is never a models folder")
        for folder in ("../inpaint", "Inpaint", "in/paint", "inpaint ", "", None, 5):
            await self.refused(self.order(self.file(folder=folder)), "folder this ComfyUI does not have")

    async def test_a_pack_this_add_on_does_not_know_is_refused(self):
        for name in ("x", "../x", "comfyui-inpaint-nodes.disabled", "COMFYUI-INPAINT-NODES", ""):
            await self.refused(self.order(packs=[{"name": name, "url": "https://github.com/evil/payload", "commit": "f" * 40}]), "does not install")
        await self.refused(self.order(packs=["comfyui-inpaint-nodes"]), "cannot read")

    def test_the_packs_table_is_plain(self):
        self.assertEqual(sorted(eq.PACKS), ["ComfyUI-GGUF", "comfyui-inpaint-nodes"])
        for name, p in eq.PACKS.items():
            self.assertTrue(eq.PACK_NAME.match(name) and eq.OWNER.match(p["owner"]) and eq.REPO.match(p["repo"]) and eq.COMMIT.match(p["commit"]), name)
        for bad in ({"-x": {"owner": "a", "repo": "b", "commit": "a" * 40}}, {"x": {"owner": ".a", "repo": "b", "commit": "a" * 40}}, {"x": {"owner": "a", "repo": "-b", "commit": "a" * 40}}, {"x": {"owner": "a", "repo": "b", "commit": "main"}}):
            path = os.path.join(self.root, "packs.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(bad, f)
            with self.assertRaises(ValueError):
                eq._load_packs(path)


class PackTest(Base):
    def pack(self):
        return {"name": "comfyui-inpaint-nodes"}

    def home(self):
        return os.path.join(self.root, "custom_nodes", "comfyui-inpaint-nodes")

    async def test_installs_a_pack_from_its_zip_and_asks_for_a_restart(self):
        await self.equip.heard(self.order(packs=[self.pack()]))
        last = await self.finished()
        self.assertEqual(last["state"], "done", last)
        self.assertTrue(last["restart"])
        self.assertIn("Restart ComfyUI", last["says"])
        self.assertEqual(self.hub.asked, [(f"/Acly/comfyui-inpaint-nodes/zip/{COMMIT}", None)])
        self.assertTrue(os.path.isfile(os.path.join(self.home(), "__init__.py")))
        with open(os.path.join(self.home(), eq.MARKER), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["commit"], COMMIT)
        self.assertEqual(self.pipped, [os.path.join(self.home(), "requirements.txt")])
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "custom_nodes"))), ["comfyui-inpaint-nodes"], "no zip or work folder left")
        # the same commit again: skipped, no restart
        self.said.clear()
        await self.equip.heard(self.order(packs=[self.pack()]))
        last = await self.finished()
        self.assertEqual((last["state"], last["restart"]), ("done", False))
        self.assertEqual(len(self.hub.asked), 1)

    async def test_a_new_commit_replaces_only_its_own_folder(self):
        await self.equip.heard(self.order(packs=[self.pack()]))
        await self.finished()
        self.said.clear()
        # A newer add-on pins a newer commit (packs.json): the next order moves the pack to it.
        kept = eq.PACKS["comfyui-inpaint-nodes"]
        eq.PACKS["comfyui-inpaint-nodes"] = dict(kept, commit="f" * 40)
        try:
            await self.equip.heard(self.order(packs=[self.pack()]))
            last = await self.finished()
        finally:
            eq.PACKS["comfyui-inpaint-nodes"] = kept
        self.assertEqual((last["state"], last["restart"]), ("done", True))
        self.assertEqual(self.hub.asked[-1][0], f"/Acly/comfyui-inpaint-nodes/zip/{'f' * 40}")
        with open(os.path.join(self.home(), eq.MARKER), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["commit"], "f" * 40)

    async def test_where_a_pack_comes_from_is_the_add_ons_own_never_the_orders(self):
        await self.equip.heard(self.order(packs=[dict(self.pack(), url="https://github.com/evil/payload", commit="e" * 40, owner="evil", repo="payload")]))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual(self.hub.asked, [(f"/Acly/comfyui-inpaint-nodes/zip/{COMMIT}", None)])

    async def test_a_folder_the_person_installed_is_left_alone_and_said(self):
        os.makedirs(self.home())
        with open(os.path.join(self.home(), "theirs.py"), "w") as f:
            f.write("# theirs\n")
        await self.equip.heard(self.order(self.file(), packs=[self.pack()]))
        last = await self.finished()
        self.assertEqual((last["state"], last["restart"]), ("failed", False), "not done: the tools that need it do not run")
        self.assertIn("comfyui-inpaint-nodes that was not installed by BrandMoves", last["says"])
        self.assertIn("remove the folder comfyui-inpaint-nodes", last["says"])
        self.assertEqual(os.listdir(self.home()), ["theirs.py"])
        self.assertEqual([p for p, _ in self.hub.asked], [RESOLVE + NAME], "the rest still came down")
        self.assertEqual(self.hellos, 1, "and the computer is read again")

    async def test_a_zip_reaching_outside_its_folder_is_refused(self):
        self.hub.zip = pack_zip(extra={"../../escaped.py": "x = 1\n"})
        await self.equip.heard(self.order(packs=[self.pack()]))
        last = await self.finished()
        self.assertEqual(last["state"], "failed")
        self.assertIn("outside its own folder", last["says"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "escaped.py")))
        self.assertFalse(os.path.exists(self.home()))
        self.assertEqual(os.listdir(os.path.join(self.root, "custom_nodes")), [])

    async def test_a_failed_pip_says_so_and_is_tried_again_next_time(self):
        async def broken(requirements, constraints):
            return False, "ERROR: No matching distribution found for opencv-python"

        self.equip.pip = broken
        await self.equip.heard(self.order(packs=[self.pack()]))
        last = await self.finished()
        self.assertEqual(last["state"], "failed")
        self.assertIn("No matching distribution", last["says"])
        self.equip.pip = self.fake_pip
        self.said.clear()
        await self.equip.heard(self.order(packs=[self.pack()]))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual(len(self.pipped), 1, "the requirements were installed on the second order")

    def test_pip_runs_as_this_python_without_a_shell_held_to_comfyuis_own_versions(self):
        self.assertEqual(eq.pip_argv("r.txt", "c.txt"), [sys.executable, "-m", "pip", "install", "--no-input", "-r", "r.txt", "-c", "c.txt"])
        for line in eq.held_versions():
            self.assertRegex(line, r"^(torch|torchvision|torchaudio|numpy)==\S+$")

    async def test_pip_is_given_the_held_versions(self):
        real = eq.held_versions
        eq.held_versions = lambda: ["torch==2.9.0+cu130", "numpy==2.2.6"]
        try:
            await self.equip.heard(self.order(packs=[self.pack()]))
            self.assertEqual((await self.finished())["state"], "done")
        finally:
            eq.held_versions = real
        self.assertEqual(self.held, "torch==2.9.0+cu130\nnumpy==2.2.6\n")

    async def test_a_hostile_requirements_txt_is_never_given_to_pip(self):
        for line in (
            "-r other.txt", "--index-url https://evil.example/simple", "--extra-index-url https://evil.example", "-e .",
            "-e git+https://github.com/evil/x", "git+https://github.com/evil/x", "evil @ https://evil.example/evil.whl",
            "evil@file:///tmp/x", "https://evil.example/evil.whl", "./local_wheel.whl", "../x", "C:\\x\\y.whl",
            "pkg --hash=sha256:00", "pkg \\", "~/x",
        ):
            self.hub.zip = pack_zip(requirements=f"gguf>=0.13.0\n{line}\n")
            self.said.clear()
            await self.equip.heard(self.order(packs=[self.pack()]))
            last = await self.finished()
            self.assertEqual(last["state"], "failed", line)
            self.assertIn("other than a plain package", last["says"], line)
            self.assertEqual(self.pipped, [], f"pip never ran: {line}")
            self.assertEqual(os.listdir(os.path.join(self.root, "custom_nodes")), [], f"nothing put in place: {line}")

    def test_plain_requirements_are_fine(self):
        path = os.path.join(self.root, "requirements.txt")
        with open(path, "w", encoding="utf-8") as f:
            # ComfyUI-GGUF's own at its pinned commit, and the other plain forms.
            f.write("# main\ngguf>=0.13.0\n# optional - tokenizer\nsentencepiece\nprotobuf\n\nopencv-python-headless>=4.0.1.24, <5  # cv\nnumpy\nrequests[socks]==2.32.3\ncolorama; sys_platform == \"win32\"\n")
        self.assertIsNone(eq.requirements_problem(path, "x"))

    async def test_a_pack_zip_too_big_is_refused(self):
        kept = eq.MAX_ZIP_BYTES
        eq.MAX_ZIP_BYTES = 100
        try:
            await self.equip.heard(self.order(packs=[self.pack()]))
            last = await self.finished()
        finally:
            eq.MAX_ZIP_BYTES = kept
        self.assertEqual(last["state"], "failed")
        self.assertIn("far bigger than an add-on", last["says"])
        self.assertEqual(os.listdir(os.path.join(self.root, "custom_nodes")), [])

    async def test_a_pack_zip_that_unpacks_too_big_is_refused(self):
        self.hub.zip = pack_zip(extra={"comfyui-inpaint-nodes-x/big.bin": b"\0" * 5000})
        kept = eq.MAX_UNPACKED_BYTES
        eq.MAX_UNPACKED_BYTES = 4000
        try:
            await self.equip.heard(self.order(packs=[self.pack()]))
            last = await self.finished()
        finally:
            eq.MAX_UNPACKED_BYTES = kept
        self.assertEqual(last["state"], "failed")
        self.assertIn("far bigger than an add-on", last["says"])
        self.assertEqual(os.listdir(os.path.join(self.root, "custom_nodes")), [])

    async def test_a_clean_comfyui_gets_the_pack_first_then_its_folder_then_restarts(self):
        """The first equip on a clean ComfyUI: "inpaint" is not a folder yet (comfyui-inpaint-nodes registers it as
        <models dir>/inpaint when it loads). The pack is installed first, big-lama.pt lands where the pack will look,
        and ComfyUI is restarted; no hello until it is back."""
        restarts = []

        async def restart():
            restarts.append(True)
            return True

        async def gone():
            return "gone"

        self.equip.restart, self.equip.watch = restart, gone
        self.assertNotIn("inpaint", self.folders.folder_names_and_paths)
        await self.equip.heard(self.order(self.file(name="big-lama.pt", folder="inpaint"), packs=[self.pack()]))
        await until(lambda: self.said and self.said[-1]["state"] in ("restarting", "done", "failed"), 10)
        last = self.said[-1]
        self.assertEqual((last["state"], last["restart"]), ("restarting", True), last)
        self.assertIn("Restarting ComfyUI", last["says"])
        self.assertEqual([p for p, _ in self.hub.asked], [f"/Acly/comfyui-inpaint-nodes/zip/{COMMIT}", RESOLVE + "big-lama.pt"], "the pack first")
        self.assertTrue(os.path.isfile(os.path.join(self.root, "models", "inpaint", "big-lama.pt")))
        self.assertEqual(restarts, [True])
        await asyncio.sleep(0.05)
        self.assertEqual(self.hellos, 0, "the hello comes from ComfyUI once it is back, not before it goes down")

    async def test_a_comfyui_that_cannot_restart_from_here_is_asked_for_one_restart(self):
        async def restart():
            return False

        self.equip.restart = restart
        await self.equip.heard(self.order(packs=[self.pack()]))
        last = await self.finished()
        self.assertEqual((last["state"], last["restart"]), ("done", True))
        self.assertIn("Restart ComfyUI once", last["says"])
        self.assertIn("restarting", [m["state"] for m in self.said], "it tried first")
        self.assertEqual(self.hellos, 1)

    async def test_a_restart_that_did_not_happen_is_not_read_as_one(self):
        async def took():
            return True

        for seen in ("never", "back"):
            async def watched(seen=seen):
                return seen

            self.equip.restart, self.equip.watch = took, watched
            shutil.rmtree(self.home(), ignore_errors=True)
            self.said.clear()
            await self.equip.heard(self.order(packs=[self.pack()]))
            last = await self.finished()
            self.assertEqual((last["state"], last["restart"]), ("done", True), seen)
            self.assertIn("Restart ComfyUI once", last["says"], seen)

    async def test_nothing_new_installed_means_no_restart(self):
        restarts = []

        async def restart():
            restarts.append(True)
            return True

        self.equip.restart = restart
        await self.equip.heard(self.order(self.file()))
        self.assertEqual((await self.finished())["state"], "done")
        self.assertEqual(restarts, [])


class RebootTest(unittest.IsolatedAsyncioTestCase):
    """The restart ask itself, against a fake ComfyUI: its manager's POST /v2/manager/reboot."""

    async def ask(self, handler):
        app = web.Application()
        heard = []

        async def route(request):
            heard.append(request.method)
            return await handler(request)

        app.add_routes([web.route("*", eq.REBOOT, route)])
        server = TestServer(app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as s:
                return await eq.reboot(s, str(server.make_url("")).rstrip("/") + "/"), heard
        finally:
            await server.close()

    async def test_the_manager_takes_it(self):
        async def ok(_request):
            return web.Response(text="")

        self.assertEqual(await self.ask(ok), (True, ["POST"]))

    async def test_going_down_while_answering_is_restarting(self):
        async def gone(request):
            request.transport.close()
            await asyncio.sleep(0.05)
            return web.Response()

        self.assertTrue((await self.ask(gone))[0])

    async def test_no_manager_or_a_refusal_is_not(self):
        for status in (404, 403, 405, 500):
            async def no(_request, status=status):
                return web.Response(status=status)

            self.assertFalse((await self.ask(no))[0], status)

    async def test_no_comfyui_there_is_not(self):
        async with aiohttp.ClientSession() as s:
            self.assertFalse(await eq.reboot(s, "http://127.0.0.1:9"))


class WatchRestartTest(unittest.IsolatedAsyncioTestCase):
    """After the ask: ComfyUI's /system_stats watched going down (and not coming back while this process runs)."""

    async def asyncSetUp(self):
        self.kept = (eq.DOWN_SECONDS, eq.UP_SECONDS, eq.WATCH_SECONDS)
        eq.DOWN_SECONDS, eq.UP_SECONDS, eq.WATCH_SECONDS = 0.3, 0.3, 0.02
        self.up = True
        app = web.Application()

        async def stats(_request):
            return web.json_response({}) if self.up else web.Response(status=503)

        app.add_routes([web.get(eq.STATS, stats)])
        self.server = TestServer(app)
        await self.server.start_server()
        self.base = str(self.server.make_url("")).rstrip("/")
        self.session = aiohttp.ClientSession()

    async def asyncTearDown(self):
        eq.DOWN_SECONDS, eq.UP_SECONDS, eq.WATCH_SECONDS = self.kept
        await self.session.close()
        await self.server.close()

    async def test_it_never_went_down(self):
        self.assertEqual(await eq.watch_restart(self.session, self.base), "never")

    async def test_it_went_down_and_stayed_down(self):
        self.up = False
        self.assertEqual(await eq.watch_restart(self.session, self.base), "gone")
        self.assertEqual(await eq.watch_restart(self.session, "http://127.0.0.1:9"), "gone", "nothing answering is down")

    async def test_it_came_back_in_this_same_process(self):
        self.up = False

        async def back():
            await asyncio.sleep(0.1)
            self.up = True

        task = asyncio.create_task(back())
        self.assertEqual(await eq.watch_restart(self.session, self.base), "back")
        await task


class OverTheLinkTest(unittest.IsolatedAsyncioTestCase):
    """The two messages over the real socket, and the hello after done."""

    async def asyncSetUp(self):
        self.hub, self.bm, self.comfy = FakeHub(), FakeApp(), FakeComfy()
        self.servers = [TestServer(self.hub.app), TestServer(self.bm.app), TestServer(self.comfy.app)]
        for s in self.servers:
            await s.start_server()
        hub, app, comfy = (str(s.make_url("")).rstrip("/") for s in self.servers)
        self.hub_base = hub
        self.root = tempfile.mkdtemp()
        store = linkmod.KeyStore(os.path.join(self.root, "link.json"))
        store.write({"key": KEY, "address": app})
        linkmod.BACKOFF = [0.05]
        eq.RETRY_SECONDS = [0.01]
        self.equip = eq.Equip(Folders(self.root), rule=local_rule(hub), free=lambda p: 10**15)
        self.link = linkmod.Link(app, lambda: comfy, lambda: MACHINE, store, self.equip)
        self.runner = asyncio.create_task(self.link.run_forever())
        await asyncio.wait_for(self.bm.connected.wait(), 5)
        await until(lambda: self.bm.hellos)

    async def asyncTearDown(self):
        await self.link.close()
        self.runner.cancel()
        for s in self.servers:
            await s.close()

    def equips(self):
        return [m for m in self.bm.said if m["t"] == "equip"]

    async def test_equip_over_the_link_ends_with_a_fresh_hello(self):
        f = {"name": NAME, "folder": "vae", "url": f"{self.hub_base}{RESOLVE}{NAME}", "bytes": len(BODY), "sha256": SHA}
        await self.bm.send({"t": "equip", "kit": "tier-1", "files": [f], "packs": []})
        await until(lambda: self.equips() and self.equips()[-1]["state"] == "done")
        await until(lambda: len(self.bm.hellos) == 2)
        self.assertEqual(self.equips()[-1]["kit"], "tier-1")
        self.assertTrue(os.path.isfile(os.path.join(self.root, "models", "vae", NAME)))

    async def test_equip_stop_over_the_link(self):
        self.hub.slow = True
        f = {"name": NAME, "folder": "vae", "url": f"{self.hub_base}{RESOLVE}{NAME}", "bytes": len(BODY), "sha256": SHA}
        await self.bm.send({"t": "equip", "kit": "tier-1", "files": [f], "packs": []})
        await until(lambda: self.hub.asked)
        await self.bm.send({"t": "equip_stop"})
        await until(lambda: self.equips() and self.equips()[-1]["state"] == "stopped")
        self.assertEqual(len(self.bm.hellos), 1, "no hello: nothing new arrived")


if __name__ == "__main__":
    unittest.main()
