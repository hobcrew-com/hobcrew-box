const form = document.querySelector(".sign-in");
const button = form.querySelector("button");
const feedback = document.querySelector(".feedback");
const label = button.textContent;

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (button.disabled) return;
  const fields = new FormData(form);
  button.disabled = true;
  button.textContent = form.dataset.loading;
  feedback.hidden = true;
  try {
    const response = await fetch(form.action, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      redirect: "error",
      body: JSON.stringify({
        provider: "basic",
        username: fields.get("username"),
        password: fields.get("password"),
        next: fields.get("next"),
      }),
    });
    if (response.ok && (await response.json()).ok) {
      window.location.assign(fields.get("next"));
      return;
    }
    feedback.textContent = response.status === 401
      ? form.dataset.invalid
      : response.status === 429
        ? form.dataset.limited
        : form.dataset.failed;
  } catch {
    feedback.textContent = form.dataset.failed;
  }
  button.disabled = false;
  button.textContent = label;
  feedback.hidden = false;
  feedback.focus();
});
