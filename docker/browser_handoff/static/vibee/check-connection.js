const panel = document.querySelector("#connection-check");

function show(status) {
  const template = document.getElementById(status);
  panel.replaceChildren(template.content.cloneNode(true));
  document.title = `${panel.querySelector("h1").textContent} | Hobs`;
}

async function checkConnection() {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 30_000);
  try {
    while (!controller.signal.aborted) {
      const response = await fetch(panel.dataset.statusUrl, {
        credentials: "same-origin",
        redirect: "manual",
        cache: "no-store",
        signal: controller.signal,
        headers: { Accept: "application/json" },
      });
      if ([401, 403].includes(response.status) || response.type === "opaqueredirect") {
        show("app_return");
        return;
      }
      if (!response.ok) break;

      const { status } = await response.json();
      if (status === "connected" || status === "unavailable") {
        show(status);
        return;
      }
      if (["access_required", "connect", "retry"].includes(status)) {
        window.location.replace(panel.dataset.connectionUrl);
        return;
      }
      if (!["verifying", "pending", "busy"].includes(status)) break;
      await new Promise(resolve => setTimeout(resolve, 1_000));
    }
  } catch {
    // A disconnected or expired browser request can be retried from the page.
  } finally {
    clearTimeout(timeout);
  }
  show("unavailable");
}

checkConnection();
