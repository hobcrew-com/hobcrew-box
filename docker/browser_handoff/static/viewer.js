import RFB from "./novnc/core/rfb.js";

const main = document.querySelector("main");
const open = document.querySelector("#open");
const back = document.querySelector("#back");
const paste = document.querySelector("#paste");
const screen = document.querySelector("#screen");
const status = document.querySelector("#status");
const id = location.pathname.split("/").at(-1);
const api = `/api/browser-handoff/${id}`;
let rfb;
let ticket;
let finishing = false;

function note(key) {
  status.textContent = main.dataset[key];
}

function closeView(key) {
  const connection = rfb;
  rfb = undefined;
  ticket = undefined;
  open.hidden = true;
  back.hidden = true;
  paste.hidden = true;
  screen.hidden = true;
  screen.replaceChildren();
  connection?.disconnect();
  note(key);
}

open.addEventListener("click", async () => {
  open.disabled = true;
  note("connecting");
  try {
    const result = await fetch(`${api}/claim`, { method: "POST", cache: "no-store" });
    if (!result.ok) throw new Error("Unavailable");
    ({ ticket } = await result.json());
    const url = new URL(`${api}/stream`, location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    screen.hidden = false;
    rfb = new RFB(screen, url.href, { wsProtocols: ["binary", `hobcrew.${ticket}`] });
    rfb.scaleViewport = true;
    rfb.addEventListener("connect", () => {
      open.hidden = true;
      back.hidden = false;
      paste.hidden = !navigator.clipboard?.readText;
      rfb.focus();
      note("connected");
    });
    rfb.addEventListener("disconnect", () => {
      if (!finishing && rfb) closeView("failed");
    });
  } catch {
    closeView("failed");
  }
});

back.addEventListener("click", async () => {
  finishing = true;
  back.disabled = true;
  paste.disabled = true;
  rfb.viewOnly = true;
  note("closing");
  try {
    const result = await fetch(`${api}/complete`, {
      method: "POST",
      cache: "no-store",
      headers: { "X-Hobcrew-Handoff": ticket },
    });
    closeView(result.ok ? "closed" : "failed");
  } catch {
    closeView("failed");
  }
});

paste.addEventListener("click", async () => {
  try {
    const text = await navigator.clipboard.readText();
    if (finishing || !ticket) return;
    for (const character of text) {
      const code = character.codePointAt(0);
      if (code >= 32 && code !== 127) {
        rfb.sendKey(code <= 255 ? code : 0x01000000 | code);
      }
    }
    rfb.focus();
  } catch {
    rfb?.focus();
  }
});

window.addEventListener("pagehide", () => rfb?.disconnect());

open.disabled = false;
