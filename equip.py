"""Equip: get the free image tools BrandMoves names onto this computer, over the same link.

BrandMoves reads this computer into a tier and sends one order: `{"t": "equip", "kit", "files", "packs"}`. The add-on
installs each ComfyUI add-on (a "pack") FIRST, then fetches each file into the ComfyUI folder it belongs in, and says
how far it got about once a second: `{"t": "equip", "kit", "state", "done", "total", "file", "says", "restart"}`.
`{"t": "equip_stop"}` stops it; the next order carries on where it stopped.

A pack is only loaded when ComfyUI starts, and some packs bring their own models folder (comfyui-inpaint-nodes registers
"inpaint" as `os.path.join(folder_paths.models_dir, "inpaint")`, its __init__.py at the pinned commit). So a file for a
folder this ComfyUI does not know yet goes where such a pack registers it, `<models dir>/<folder>`, and only when the
folder is a plain lowercase word; and when a pack was installed, the add-on restarts ComfyUI itself at the end (the
manager's own `POST /v2/manager/reboot`), state "restarting", and watches `/system_stats` go down: a restart replaces
this process, and the new one's hello ends it. A ComfyUI that cannot be restarted from here, or does not go down, is
asked in plain words to be restarted once.

What makes it safe and sure, each one tested (tests/test_equip.py):
  - THE PACKS ARE THIS ADD-ON'S OWN (packs.json: a name, its GitHub owner/repo and the exact commit). BrandMoves names a
    pack only by name; a name not in that table is refused, so the server can never make this computer install code
    from anywhere else. Its zip comes from codeload.github.com, capped in size (download and unpacked), every entry
    inside its own folder. Its requirements.txt is read before pip sees it: only plain `name[extras] <version specs>
    ; markers` lines (never an option, a URL, a path, `@` or `git+`), and pip runs with a constraints file holding
    torch, torchvision, torchaudio and numpy at the versions ComfyUI runs, so neither the pack nor anything it pulls in
    can move them (pip refuses instead, and the pack is not used).
  - EVERY FILE CARRIES ITS SHA256, and is written under its real name only when its bytes match it. That matters: some
    endings (.pt, .pth, .ckpt, .bin) are pickles a loader may run, so only the exact bytes BrandMoves pinned are ever
    written. Files come only over https, from Hugging Face at a pinned commit (`/resolve/<40 hex>/`, redirects only to
    Hugging Face's own hosts) or a GitHub release (`/releases/download/`, redirects only to GitHub's asset hosts); a
    bare file name with a model file ending, into a model folder ComfyUI knows or a plain lowercase word under its
    models folder (never one in machine.py's NOT_MODELS); nothing else is fetched or written.
  - a file already there at its size is skipped; a download goes to `<name>.part`, carries on with a Range request
    after a drop or a restart, is checked for its size and sha256, then renamed in one step: a half file never sits
    under the real name;
  - free disk is checked first (what is still needed + 2 GB); one order at a time; a dropped connection is tried
    again a few times before it fails, and a failure says which file and why, in plain words.
Nothing is executed but pip, as `sys.executable -m pip install -r <requirements.txt> -c <constraints>`, never a shell.
"""

import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
import zipfile
from urllib.parse import urljoin, urlsplit

import aiohttp

if __package__:
    from .machine import MARKER, NOT_MODELS
else:  # the tests load the add-on's files as plain modules
    from machine import MARKER, NOT_MODELS

