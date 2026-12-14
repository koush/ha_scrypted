// Lovelace resource for the Scrypted NVR cards. Their script and stylesheet
// come through the proxy, which needs a session first, so this loads them
// once it has one rather than having Home Assistant load them directly.
import { ensureSession } from "./session.js";

const assets = new URL("endpoint/@scrypted/nvr/assets/", import.meta.url);

await ensureSession();

const stylesheet = document.createElement("link");
stylesheet.rel = "stylesheet";
stylesheet.href = new URL("web-components.css", assets).href;
document.head.appendChild(stylesheet);

await import(new URL("web-components.js", assets).href);
