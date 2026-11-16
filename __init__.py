"""BrandMoves for ComfyUI: make BrandMoves' pictures on this computer, for free.

ComfyUI loads this folder as an add-on. It adds no nodes to the canvas. It adds:
  - a BrandMoves box (web/brandmoves.js) that asks once for the code BrandMoves shows in
    Settings, Connections, and then says whether this computer is connected;
  - two small addresses on this ComfyUI, for that box: GET /brandmoves/status and
    POST /brandmoves/pair;
  - the link (link.py): one outbound socket to BrandMoves, on its own thread, which runs
    the jobs BrandMoves sends on this ComfyUI and sends the pictures back;
  - equip (equip.py): over that same link, downloads the free image tools BrandMoves names for
    this computer (from Hugging Face, and pinned add-ons from GitHub) into ComfyUI's own folders.
"""

import asyncio
import logging
import os
import threading

from aiohttp import web

from .equip import Equip
from .link import DEFAULT_ADDRESS, KeyStore, Link
from .machine import report

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "./web"

log = logging.getLogger("brandmoves")


def _comfy_dir():
    import folder_paths

    return os.path.dirname(os.path.abspath(folder_paths.__file__))


def _comfy_address():
    """This ComfyUI's own loopback address, asked when a job arrives (its port is only known once it has started:
    8188, 8000 on a migrated install, or the next free one)."""
    from server import PromptServer

    port = getattr(PromptServer.instance, "port", None)
    if not port:
        from comfy.cli_args import args

        port = args.port
    return f"http://127.0.0.1:{port}"


def _machine():
    import folder_paths
    import nodes

    return report(folder_paths, _comfy_dir(), nodes.NODE_CLASS_MAPPINGS)


def _store():
    import folder_paths

    return KeyStore(os.path.join(folder_paths.get_user_directory(), "brandmoves", "link.json"))


class _Running:
    """The link, on its own thread and event loop: ComfyUI's own loop is never held up by it."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.link = None
        self.ready = threading.Event()
        threading.Thread(target=self._run, name="brandmoves-link", daemon=True).start()
        self.ready.wait(10)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        # BRANDMOVES_ADDRESS: a developer's machine pointed at BrandMoves' staging copy. Never set for a person.
        import folder_paths

        self.link = Link(os.environ.get("BRANDMOVES_ADDRESS") or DEFAULT_ADDRESS, _comfy_address, _machine, _store(), Equip(folder_paths))
        self.ready.set()
        self.loop.run_until_complete(self.link.run_forever())

    def call(self, coro):
        return asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, self.loop))


def _routes(running):
    from server import PromptServer

    routes = PromptServer.instance.routes

    @routes.get("/brandmoves/status")
    async def status(_request):
        return web.json_response(running.link.status())

    @routes.post("/brandmoves/pair")
    async def pair(request):
        # Only the code: where BrandMoves is never comes from the page (anything able to reach this ComfyUI could
        # otherwise point the link at another server, which would then send this computer work to run).
        try:
            body = await request.json()
        except ValueError:
            body = {}
        code = str(body.get("code", ""))[:40] if isinstance(body, dict) else ""
        return web.json_response(await running.call(running.link.pair(code)))


try:
    _running = _Running()
    _routes(_running)
except ImportError as e:  # loaded outside ComfyUI (a test): only the pieces are used
    log.info("BrandMoves: not inside ComfyUI (%s); the link is not started", e)