GB = 10**9
MARGIN = 2 * GB
CHUNK = 1 << 20
THROTTLE_SECONDS = 1.0
RETRY_SECONDS = [2, 5, 15, 30]
MAX_REDIRECTS = 10
REDIRECTS = (301, 302, 303, 307, 308)
# Model file endings. Some (.pt, .pth, .ckpt, .bin) are pickles a loader may run as code: that is why every file must
# carry its sha256 (read_order), so only the exact bytes BrandMoves pinned are ever written under these names.
FILE_ENDINGS = (".safetensors", ".sft", ".gguf", ".pth", ".pt", ".ckpt", ".bin", ".onnx")
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+\-]{0,199}$")
SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")
PACK_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,99}$")
OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-]{0,38}$")
REPO = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,99}$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")
# A models folder a pack registers when it loads ("inpaint"): a plain lowercase word, nothing that could be a path.
NEW_FOLDER = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
REBOOT = "/v2/manager/reboot"
STATS = "/system_stats"
# A restart, watched: ComfyUI must go down within DOWN_SECONDS of taking the ask (else it did not restart), and a
# ComfyUI that comes back while this process still runs did not restart either (a restart replaces this process).
DOWN_SECONDS = 60
UP_SECONDS = 180
WATCH_SECONDS = 1.0
# A pack's zip: at most this much downloaded, this much unpacked, this many entries (the packs are a few MB).
MAX_ZIP_BYTES = 100 * 10**6
MAX_UNPACKED_BYTES = 500 * 10**6
MAX_ZIP_ENTRIES = 20_000
# What pip may never move: the versions ComfyUI itself runs on.
HELD = ("torch", "torchvision", "torchaudio", "numpy")
# A requirements line pip is given: a name, its extras, version specifiers, and environment markers. Nothing else.
_VERSION = r"(?:===|==|!=|~=|<=|>=|<|>)\s*[A-Za-z0-9.*+!_\-]+"
REQUIREMENT = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._\-]*[A-Za-z0-9])?"
    r"(?:\s*\[[A-Za-z0-9._,\s\-]+\])?"
    rf"(?:\s*{_VERSION}(?:\s*,\s*{_VERSION})*)?"
    r"\s*(?:;[A-Za-z0-9._'\"\s<>=!~(),\-]*)?$"
)
TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=120)

log = logging.getLogger("brandmoves")


def _load_packs(path=os.path.join(os.path.dirname(os.path.abspath(__file__)), "packs.json")):
    """THE PACKS THIS ADD-ON INSTALLS, from its own packs.json: {name: {owner, repo, commit}}. The one authority (the
    app's kit, domain/workflows/local-kit.ts, is tested against it). An entry that is not plain is never loaded."""
    with open(path, "r", encoding="utf-8") as f:
        table = json.load(f)
    packs = {}
    for name, p in table.items():
        if not (PACK_NAME.match(name) and isinstance(p, dict) and OWNER.match(str(p.get("owner"))) and REPO.match(str(p.get("repo"))) and COMMIT.match(str(p.get("commit")))):
            raise ValueError(f"packs.json: {name!r} is not a plain pack")
        packs[name] = {"name": name, "owner": p["owner"], "repo": p["repo"], "commit": p["commit"]}
    return packs


PACKS = _load_packs()


class Source:
    """One place a file may come from: its host, the shape its path must have, and the hosts (and their sub-hosts) a
    redirect from it may go to."""

    def __init__(self, host, path, hops):
        self.host, self.path, self.hops = host, re.compile(path), set(hops) | {host}


class Rule:
    """Where the add-on may download from. `sources`: where a file's first url may point (a Source each); `codeload`:
    where a pack's zip comes from; `zips`: its hosts. Tests point these at a server on this machine; a person's add-on
    uses REAL, always."""

    def __init__(self, schemes, sources, codeload, zips):
        self.schemes, self.sources, self.codeload, self.zips = set(schemes), list(sources), codeload.rstrip("/"), set(zips)


# Hugging Face at a pinned commit; a GitHub release (LaMa's big-lama.pt is published as one: docs/concepts/local-tools.md).
HUGGING_FACE = Source("huggingface.co", r"^/[A-Za-z0-9][\w.\-]*/[A-Za-z0-9][\w.\-]*/resolve/[0-9a-f]{40}/[^?#]+$", {"huggingface.co", "hf.co"})
GITHUB_RELEASE = Source("github.com", r"^/[A-Za-z0-9][A-Za-z0-9\-]*/[A-Za-z0-9][\w.\-]*/releases/download/[^/?#]+/[^/?#]+$", {"objects.githubusercontent.com", "release-assets.githubusercontent.com"})
REAL = Rule(schemes={"https"}, sources=[HUGGING_FACE, GITHUB_RELEASE], codeload="https://codeload.github.com", zips={"codeload.github.com"})


def _host_in(host, hosts):
    return any(host == h or host.endswith("." + h) for h in hosts)


def gb(n):
    return f"{n / GB:.1f}"


