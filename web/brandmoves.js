// THE BRANDMOVES BOX IN COMFYUI (On my computer, 15 Nov 2026; ADR-22). It asks once for the code BrandMoves shows in
// Settings, Connections, then says whether this computer is connected. It opens by itself when ComfyUI starts and this
// computer is not connected yet, so a person who has never used an add-on is asked the one thing they need to do;
// afterwards it is under the BrandMoves menu. Plain words only. It sends only the code: where BrandMoves is, is the
// add-on's own (link.py). ComfyUI serves this file; its own app and api are its imports.

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

/** The add-on's status, or null when ComfyUI's side did not answer. */
async function status() {
  try {
    const res = await api.fetchApi("/brandmoves/status");
    return res.ok ? await res.json() : null;
  } catch (e) {
    console.warn("BrandMoves: the add-on did not answer", e);
    return null;
  }
}

function el(tag, style, text) {
  const e = document.createElement(tag);
  if (style) e.style.cssText = style;
  if (text) e.textContent = text;
  return e;
}

let open = null;

function showBox(first) {
  if (open) return;
  const scrim = el("div", "position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:10000;display:grid;place-items:center;font-family:system-ui,sans-serif");
  const box = el("div", "background:#1b1b1d;color:#f2f2f2;border-radius:14px;padding:24px;width:min(420px,92vw);display:grid;gap:14px;box-shadow:0 20px 60px rgba(0,0,0,.5)");
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-label", "Connect to BrandMoves");
  const title = el("div", "font-size:18px;font-weight:600", "Connect to BrandMoves");
  const says = el("div", "font-size:14px;color:#c9c9cc;line-height:1.45");
  says.setAttribute("role", "status");
  const input = el("input", "font:600 28px ui-monospace,monospace;letter-spacing:.18em;text-align:center;text-transform:uppercase;padding:10px;border-radius:10px;border:1px solid #444;background:#111;color:#fff");
  input.maxLength = 7; // six letters and digits, and the space BrandMoves shows between them
  input.placeholder = "ABC 123";
  input.setAttribute("aria-label", "The code from BrandMoves");
  const row = el("div", "display:flex;gap:10px;justify-content:flex-end");
  const close = el("button", "padding:9px 16px;border-radius:9px;border:0;background:#2c2c30;color:#eee;cursor:pointer", "Close");
  const go = el("button", "padding:9px 16px;border-radius:9px;border:0;background:#f0ff41;color:#111;font-weight:600;cursor:pointer", "Connect");
  row.append(close, go);
  box.append(title, says, input, row);
  scrim.append(box);
  document.body.append(scrim);
  open = scrim;

  const shut = () => {
    scrim.remove();
    open = null;
  };
  const show = (s) => {
    says.textContent = s?.says || "Type the code BrandMoves shows you in Settings, Connections.";
    const paired = Boolean(s) && s.state !== "not-paired";
    input.style.display = paired ? "none" : "";
    go.style.display = paired ? "none" : "";
  };
  show(first);
  close.onclick = shut;
  go.onclick = async () => {
    const code = input.value.trim();
    if (!code) return input.focus();
    go.disabled = true;
    says.textContent = "Checking the code...";
    try {
      const res = await api.fetchApi("/brandmoves/pair", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code }) });
      const said = await res.json();
      says.textContent = said.says;
      if (said.ok) watch(show);
    } catch (e) {
      console.warn("BrandMoves: the code was not sent", e);
      says.textContent = "ComfyUI could not send the code. Try again.";
    } finally {
      go.disabled = false;
    }
  };
  input.addEventListener("keydown", (e) => e.key === "Enter" && go.click());
  setTimeout(() => input.focus(), 50);
}

/** While the box is open after a code: say each change until this computer is connected. */
function watch(show) {
  const t = setInterval(async () => {
    if (!open) return clearInterval(t);
    const s = await status();
    show(s);
    if (s?.state === "connected") clearInterval(t);
  }, 1500);
}

app.registerExtension({
  name: "BrandMoves.Connect",
  commands: [{ id: "BrandMoves.Open", label: "BrandMoves", function: async () => showBox(await status()) }],
  menuCommands: [{ path: ["BrandMoves"], commands: ["BrandMoves.Open"] }],
  async setup() {
    const s = await status();
    if (s && s.state === "not-paired") showBox(s);
  },
});
