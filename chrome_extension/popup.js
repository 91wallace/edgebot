const statusBadge = document.getElementById("status-badge");
const pausedInput = document.getElementById("paused");
const saveBtn = document.getElementById("save-btn");
const lastCmdEl = document.getElementById("last-cmd");
const errorBox = document.getElementById("error-box");

const STATUS_LABELS = {
  connected: "Conectado",
  paused: "Pausado",
  disconnected: "Desconectado"
};

function renderState(state) {
  if (!state) return;
  statusBadge.className = `badge ${state.status}`;
  statusBadge.textContent = STATUS_LABELS[state.status] || state.status;

  pausedInput.checked = Boolean(state.paused);

  if (state.lastCommand) {
    lastCmdEl.textContent = `${state.lastCommand.action}`;
  } else {
    lastCmdEl.textContent = "-";
  }

  if (state.lastError) {
    errorBox.textContent = state.lastError;
    errorBox.classList.remove("hidden");
  } else {
    errorBox.classList.add("hidden");
  }
}

chrome.runtime.sendMessage({ type: "get_status" }, (res) => {
  if (res && res.state) renderState(res.state);
});

chrome.runtime.onMessage.addListener((msg) => {
  if (msg.type === "status_update" && msg.state) {
    renderState(msg.state);
  }
});

saveBtn.addEventListener("click", () => {
  chrome.runtime.sendMessage({
    type: "save_settings",
    paused: pausedInput.checked
  }, (res) => {
    if (res && res.state) renderState(res.state);
  });
});