class Refused(Exception):
    """An order that is not taken, before anything is fetched. Its words are the person's."""


class Failed(Exception):
    """A download that could not finish. Its words are the person's."""


class _Again(Exception):
    """A dropped or busy connection: tried again after a wait."""


def _says_file(name, why):
    return f"The download of {name} stopped: {why}"


# ---- the order, read and checked before anything is fetched ----


def read_order(m, folders, rule):
    """The equip message as (kit, files, packs), or Refused with the reason in plain words."""
    kit = m.get("kit")
    if not isinstance(kit, str) or not kit or len(kit) > 100:
        raise Refused("BrandMoves sent a download without saying which set it is. Try again from BrandMoves.")
    if folders is None:
        raise Refused("This ComfyUI's folders could not be read, so nothing can be downloaded into it.")
    known = set(getattr(folders, "folder_names_and_paths", {}) or {}) - NOT_MODELS
    files, packs = [], []
    for f in m.get("files") or []:
        if not isinstance(f, dict):
            raise Refused("BrandMoves sent a download this add-on cannot read.")
        name, folder, url, size, sha = f.get("name"), f.get("folder"), f.get("url"), f.get("bytes"), f.get("sha256")
        if not isinstance(name, str) or not NAME.match(name) or ".." in name or os.path.basename(name) != name or not name.lower().endswith(FILE_ENDINGS):
            raise Refused(f"BrandMoves asked for a file named {str(name)[:80]!r}, which is not a plain file name this add-on writes. Nothing was downloaded.")
        if not isinstance(folder, str) or folder in NOT_MODELS or (folder not in known and not NEW_FOLDER.match(folder)):
            raise Refused(f"BrandMoves asked to put {name} in a folder this ComfyUI does not have ({str(folder)[:40]}). Nothing was downloaded.")
        if not isinstance(url, str) or _source_of(url, rule) is None:
            raise Refused(f"BrandMoves asked for {name} from {_where(url)}. This add-on downloads only from Hugging Face at a fixed version, or a GitHub release, over https. Nothing was downloaded.")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise Refused(f"BrandMoves did not say how big {name} is, so it was not downloaded.")
        # Every file, whatever its ending: the bytes are checked before the file is ever under its real name.
        if not isinstance(sha, str) or not SHA256.match(sha):
            raise Refused(f"BrandMoves did not send the check for {name} (its sha256), so it was not downloaded.")
        place = _place(folders, folder, known)
        if not place:
            raise Refused(f"This ComfyUI has no place for {name}. Nothing was downloaded.")
        files.append({"name": name, "dir": place, "url": url, "bytes": size, "sha256": sha.lower()})
    for p in m.get("packs") or []:
        name = p.get("name") if isinstance(p, dict) else None
        if not isinstance(name, str):
            raise Refused("BrandMoves sent an add-on to install that this add-on cannot read.")
        # By name only: where it comes from and at which commit are this add-on's own (packs.json), never the order's.
        pinned = PACKS.get(name)
        if pinned is None:
            raise Refused(f"BrandMoves asked to install an add-on named {name[:80]!r}, which this add-on does not install. Nothing was installed. Update the BrandMoves add-on in ComfyUI's manager, then try again.")
        packs.append(dict(pinned))
    if not files and not packs:
        raise Refused("BrandMoves sent a download with nothing in it.")
    return kit, files, packs


def _place(folders, folder, known):
    """Where a file of this folder goes: the folder's first path where ComfyUI knows it, else `<models dir>/<folder>`,
    where the pack that uses it registers it when ComfyUI next starts."""
    if folder in known:
        paths = folders.get_folder_paths(folder)
        return paths[0] if paths else None
    models = getattr(folders, "models_dir", None)
    return os.path.join(models, folder) if isinstance(models, str) and models else None


async def reboot(session, comfy):
    """Ask this ComfyUI to restart itself through its manager (`POST /v2/manager/reboot`). Answers True when it took
    the ask: it said so, or it went down while answering (it is restarting). False where there is no such route or it
    refused: the person is then asked to restart it once."""
    try:
        res = await session.post(comfy.rstrip("/") + REBOOT, timeout=aiohttp.ClientTimeout(total=30))
    except aiohttp.ServerDisconnectedError:
        return True
    except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, ValueError) as e:
        log.info("BrandMoves: ComfyUI could not be restarted from here (%s)", e)
        return False
    res.release()
    if 200 <= res.status < 300:
        return True
    log.info("BrandMoves: ComfyUI's manager did not restart it (it answered %s)", res.status)
    return False


