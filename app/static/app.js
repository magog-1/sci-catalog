const menuButton = document.querySelector(".menu-button");
const sidebar = document.querySelector(".sidebar");

if (menuButton && sidebar) {
    menuButton.addEventListener("click", () => {
        const isOpen = sidebar.classList.toggle("is-open");
        menuButton.setAttribute("aria-expanded", String(isOpen));
    });
}

document.querySelectorAll("form").forEach((form) => {
    form.addEventListener("submit", (event) => {
        const confirmation = form.dataset.confirm;
        if (confirmation && !window.confirm(confirmation)) {
            event.preventDefault();
            return;
        }
        form.querySelectorAll("button[type='submit']").forEach((button) => {
            button.disabled = true;
            button.setAttribute("aria-disabled", "true");
        });
    });
});
