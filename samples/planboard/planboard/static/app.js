document.querySelectorAll("form[data-confirm]").forEach((form) => {
  form.addEventListener("submit", (event) => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  });
});

document.querySelectorAll("textarea").forEach((area) => {
  area.addEventListener("input", () => {
    area.rows = Math.min(20, Math.max(4, area.value.split("\n").length));
  });
  area.addEventListener("keydown", (event) => {
    if (event.key !== "Tab") return;
    event.preventDefault();
    if (!event.shiftKey) area.setRangeText("  ", area.selectionStart, area.selectionEnd, "end");
  });
});

window.addEventListener("pageshow", (event) => {
  if (event.persisted) window.location.reload();
});