async def _up(session, comfy):
    try:
        res = await session.get(comfy.rstrip("/") + STATS, timeout=aiohttp.ClientTimeout(total=5))
    except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, ValueError):
        return False
    res.release()
    return res.status == 200


async def watch_restart(session, comfy):
    """After ComfyUI took the restart ask: "gone" when it went down and is not back (a real restart: this process goes
    with it, and the new one's hello ends it), "back" when it came back while this process still runs, "never" when it
    did not go down within DOWN_SECONDS. Only "gone" is a restart; the other two ask the person for one."""
    loop = asyncio.get_running_loop()
    until = loop.time() + DOWN_SECONDS
    while await _up(session, comfy):
        if loop.time() >= until:
            return "never"
        await asyncio.sleep(WATCH_SECONDS)
    until = loop.time() + UP_SECONDS
    while loop.time() < until:
        await asyncio.sleep(WATCH_SECONDS)
        if await _up(session, comfy):
            return "back"
    return "gone"


def _source_of(url, rule):
    """The Source a file's first url belongs to, or None: https, no user in it, a host and path shape the rule names."""
    try:
        u = urlsplit(url)
        host = (u.hostname or "").lower()
    except ValueError:
        return None
    if u.scheme not in rule.schemes or u.username or u.password or u.query or u.fragment:
        return None
    return next((s for s in rule.sources if host == s.host and s.path.match(u.path)), None)


def _where(url):
    try:
        return (urlsplit(url).hostname or "an address it cannot read") if isinstance(url, str) else "nowhere"
    except ValueError:
        return "an address it cannot read"


