const button = document.querySelector("button[data-id]");
button.addEventListener("click", async () => {
  button.disabled = true;
  try {
    const response = await fetch(`/api/browser-handoff/${button.dataset.id}/mcp`, {
      method: "POST",
      credentials: "same-origin",
      redirect: "error",
    });
    if (response.ok) {
      const url = new URL((await response.json()).url);
      if (url.protocol === "https:") {
        window.location.assign(url.href);
        return;
      }
    }
  } catch {
    // A failed request may already have consumed the single-use link.
  }
  button.hidden = true;
  document.querySelector("[role=alert]").hidden = false;
});
