// Keeps this browser's session for the Scrypted proxy alive. The panel iframe,
// the NVR cards and their media are fetched by the browser, which can't send
// Home Assistant's bearer token, so an authenticated call sets an HttpOnly
// cookie that the proxy accepts instead (see http.ScryptedSessions). It
// expires after 15 minutes unless refreshed.
//
// Each entry serves this module from its own URL, so a page can hold several
// copies of it; the state lives on window so they share one session.
const REFRESH_MS = 5 * 60 * 1000;

async function homeAssistant() {
    for (;;) {
        const hass = document.querySelector("home-assistant")?.hass;
        if (hass?.callApi) return hass;
        await new Promise((resolve) => setTimeout(resolve, 100));
    }
}

function refresh(state, hass) {
    state.ready = (async () => {
        await (hass ?? (await homeAssistant())).callApi("POST", "__DOMAIN___session");
    })().catch((err) => {
        // Let the next caller try again rather than reuse the failure.
        state.ready = undefined;
        throw err;
    });
    return state.ready;
}

export function ensureSession(hass) {
    const state = (window.__scryptedProxySession ??= {});
    if (!state.timer) {
        state.timer = setInterval(() => refresh(state).catch(() => {}), REFRESH_MS);
        // Timers stall while a phone sleeps; the session may have lapsed.
        document.addEventListener("visibilitychange", () => {
            if (document.visibilityState === "visible")
                refresh(state).catch(() => {});
        });
    }
    return state.ready ?? refresh(state, hass);
}
