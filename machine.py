"""What this computer is, so BrandMoves never has to ask the person.

Daniel (15 Nov 2026): "they won't know anything". A person does not know their graphics
card, its memory, or which models ComfyUI has. So the add-on looks, and BrandMoves says it
back in plain words. Every probe is guarded: one that fails leaves its field empty, never
stops the report. Names only (models, add-ons): no file contents, no paths outside ComfyUI.
"""

import os
import platform
import shutil

MODEL_KINDS = ["checkpoints", "diffusion_models", "unet", "loras", "vae", "text_encoders", "clip", "controlnet", "upscale_models"]


def _system():
    s = platform.system().lower()
    return {"windows": "windows", "darwin": "mac", "linux": "linux"}.get(s, "other")


def _card():
    try:
        import torch  # ComfyUI's own; present wherever ComfyUI runs
    except ImportError:
        return None
    try:
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            return {"name": torch.cuda.get_device_name(0), "memory": int(props.total_memory)}
        mps = getattr(torch.backends, "mps", None)
        if mps is not None and mps.is_available():
            return {"name": _mac_chip(), "memory": _memory()}
    except (RuntimeError, AssertionError, AttributeError):
        return None
    return None


def _mac_chip():
    # platform.processor() says "arm" on Apple silicon; the chip's name is the system's own brand string.
    try:
        import subprocess

        out = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=3)
        return out.stdout.strip() or "Apple silicon"
    except (OSError, subprocess.SubprocessError):
        return "Apple silicon"


def _memory():
    try:
        import psutil  # ComfyUI's own requirement

        return int(psutil.virtual_memory().total)
    except (ImportError, AttributeError):
        return None


def _comfy_version(comfy_dir):
    try:
        with open(os.path.join(comfy_dir, "comfyui_version.py"), "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("__version__"):
                    return line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        return ""
    return ""


def report(folder_paths=None, comfy_dir=None):
    """The machine, as BrandMoves reads it (domain/workflows/machine.ts readMachine)."""
    models, packs, disk_free = {}, [], None
    if folder_paths is not None:
        for kind in MODEL_KINDS:
            try:
                models[kind] = list(folder_paths.get_filename_list(kind))[:2000]
            except (KeyError, OSError):
                models[kind] = []
        try:
            for folder in folder_paths.get_folder_paths("custom_nodes"):
                packs += sorted(d for d in os.listdir(folder) if os.path.isdir(os.path.join(folder, d)) and not d.startswith((".", "__")))
        except (KeyError, OSError):
            packs = []  # the add-ons could not be listed: the report says none, never a guess
        try:
            disk_free = shutil.disk_usage(folder_paths.get_output_directory()).free
        except OSError:
            disk_free = None
    return {
        "name": platform.node() or "",
        "system": _system(),
        "card": _card(),
        "memory": _memory(),
        "diskFree": disk_free,
        "comfy": _comfy_version(comfy_dir) if comfy_dir else "",
        "models": models,
        "packs": packs,
    }
