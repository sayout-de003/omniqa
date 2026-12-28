document.querySelectorAll("form[data-confirm]").forEach((form) => {
  form.addEventListener("submit", (event) => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  });
});

window.addEventListener("pageshow", (event) => {
  if (event.persisted) window.location.reload();
});
