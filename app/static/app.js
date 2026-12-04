const menuButton = document.querySelector(".menu-button");
const sidebar = document.querySelector(".sidebar");
const closeButton = document.querySelector(".sidebar-close");
const backdrop = document.querySelector(".drawer-backdrop");
const mobileLayout = window.matchMedia("(max-width: 1024px)");
let focusBeforeDrawer = null;

function drawerIsOpen() {
    return sidebar?.classList.contains("is-open") ?? false;
}

function setDrawer(open, restoreFocus = true) {
    if (!menuButton || !sidebar) return;
    sidebar.classList.toggle("is-open", open && mobileLayout.matches);
    menuButton.setAttribute("aria-expanded", String(open && mobileLayout.matches));
    document.body.classList.toggle("drawer-open", open && mobileLayout.matches);
    if (mobileLayout.matches && !open) {
        sidebar.setAttribute("inert", "");
    } else {
        sidebar.removeAttribute("inert");
    }
    if (open && mobileLayout.matches) {
        focusBeforeDrawer = document.activeElement;
        closeButton?.focus();
    } else if (restoreFocus && mobileLayout.matches) {
        (focusBeforeDrawer instanceof HTMLElement ? focusBeforeDrawer : menuButton).focus();
    }
}

if (menuButton && sidebar) {
    setDrawer(false, false);
    menuButton.addEventListener("click", () => setDrawer(!drawerIsOpen()));
    closeButton?.addEventListener("click", () => setDrawer(false));
    backdrop?.addEventListener("click", () => setDrawer(false));
    sidebar.querySelectorAll("a").forEach((link) => {
        link.addEventListener("click", () => {
            if (mobileLayout.matches) setDrawer(false, false);
        });
    });
    document.addEventListener("keydown", (event) => {
        if (!drawerIsOpen()) return;
        if (event.key === "Escape") {
            event.preventDefault();
            setDrawer(false);
            return;
        }
        if (event.key !== "Tab") return;
        const focusable = Array.from(sidebar.querySelectorAll(
            "a[href], button:not([disabled]), summary, input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex='-1'])"
        )).filter((element) => element.getClientRects().length > 0);
        if (!focusable.length) return;
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        if (event.shiftKey && document.activeElement === first) {
            event.preventDefault();
            last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
        }
    });
    mobileLayout.addEventListener("change", () => setDrawer(false, false));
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
