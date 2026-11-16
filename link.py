"""The BrandMoves link: one outbound socket from this computer to BrandMoves.

ComfyUI on a person's own computer has no sign-in, moves its port, and refuses a call
from another website. So BrandMoves never calls it: this add-on calls BrandMoves, once,
and keeps that one socket open. Through it BrandMoves sends a job; the add-on runs it on
this ComfyUI (its own loopback address, the classic /prompt API), and sends each picture
back over HTTPS. Nothing here evaluates or executes code it is sent: a job is a ComfyUI
workflow, handed to ComfyUI's own /prompt, which validates it like any other.

Pure aiohttp, no ComfyUI import, so it is tested against a fake ComfyUI and a fake app
(tests/test_link.py). ComfyUI's own pieces (its address, the machine) are handed in.
"""

import asyncio
import json
import logging
import os
import uuid

import aiohttp

ADDON_VERSION = "0.1.1"
DEFAULT_ADDRESS = "https://app.brandmoves.ai"
PING_SECONDS = 30
POLL_SECONDS = 1.0
BACKOFF = [1, 2, 5, 10, 30]

log = logging.getLogger("brandmoves")


class Says:
    """What the add-on tells the person, in plain words (shown in ComfyUI's BrandMoves box)."""

    NOT_PAIRED = "Type the code BrandMoves shows you in Settings, Connections."
    CONNECTING = "Reaching BrandMoves..."
    CONNECTED = "Connected to BrandMoves. You can close this: BrandMoves takes it from here."
    RETRYING = "BrandMoves cannot be reached right now. Trying again by itself."
    ENDED = "This computer was disconnected from BrandMoves. Type a new code to connect it again."


class KeyStore:
    """Where the add-on keeps its own key and the address it pairs with: one small file in
    ComfyUI's user folder. The key is this computer's alone; BrandMoves keeps only its hash."""

    def __init__(self, path):
        self.path = path

    def read(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def write(self, data):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self.path)

    def forget(self):
        data = self.read()
        data.pop("key", None)
        self.write(data)


def ws_address(address):
    if address.startswith("https://"):
        return "wss://" + address[len("https://"):]
    if address.startswith("http://"):
        return "ws://" + address[len("http://"):]
    return address


def assets_in(workflow):
    """Every input that names a picture BrandMoves holds ({"__type": "core/ASSET", ...})."""
    found = []
    for node_id, node in (workflow or {}).items():
        inputs = node.get("inputs", {}) if isinstance(node, dict) else {}
        for name, value in inputs.items():
            if isinstance(value, dict) and value.get("__type") == "core/ASSET":
                info = value.get("info") or {}
                if isinstance(info.get("id"), str):
                    found.append((node_id, name, info["id"], info.get("file_path") or "picture.png"))
    return found


def first_error(body):
    """ComfyUI's refusal of a workflow, as one plain sentence."""
    if not isinstance(body, dict):
        return "ComfyUI could not run it."
    err = body.get("error") or {}
    message = err.get("message") if isinstance(err, dict) else str(err)
    for node in (body.get("node_errors") or {}).values():
        for e in node.get("errors", []) if isinstance(node, dict) else []:
            details = e.get("details") or e.get("message")
            if details:
                return f"ComfyUI could not run it: {details}"
    return f"ComfyUI could not run it: {message}" if message else "ComfyUI could not run it."


