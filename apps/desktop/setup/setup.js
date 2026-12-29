const form = document.querySelector("form");
const button = form.querySelector("button");
const problem = document.getElementById("problem");
if (location.hash === "#offline") document.getElementById("why").textContent = "OmniQA cannot be reached. Check your connection, then enter the address again.";
if (location.hash === "#change") document.getElementById("why").textContent = "Enter the address of the other OmniQA. This computer and Claude Code are then disconnected from the current one.";
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  problem.textContent = "";
  button.disabled = true;
  try {
    await window.omniqaDesktop.setServer(form.address.value);
  } catch (e) {
    problem.textContent = e.message;
    button.disabled = false;
  }
});
