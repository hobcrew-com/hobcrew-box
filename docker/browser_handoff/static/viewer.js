import RFB from "./novnc/core/rfb.js";

const main = document.querySelector("main");
const entry = document.querySelector("#entry");
const actions = document.querySelector(".actions");
const open = document.querySelector("#open");
const back = document.querySelector("#back");
const paste = document.querySelector("#paste");
const fullscreen = document.querySelector("#fullscreen");
const expand = document.querySelector("#expand");
const collapse = document.querySelector("#collapse");
const viewer = document.querySelector("#viewer");
const screen = document.querySelector("#screen");
const status = document.querySelector("#status");
const id = location.pathname.split("/").at(-1);
const api = `/api/browser-handoff/${id}`;
let rfb;
let ticket;
let finishing = false;

function note(key) {
  viewer.hidden = false;
  status.hidden = false;
  status.textContent = main.getAttribute(`data-${key}`);
}

function syncFullscreen() {
  const expanded = document.fullscreenElement === viewer || viewer.classList.contains("expanded");
  expand.hidden = expanded;
  collapse.hidden = !expanded;
}

function exitFullscreen() {
  viewer.classList.remove("expanded");
  if (document.fullscreenElement === viewer) {
    document.exitFullscreen().catch(() => {});
  }
  syncFullscreen();
}

function closeView(key) {
  const connection = rfb;
  rfb = undefined;
  ticket = undefined;
  main.dataset.phase = "ended";
  actions.hidden = true;
  exitFullscreen();
  screen.hidden = true;
  screen.replaceChildren();
  connection?.disconnect();
  note(key);
  status.focus();
}

open.addEventListener("click", async () => {
  open.disabled = true;
  entry.hidden = true;
  main.dataset.phase = "connecting";
  note("connecting");
  status.focus();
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
      main.dataset.phase = "connected";
      paste.hidden = !navigator.clipboard?.readText;
      actions.hidden = false;
      rfb.focus();
      note("connected");
    });
    rfb.addEventListener("disconnect", () => {
      if (!finishing && rfb) {
        closeView(main.dataset.phase === "connecting" ? "unavailable" : "failed");
      }
    });
  } catch {
    closeView("unavailable");
  }
});

fullscreen.addEventListener("click", async () => {
  if (document.fullscreenElement === viewer || viewer.classList.contains("expanded")) {
    exitFullscreen();
    return;
  }
  try {
    if (typeof viewer.requestFullscreen === "function") {
      await viewer.requestFullscreen();
      if (!rfb) exitFullscreen();
      return;
    }
  } catch {
    // Some browsers restrict native fullscreen but can still fill the window.
  }
  if (rfb) viewer.classList.add("expanded");
  syncFullscreen();
});

document.addEventListener("fullscreenchange", syncFullscreen);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && viewer.classList.contains("expanded")) {
    event.preventDefault();
    event.stopPropagation();
    exitFullscreen();
  }
}, { capture: true });

back.addEventListener("click", async () => {
  finishing = true;
  main.dataset.phase = "closing";
  back.disabled = true;
  paste.disabled = true;
  fullscreen.disabled = true;
  rfb.viewOnly = true;
  note("closing");
  try {
    const result = await fetch(`${api}/complete`, {
      method: "POST",
      cache: "no-store",
      headers: { "X-Hobcrew-Handoff": ticket },
    });
    closeView(result.ok ? "closed" : "return_failed");
  } catch {
    closeView("return_failed");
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
    if (text) note("pasted");
  } catch {
    if (!finishing && rfb) {
      note("paste_failed");
      rfb.focus();
    }
  }
});

window.addEventListener("pagehide", () => rfb?.disconnect());

open.disabled = false;