class Link:
    """The one socket, its pairing, and the jobs it runs.

    address   BrandMoves' address: app.brandmoves.ai, or BRANDMOVES_ADDRESS on a developer's machine (staging)
    comfy     a function answering this ComfyUI's loopback base URL ("http://127.0.0.1:8188")
    machine   a function answering what this computer is (machine.py report)
    store     the KeyStore
    equip     the Equip (equip.py) that downloads the free image tools BrandMoves names, or None outside ComfyUI
    """

    def __init__(self, address, comfy, machine, store, equip=None):
        self.address = (address or DEFAULT_ADDRESS).rstrip("/")
        self.comfy = comfy
        self.machine = machine
        self.store = store
        kept = store.read()
        # A key belongs to the address it was paired with: one paired elsewhere is not used here (it would be refused).
        self.key = kept.get("key") if kept.get("address", self.address) == self.address else None
        self.state = "connecting" if self.key else "not-paired"
        self.says = Says.CONNECTING if self.key else Says.NOT_PAIRED
        self.jobs = {}
        self._paired = asyncio.Event()
        self._ws = None
        self._stop = False
        self._session = None
        self.equip = equip
        if equip is not None:
            equip.attach(send=self._send, ready=self._hello, session=self.session, comfy=self.comfy)

    # ---- status, for the BrandMoves box in ComfyUI ----

    def status(self):
        return {"state": self.state, "says": self.says, "address": self.address, "addon": ADDON_VERSION}

    def _set(self, state, says):
        self.state = state
        self.says = says

    async def session(self):
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=15))
        return self._session

    # ---- pairing ----

    async def pair(self, code):
        """The code the person typed: claimed with BrandMoves for this computer's own key."""
        s = await self.session()
        try:
            async with s.post(f"{self.address}/computer/pair", json={"code": code, "machine": self.machine()}, timeout=aiohttp.ClientTimeout(total=30)) as res:
                body = await res.json(content_type=None)
                if res.status != 200 or not isinstance(body, dict) or not body.get("key"):
                    says = body.get("says") if isinstance(body, dict) else None
                    return {"ok": False, "says": says or "BrandMoves did not take that code. Check it and try again."}
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return {"ok": False, "says": "BrandMoves cannot be reached from this computer. Check the internet connection, then try again."}
        self.key = body["key"]
        self.store.write({"key": self.key, "address": self.address})
        self._set("connecting", Says.CONNECTING)
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        self._paired.set()
        return {"ok": True, "says": Says.CONNECTING}

    # ---- the socket ----

    async def run_forever(self):
        tries = 0
        while not self._stop:
            if not self.key:
                if self.state != "not-paired":  # an ended link keeps saying why it asks again
                    self._set("not-paired", Says.NOT_PAIRED)
                self._paired.clear()
                await self._paired.wait()
                continue
            try:
                await self._connect_once()
                tries = 0
            except _Ended:
                self.key = None
                self.store.forget()
                self._set("not-paired", Says.ENDED)
                continue
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                log.info("BrandMoves: link dropped (%s)", e)
            if self._stop:
                break
            self._set("offline", Says.RETRYING)
            await asyncio.sleep(BACKOFF[min(tries, len(BACKOFF) - 1)])
            tries += 1

    async def _connect_once(self):
        s = await self.session()
        try:
            ws = await s.ws_connect(f"{ws_address(self.address)}/computer/link", headers={"Authorization": f"Bearer {self.key}"}, autoping=True, heartbeat=None)
        except aiohttp.WSServerHandshakeError as e:
            if e.status == 401:
                raise _Ended() from e
            raise
        self._ws = ws
        self._set("connected", Says.CONNECTED)
        await self._hello()
        pinger = asyncio.create_task(self._ping(ws))
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._heard(msg.data)
                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
        finally:
            pinger.cancel()
            self._ws = None
        if ws.close_code == 4002:
            raise _Ended()

    async def _ping(self, ws):
        # Cloudflare answers "pong" itself, without waking BrandMoves: the link stays alive for free.
        while not ws.closed:
            await asyncio.sleep(PING_SECONDS)
            try:
                await ws.send_str("ping")
            except (aiohttp.ClientError, ConnectionResetError, RuntimeError):
                return

    async def _hello(self):
        await self._send({"t": "hello", "machine": self.machine(), "addon": ADDON_VERSION})

    async def _send(self, message):
        ws = self._ws
        if ws is not None and not ws.closed:
            await ws.send_str(json.dumps(message))

    async def _heard(self, text):
        if text == "pong":
            return
        try:
            m = json.loads(text)
        except ValueError:
            return
        if not isinstance(m, dict):
            return
        if m.get("t") == "run" and isinstance(m.get("job"), str) and isinstance(m.get("workflow"), dict):
            self.jobs[m["job"]] = {"task": asyncio.create_task(self.run_job(m["job"], m["workflow"])), "prompt": None}
        elif m.get("t") == "cancel" and isinstance(m.get("job"), str):
            await self.cancel_job(m["job"])
        elif m.get("t") == "look":
            await self._hello()
        elif m.get("t") == "equip":
            if self.equip is None:
                kit = m.get("kit") if isinstance(m.get("kit"), str) else None
                says = "This ComfyUI cannot take downloads from BrandMoves."
                await self._send({"t": "equip", "kit": kit, "state": "failed", "done": 0, "total": 0, "file": None, "says": says, "restart": False})
            else:
                await self.equip.heard(m)
        elif m.get("t") == "equip_stop" and self.equip is not None:
            await self.equip.stop()

    # ---- a job, on this ComfyUI ----

    async def _say_job(self, job, status, **more):
        await self._send({"t": "job", "job": job, "status": status, **more})

    async def run_job(self, job, workflow):
        s = await self.session()
        base = self.comfy()
        try:
            for node_id, name, asset, filename in assets_in(workflow):
                workflow[node_id]["inputs"][name] = await self._picture_here(s, base, asset, filename)
            body = {"prompt": workflow, "client_id": "brandmoves", "extra_data": {}}
            async with s.post(f"{base}/prompt", json=body, timeout=aiohttp.ClientTimeout(total=60)) as res:
                answer = await res.json(content_type=None)
                if res.status != 200 or not isinstance(answer, dict) or "prompt_id" not in answer:
                    return await self._say_job(job, "failed", error={"code": "workflow", "message": first_error(answer)})
            prompt = answer["prompt_id"]
            if job in self.jobs:
                self.jobs[job]["prompt"] = prompt
            await self._say_job(job, "queued")
            await self._watch(s, base, job, prompt)
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            await self._say_job(job, "failed", error={"code": "comfy", "message": "ComfyUI stopped answering on this computer. Open it again and try once more."})
        finally:
            self.jobs.pop(job, None)

    async def _picture_here(self, s, base, asset, filename):
        """A picture BrandMoves holds, fetched and handed to this ComfyUI as an input file. Answers its name there."""
        async with s.get(f"{self.address}/computer/in", params={"id": asset}, headers={"Authorization": f"Bearer {self.key}"}) as res:
            res.raise_for_status()
            data = await res.read()
        form = aiohttp.FormData()
        form.add_field("image", data, filename=f"brandmoves-{uuid.uuid4().hex[:8]}-{os.path.basename(filename)}")
        form.add_field("overwrite", "true")
        async with s.post(f"{base}/upload/image", data=form) as res:
            res.raise_for_status()
            up = await res.json(content_type=None)
        name = up.get("name", "")
        return f"{up['subfolder']}/{name}" if up.get("subfolder") else name

    async def _watch(self, s, base, job, prompt):
        said = None
        while True:
            async with s.get(f"{base}/history/{prompt}") as res:
                history = await res.json(content_type=None) if res.status == 200 else {}
            entry = history.get(prompt) if isinstance(history, dict) else None
            if entry:
                return await self._finished(s, base, job, entry)
            async with s.get(f"{base}/queue") as res:
                queue = await res.json(content_type=None) if res.status == 200 else {}
            running = any(len(q) > 1 and q[1] == prompt for q in queue.get("queue_running", []))
            now = "running" if running else "queued"
            if now != said:
                said = now
                await self._say_job(job, now)
            await asyncio.sleep(POLL_SECONDS)

    async def _finished(self, s, base, job, entry):
        status = entry.get("status") or {}
        if status.get("status_str") == "error":
            message = "ComfyUI stopped with an error on this computer."
            for kind, data in status.get("messages", []):
                if kind == "execution_error" and isinstance(data, dict):
                    message = f"ComfyUI stopped: {data.get('exception_message', '').strip() or 'an error'}"
                if kind == "execution_interrupted":
                    return await self._say_job(job, "canceled")
            return await self._say_job(job, "failed", error={"code": "failed", "message": message, "node_id": None})
        sent = 0
        for node_output in (entry.get("outputs") or {}).values():
            for image in node_output.get("images", []) if isinstance(node_output, dict) else []:
                if image.get("type", "output") != "output":
                    continue
                params = {"filename": image["filename"], "subfolder": image.get("subfolder", ""), "type": "output"}
                async with s.get(f"{base}/view", params=params) as res:
                    res.raise_for_status()
                    data = await res.read()
                    kind = res.headers.get("Content-Type", "image/png")
                async with s.put(f"{self.address}/computer/out/{job}", params={"name": image["filename"]}, data=data, headers={"Authorization": f"Bearer {self.key}", "Content-Type": kind}) as res:
                    res.raise_for_status()
                sent += 1
        if not sent:
            return await self._say_job(job, "failed", error={"code": "empty", "message": "ComfyUI finished but made no picture."})
        await self._say_job(job, "succeeded", progress={"value": 1})

    async def cancel_job(self, job):
        held = self.jobs.get(job)
        if not held:
            return
        s = await self.session()
        base = self.comfy()
        if held.get("prompt"):
            try:
                async with s.post(f"{base}/queue", json={"delete": [held["prompt"]]}):
                    pass
                async with s.post(f"{base}/interrupt", json={"prompt_id": held["prompt"]}):
                    pass
            except aiohttp.ClientError as e:
                # ComfyUI did not take the stop: the job is still let go here, and said canceled to BrandMoves.
                log.info("BrandMoves: ComfyUI did not answer the stop (%s)", e)
        held["task"].cancel()
        self.jobs.pop(job, None)
        await self._say_job(job, "canceled")

    async def close(self):
        self._stop = True
        if self.equip is not None:
            await self.equip.stop(quiet=True)
        self._paired.set()
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()
        if self._session is not None:
            await self._session.close()


class _Ended(Exception):
    """BrandMoves no longer knows this computer's key: it was disconnected there."""