def _drive(path):
    try:
        return os.stat(path).st_dev
    except OSError:
        return path


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(4 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def unpack(zip_path, into):
    """A pack's zip, unpacked into `into`; answers the one folder it holds (codeload's `<repo>-<commit>/`).
    Every entry must land inside `into`: a zip that names a path outside it is refused, nothing written out of place;
    and one that would unpack to more than MAX_UNPACKED_BYTES or MAX_ZIP_ENTRIES is refused before anything is written
    (zipfile never reads an entry past the size it declares)."""
    root = os.path.realpath(into)
    os.makedirs(root, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        infos = z.infolist()
        if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
            raise Failed("The add-on's download is far bigger than an add-on, so it was not installed.")
        for info in infos:
            target = os.path.realpath(os.path.join(root, info.filename))
            try:
                inside = os.path.commonpath([root, target]) == root
            except ValueError:  # another drive
                inside = False
            if not inside:
                raise Failed("The add-on's download held a file outside its own folder, so it was not installed.")
        z.extractall(root)
    inside = [d for d in os.listdir(root) if not d.startswith("__MACOSX")]
    if len(inside) == 1 and os.path.isdir(os.path.join(root, inside[0])):
        return os.path.join(root, inside[0])
    return root


def requirements_problem(path, name):
    """Why a pack's requirements.txt is not given to pip, in plain words, or None. Only plain requirement lines
    (REQUIREMENT): never an option (`-r`, `-e`, `--index-url`…), a URL, a path, `name @ …` or `git+`; a comment or a
    blank line is fine."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        return f"The add-on {name} lists what it needs in a way this add-on cannot read, so it was not installed."
    for raw in lines:
        line = raw.split(" #", 1)[0].strip() if not raw.lstrip().startswith("#") else ""
        if not line:
            continue
        if line.startswith("-") or "://" in line or "@" in line or "git+" in line or "\\" in line or "/" in line or not REQUIREMENT.match(line):
            return f"The add-on {name} asks pip for something other than a plain package ({line[:80]!r}), so it was not installed."
    return None


def held_versions():
    """`name==version` for each package in HELD this Python has: what pip is held to (a constraints file)."""
    from importlib import metadata

    held = []
    for name in HELD:
        try:
            held.append(f"{name}=={metadata.version(name)}")
        except metadata.PackageNotFoundError:
            continue
    return held


def pip_argv(requirements, constraints):
    """pip, as this ComfyUI's own Python runs it: no shell, never asking, held to the constraints file."""
    return [sys.executable, "-m", "pip", "install", "--no-input", "-r", requirements, "-c", constraints]


async def run_pip(requirements, constraints):
    """Install a pack's requirements, held to `constraints`. Answers (ok, the last words pip said)."""
    proc = await asyncio.create_subprocess_exec(*pip_argv(requirements, constraints), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=os.path.dirname(requirements))
    try:
        out, _ = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        raise
    lines = [l for l in out.decode("utf-8", "replace").splitlines() if l.strip()]
    return proc.returncode == 0, (lines[-1].strip() if lines else "")


class Equip:
    """One order at a time, its progress, and its stop.

    folders   ComfyUI's folder_paths (folder_names_and_paths, get_folder_paths)
    rule      where it may download from (REAL)
    free      bytes free on the drive holding a path (shutil.disk_usage)
    pip       installs a requirements.txt held to a constraints file: answers (ok, last words)
    restart   asks ComfyUI to restart itself: answers whether it took the ask (default: `reboot` on this ComfyUI)
    watch     after it took the ask: "gone", "back" or "never" (default: `watch_restart` on this ComfyUI)
    attach()  the link hands in how to send, how to say hello, its HTTP session, and this ComfyUI's own address
    """

    def __init__(self, folders, rule=REAL, free=None, pip=None, restart=None, watch=None):
        self.folders = folders
        self.rule = rule
        self.free = free or (lambda path: shutil.disk_usage(path).free)
        self.pip = pip or run_pip
        self.restart = restart or self._reboot
        self.watch = watch or self._watch
        self.theirs = []
        self.task = None
        self.now = None
        self._last = 0.0
        self.send = self.ready = self.session = self.comfy = None

    def attach(self, send, ready, session, comfy=None):
        self.send, self.ready, self.session, self.comfy = send, ready, session, comfy

    async def _reboot(self):
        if self.comfy is None or self.session is None:
            return False
        return await reboot(await self.session(), self.comfy())

    async def _watch(self):
        if self.comfy is None or self.session is None:
            return "never"
        return await watch_restart(await self.session(), self.comfy())

    # ---- the two messages ----

    async def heard(self, m):
        if self.task is not None and not self.task.done():
            return await self._say(self.now["state"], self.now["says"], force=True)  # one at a time: say how far it is
        try:
            kit, files, packs = read_order(m, self.folders, self.rule)
        except Refused as e:
            kit = m.get("kit") if isinstance(m.get("kit"), str) else None
            self._begin(kit, 0)
            return await self._say("failed", str(e))
        self._begin(kit, sum(f["bytes"] for f in files))
        self.task = asyncio.create_task(self._run(files, packs))

    async def stop(self, quiet=False):
        if self.task is None or self.task.done():
            if self.now is not None and not quiet:
                await self._say(self.now["state"], self.now["says"], force=True)
            return
        self.task.cancel()
        try:
            await self.task
        except asyncio.CancelledError:
            pass
        if not quiet:
            await self._say("stopped", "Stopped. What was downloaded is kept: starting again carries on from there.")

    # ---- progress ----

    def _begin(self, kit, total):
        self.now = {"t": "equip", "kit": kit, "state": "going", "done": 0, "total": total, "file": None, "says": None, "restart": False}
        self.theirs = []  # packs already in ComfyUI that BrandMoves did not install: left as they are, and said
        self._last = 0.0

    async def _say(self, state, says=None, force=False):
        self.now.update(state=state, says=says)
        t = time.monotonic()
        if state != "going" or force or t - self._last >= THROTTLE_SECONDS:
            self._last = t
            if self.send is not None:
                try:
                    await self.send(dict(self.now))
                except (aiohttp.ClientError, ConnectionError, RuntimeError) as e:
                    log.info("BrandMoves: could not say how the download is going (%s)", e)  # the link drops; the download goes on

    def _going(self):
        return f"Getting the free image tools: {gb(self.now['done'])} of {gb(self.now['total'])} GB."

    # ---- the order ----

    async def _run(self, files, packs):
        try:
            for f in files:
                os.makedirs(f["dir"], exist_ok=True)
            self._room(files)
            await self._say("going", self._going(), force=True)
            # Packs first: a pack can bring the models folder a file goes in (read_order placed the file there already).
            for p in packs:
                if await self._pack(p):
                    self.now["restart"] = True
            for f in files:
                await self._file(f)
            self.now["file"] = None
            if self.theirs:
                # Not done: the tools that need these packs do not run until BrandMoves' own copy is there.
                names = ", ".join(self.theirs)
                again = " Then restart ComfyUI once so it loads the new add-ons." if self.now["restart"] else ""
                await self._say("failed", (
                    f"The rest is on this computer, but ComfyUI already has an add-on named {names} that was not installed by BrandMoves, "
                    f"so it was left as it is and the tools that need it stay on Comfy Cloud. To use them here, remove the folder {names} "
                    f"from ComfyUI's custom_nodes folder, then try again.{again}"
                ))
            elif self.now["restart"]:
                await self._say("restarting", "Restarting ComfyUI so it loads the new add-ons.")
                if await self.restart() and await self.watch() == "gone":
                    return  # ComfyUI went down with this process: the new one says hello when it is back
                await self._say("done", "The free image tools are on this computer. Restart ComfyUI once so it loads the new add-ons.")
            else:
                await self._say("done", "The free image tools are on this computer.")
            if self.ready is not None:
                await self.ready()
        except (Failed, Refused) as e:
            await self._say("failed", str(e))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never silent: what broke is said, and logged in full
            log.exception("BrandMoves: the download broke")
            await self._say("failed", f"The download stopped on this computer: {e}. Try again from BrandMoves.")

    def _room(self, files):
        need = {}
        for f in files:
            final = os.path.join(f["dir"], f["name"])
            if _size(final) == f["bytes"]:
                continue
            have = _size(final + ".part") or 0
            left = f["bytes"] - (have if have <= f["bytes"] else 0)
            d = _drive(f["dir"])
            need.setdefault(d, [f["dir"], 0])[1] += left
        for path, left in need.values():
            free = self.free(path)
            if left and free < left + MARGIN:
                raise Failed(
                    f"The free image tools need about {gb(left + MARGIN)} GB of free space here, and this computer has {gb(free)} GB. "
                    "Free up some space, then try again."
                )

    # ---- a file ----

    async def _file(self, f):
        name, size = f["name"], f["bytes"]
        final = os.path.join(f["dir"], name)
        part = final + ".part"
        start = self.now["done"]
        if _size(final) == size:
            self.now["done"] = start + size
            return
        self.now["file"] = name
        await self._say("going", self._going(), force=True)
        for attempt in range(len(RETRY_SECONDS) + 1):
            try:
                await self._fetch(f, part, start)
                break
            except _Again as e:
                if attempt == len(RETRY_SECONDS):
                    raise Failed(_says_file(name, f"{e}. Try again from BrandMoves: it carries on where it stopped.")) from e
                wait = RETRY_SECONDS[attempt]
                await self._say("going", f"The download of {name} was interrupted ({e}). Trying again in {wait} seconds.", force=True)
                await asyncio.sleep(wait)
        got = _size(part) or 0
        if got != size:
            _remove(part)
            raise Failed(_says_file(name, f"it came out {got} bytes, not the {size} expected. Try again from BrandMoves."))
        if f["sha256"]:
            await self._say("going", f"Checking {name}.", force=True)
            if await asyncio.to_thread(_sha256, part) != f["sha256"]:
                _remove(part)
                raise Failed(_says_file(name, "it did not match the check BrandMoves expects, so it was thrown away. Try again from BrandMoves."))
        try:
            os.replace(part, final)
        except OSError as e:
            raise Failed(_says_file(name, f"it could not be put in place ({e.strerror or e}). Close ComfyUI's open work, then try again.")) from e
        self.now["done"] = start + size

    async def _fetch(self, f, part, start):
        name, size = f["name"], f["bytes"]
        have = _size(part) or 0
        if have > size:
            _remove(part)
            have = 0
        self.now["done"] = start + have
        if have == size:
            return
        headers = {"Range": f"bytes={have}-"} if have else {}
        try:
            source = _source_of(f["url"], self.rule)
            res = await self._open(f["url"], headers, {source.host}, source.hops, name)
            try:
                if res.status == 206:
                    first, total = _content_range(res.headers.get("Content-Range"))
                    if total is not None and total != size:
                        _remove(part)
                        raise Failed(_says_file(name, f"it is {total} bytes there, not the {size} BrandMoves expects. Nothing was kept."))
                    if first != have:
                        _remove(part)
                        raise _Again("the server sent a different part, so it starts over")
                    mode = "ab"
                elif res.status == 200:
                    if res.content_length is not None and res.content_length != size:
                        _remove(part)
                        raise Failed(_says_file(name, f"it is {res.content_length} bytes there, not the {size} BrandMoves expects. Nothing was kept."))
                    have, mode = 0, "wb"
                elif res.status == 416:
                    _remove(part)
                    raise _Again("what was kept could not be carried on, so it starts over")
                elif res.status in (408, 429) or res.status >= 500:
                    raise _Again(f"the server was busy (it answered {res.status})")
                else:
                    raise Failed(_says_file(name, f"{_where(str(res.url))} would not give it (it answered {res.status}). Try again later, or tell BrandMoves."))
                self.now["done"] = start + have
                with open(part, mode) as out:
                    async for chunk in res.content.iter_chunked(CHUNK):
                        if have + len(chunk) > size:
                            out.close()
                            _remove(part)
                            raise Failed(_says_file(name, f"it is bigger than the {size} bytes BrandMoves expects. Nothing was kept."))
                        out.write(chunk)
                        have += len(chunk)
                        self.now["done"] = start + have
                        await self._say("going", self._going())
            finally:
                res.release()
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as e:
            raise _Again(_net_words(e)) from e
        except OSError as e:
            if e.errno == errno.ENOSPC:
                raise Failed(_says_file(name, "this computer's disk is full. Free up some space, then try again: it carries on where it stopped.")) from e
            raise Failed(_says_file(name, f"it could not be written here ({e.strerror or e}).")) from e
        if have < size:
            raise _Again("the connection ended early")

    async def _open(self, url, headers, first_hosts, hop_hosts, name):
        """GET, following redirects by hand: every hop https, the first on `first_hosts`, the rest on `hop_hosts`."""
        s = await self.session()
        for hop in range(MAX_REDIRECTS + 1):
            u = urlsplit(url)
            host = (u.hostname or "").lower()
            ok_host = host in first_hosts if hop == 0 else _host_in(host, hop_hosts | first_hosts)
            if u.scheme not in self.rule.schemes or not ok_host:
                raise Failed(_says_file(name, f"it was sent on to {host or 'an unknown address'}, which this add-on does not download from."))
            res = await s.get(url, headers=headers, allow_redirects=False, timeout=TIMEOUT)
            if res.status in REDIRECTS and res.headers.get("Location"):
                url = urljoin(url, res.headers["Location"])
                res.release()
                continue
            return res
        raise Failed(_says_file(name, "it was sent on too many times."))

    # ---- a pack ----

    async def _pack(self, p):
        """Installs one pack at its commit. Answers True when it installed something (ComfyUI must restart)."""
        name = p["name"]
        try:
            home = self.folders.get_folder_paths("custom_nodes")[0]
        except (KeyError, IndexError, AttributeError) as e:
            raise Failed(f"This ComfyUI's add-ons folder could not be found, so {name} was not installed.") from e
        dest = os.path.join(home, name)
        mine = _read_marker(dest)
        if os.path.exists(dest) and mine is None:
            log.info("BrandMoves: %s is already installed (not by BrandMoves); it is left as it is", name)
            self.theirs.append(name)
            return False
        if mine and mine.get("commit") == p["commit"] and mine.get("ready"):
            return False
        self.now["file"] = name
        await self._say("going", f"Installing the add-on {name}.", force=True)
        zip_path = os.path.join(home, f".brandmoves-{name}.zip")
        new = os.path.join(home, f".brandmoves-{name}-new.disabled")  # ".disabled": ComfyUI never loads it
        old = os.path.join(home, f".brandmoves-{name}-old.disabled")
        url = f"{self.rule.codeload}/{p['owner']}/{p['repo']}/zip/{p['commit']}"
        await self._whole(url, zip_path, name)
        try:
            shutil.rmtree(new, ignore_errors=True)
            try:
                top = await asyncio.to_thread(unpack, zip_path, new)
            except zipfile.BadZipFile as e:
                raise Failed(f"The download of the add-on {name} was not a readable zip, so it was not installed. Try again.") from e
            # What it asks pip for is read BEFORE it is put in place: a pack that asks for more is never installed.
            if os.path.isfile(os.path.join(top, "requirements.txt")):
                problem = requirements_problem(os.path.join(top, "requirements.txt"), name)
                if problem:
                    raise Failed(problem)
            _write_marker(top, {"commit": p["commit"], "url": f"https://github.com/{p['owner']}/{p['repo']}", "ready": False})
            moved = False
            try:
                if os.path.exists(dest):
                    shutil.rmtree(old, ignore_errors=True)
                    os.replace(dest, old)
                    moved = True
                os.replace(top, dest)
            except OSError as e:
                if moved and not os.path.exists(dest):
                    os.replace(old, dest)  # the one it had stays in place
                raise Failed(f"The add-on {name} could not be put in place ({e.strerror or e}). Close ComfyUI, open it again, then try again.") from e
        finally:
            shutil.rmtree(new, ignore_errors=True)
            shutil.rmtree(old, ignore_errors=True)
            _remove(zip_path)
        requirements = os.path.join(dest, "requirements.txt")
        if os.path.isfile(requirements):
            await self._say("going", f"Installing what the add-on {name} needs.", force=True)
            constraints = os.path.join(dest, ".brandmoves-constraints.txt")
            with open(constraints, "w", encoding="utf-8") as f:
                f.write("".join(f"{line}\n" for line in held_versions()))
            ok, last = await self.pip(requirements, constraints)
            if not ok:
                raise Failed(f"The add-on {name} is in place, but what it needs did not install: {last or 'pip stopped'}. Try again from BrandMoves.")
        _write_marker(dest, {"commit": p["commit"], "url": f"https://github.com/{p['owner']}/{p['repo']}", "ready": True})
        return True

    async def _whole(self, url, path, name):
        """A pack's zip, whole, with the same tries again as a file."""
        for attempt in range(len(RETRY_SECONDS) + 1):
            try:
                res = await self._open(url, {}, self.rule.zips, self.rule.zips, name)
                try:
                    if res.status in (408, 429) or res.status >= 500:
                        raise _Again(f"GitHub was busy (it answered {res.status})")
                    if res.status != 200:
                        raise Failed(f"GitHub would not give the add-on {name} (it answered {res.status}), so it was not installed.")
                    got = 0
                    with open(path, "wb") as out:
                        async for chunk in res.content.iter_chunked(CHUNK):
                            got += len(chunk)
                            if got > MAX_ZIP_BYTES:
                                raise Failed(f"The download of the add-on {name} is far bigger than an add-on, so it was not installed.")
                            out.write(chunk)
                finally:
                    res.release()
                return
            except Failed:
                _remove(path)
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, _Again) as e:
                _remove(path)
                why = str(e) if isinstance(e, _Again) else _net_words(e)
                if attempt == len(RETRY_SECONDS):
                    raise Failed(f"The add-on {name} could not be downloaded: {why}. Try again from BrandMoves.") from e
                await asyncio.sleep(RETRY_SECONDS[attempt])


def _net_words(e):
    if isinstance(e, asyncio.TimeoutError):
        return "the connection went quiet"
    if isinstance(e, aiohttp.ClientConnectorError):
        return "this computer could not reach the internet"
    return "the connection dropped"


def _content_range(value):
    """'bytes 100-199/1000' as (100, 1000); the total None when it says '*'."""
    hit = re.match(r"^bytes (\d+)-\d+/(\d+|\*)$", (value or "").strip())
    if not hit:
        return None, None
    return int(hit.group(1)), (None if hit.group(2) == "*" else int(hit.group(2)))


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _read_marker(folder):
    """The marker BrandMoves left in a pack folder (machine.py MARKER), or None."""
    try:
        with open(os.path.join(folder, MARKER), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_marker(folder, data):
    with open(os.path.join(folder, MARKER), "w", encoding="utf-8") as f:
        json.dump(data, f)
