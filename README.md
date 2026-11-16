# BrandMoves for ComfyUI

Make your BrandMoves pictures on your own computer, for free.

BrandMoves keeps your brand: its look, its files and the tools that make its pictures. This add-on lets those
tools run on this computer, in ComfyUI, instead of in the cloud. The pictures come back to BrandMoves by themselves.

## Connect it

1. In BrandMoves, open **Settings**, then **Connections**, and click **Connect** beside **On my computer**.
   BrandMoves shows a short code.
2. Here in ComfyUI, a **Connect to BrandMoves** box asks for that code. Type it and click **Connect**.
3. That is all. BrandMoves says which computer it is and makes a first picture on it, so you can see it work.

The box opens by itself the first time. Later, it is under the **BrandMoves** menu.

## What it does, and what it does not

- It opens one connection from this computer to BrandMoves and keeps it open while ComfyUI runs.
- BrandMoves sends it pictures to make; it makes them in this ComfyUI and sends them back.
- It tells BrandMoves what this computer is (its graphics card and memory, and which models ComfyUI has), so
  BrandMoves never has to ask you.
- It adds nothing to your canvas and changes none of your files. Disconnect it any time in BrandMoves.

## What it downloads, and from where

When you set this computer up from BrandMoves Settings, BrandMoves tells this add-on which free image tools suit this
computer, and the add-on fetches them:

- the tools themselves, over https, only from **Hugging Face** at one fixed version, or from a **GitHub release**
  (LaMa is published as one), each into the ComfyUI folder it belongs in, and each checked for its size and its
  sha256 before it is put under its real name: only the exact bytes BrandMoves pinned. One already there is not
  downloaded again; a download that stops carries on where it stopped.
- a few ComfyUI add-ons those tools need, only the ones this add-on itself lists (`packs.json`: each from GitHub at
  one exact version), into `custom_nodes`, before the tools (an add-on can bring the folder a tool goes in, such as
  `models/inpaint`). What an add-on asks pip for is read first: only plain package names and versions, and never a
  different torch, torchvision, torchaudio or numpy than ComfyUI runs. When one was installed, the add-on restarts
  ComfyUI once at the end so it loads it; a ComfyUI that cannot be restarted from here is asked for one restart in
  plain words. An add-on of the same name you installed yourself is left as it is, and you are told so.

It checks there is room on the disk first, and says plainly if there is not. Nothing else is downloaded or run.
