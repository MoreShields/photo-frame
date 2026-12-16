(() => {
  "use strict";
  const list = document.getElementById("calendarList");
  const status = document.getElementById("calendarStatus");
  const form = document.getElementById("calendarForm");
  const input = document.getElementById("calendarUrl");

  async function request(action = "", data) {
    const options = data ? { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) } : {};
    const response = await fetch("/api/calendars" + action, options);
    const reply = await response.json();
    if (!response.ok) throw new Error(reply.error || "Calendar request failed.");
    list.replaceChildren(...reply.map(feed => {
      const item = document.createElement("li");
      const remove = document.createElement("button");
      remove.className = "btn ghost small";
      remove.textContent = "Remove";
      remove.setAttribute("aria-label", "Remove " + feed.name);
      remove.onclick = () => change(remove, "/remove", {id: feed.id});
      item.append(document.createTextNode(feed.name), remove);
      return item;
    }));
  }

  async function change(button, action, data) {
    button.disabled = true;
    status.textContent = action === "/add" ? "Checking calendar…" : "";
    try {
      await request(action, data);
      if (action === "/add") form.reset();
      status.textContent = action === "/add" ? "Calendar added." : "Calendar removed.";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  form.addEventListener("submit", event => {
    event.preventDefault();
    change(form.querySelector("button"), "/add", {url: input.value.trim()});
  });
  document.getElementById("calendars").addEventListener("toggle", event => {
    if (event.target.open) request().catch(() => { status.textContent = "Couldn’t load calendars."; });
  });
})();
