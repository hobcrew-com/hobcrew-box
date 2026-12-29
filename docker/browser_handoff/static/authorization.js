const entry = document.querySelector("#entry");
const input = entry.querySelector("input");
const button = entry.querySelector("button");
const statusLine = entry.querySelector("[role=status]");
const cs = document.documentElement.lang === "cs";
function update() {
  button.disabled = input.disabled || !input.value.trim();
}
function clear() {
  input.value = "";
  update();
}
window.addEventListener("pagehide", clear);
input.addEventListener("input", () => {
  statusLine.hidden = true;
  update();
});
input.addEventListener("keydown", event => {
  if (event.key === "Enter") button.click();
});
button.addEventListener("click", async () => {
  const body = input.value.trim();
  input.disabled = true;
  clear();
  statusLine.hidden = false;
  statusLine.textContent = cs ? "Ověřujeme přístup…" : "Checking access…";
  let response;
  try {
    response = await fetch(`/api/browser-handoff/${entry.dataset.id}/authorize`, {
      method: "POST", credentials: "same-origin", redirect: "error", body,
    });
  } catch {
    // A lost response does not imply the exchange failed.
  }
  if (response?.status === 400) {
    input.disabled = false;
    statusLine.textContent = cs ? "Vložte celou adresu z tohoto přihlášení." : "Paste the full address from this sign-in.";
    input.focus();
    return;
  }
  entry.querySelector("#steps").remove();
  if (response?.status === 409) {
    entry.querySelector("h1").textContent = cs ? "Přihlášení zrušeno" : "Sign-in cancelled";
    statusLine.textContent = cs ? "Původní připojení zůstalo beze změny." : "The previous connection is unchanged.";
    statusLine.focus();
    return;
  }
  entry.querySelector("h1").textContent = response?.ok
    ? (cs ? "Připojení obnoveno" : "Account reconnected")
    : (cs ? "Připojení se nepodařilo ověřit" : "Could not verify the connection");
  statusLine.textContent = response?.ok
    ? (cs ? "Vraťte se do chatu. Pokud bot čeká na potvrzení, napište „hotovo“." : "Return to the chat. If asked for confirmation, say “done”.")
    : (cs ? "Požádejte v chatu o kontrolu připojení nebo nový odkaz." : "Ask in chat to check access or get a new link.");
  statusLine.focus();
});
