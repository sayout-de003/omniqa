const password = document.getElementById("password");
const strength = document.getElementById("strength");
const avatar = document.getElementById("avatar-preview");

avatar.addEventListener("error", () => avatar.classList.add("hidden"));

password.addEventListener("input", () => {
  strength.textContent = password.value.length >= 14 ? "Strong" : password.value.length >= 10 ? "Good" : "Too short";
});
