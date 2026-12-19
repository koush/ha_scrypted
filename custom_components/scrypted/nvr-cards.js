// Lovelace resource for the Scrypted NVR cards. Their script and stylesheet
// come through the proxy, which needs a session first, so this loads them
// once it has one rather than having Home Assistant load them directly.
import { ensureSession } from "./session.js";

const assets = new URL("endpoint/@scrypted/nvr/assets/", import.meta.url);

// The stylesheet is built with Vuetify and carries its page-wide reset (html,
// body, :root, * and bare elements, plus scroll locks on html). Linked into
// Home Assistant's page, that resets the dashboard's scroll position whenever
// a dialog opens and restyles Home Assistant itself. The cards render inside
// shadow roots, which get their own copy of it; the page only needs it for
// Vuetify overlays (the clip pop-up), which render into .v-overlay-container.
// So rules aimed at the page are scoped to that container, :root keeps only
// its custom properties, and the html scroll locks are dropped.
//
// This works on the text by splitting at "}", which relies on the minified
// stylesheet having no braces inside strings or comments.
const SCOPE = ".v-overlay-container";
const GLOBAL_SELECTOR =
    /^(\*|html|body|:root|:before|:after|::before|::after|a|abbr|b|strong|button|input|select|textarea|optgroup|img|svg|video|audio|canvas|iframe|table|th|td|h[1-6]|p|ul|ol|li|hr|small|sub|sup|code|kbd|pre|samp|legend|fieldset|progress|summary|details|template|\[hidden\]|\[type[^\]]*\])(?=$|[\s:>\[.,~+(])/;
const DROPPED_SELECTOR = /^html\.(v-overlay-scroll-blocked|overflow-y-hidden)$/;
// Marks a rule removed whole, so that its closing brace goes with it: a stray
// "}" would make the browser drop the rule after it.
const REMOVED = "\u0000";

function scopeSelector(selector) {
    selector = selector.trim();
    if (!GLOBAL_SELECTOR.test(selector)) return selector;
    selector = selector.replace(/^(html|body|:root)(?=$|[\s:\[.])/, "").trim();
    if (!selector) return SCOPE;
    return `${SCOPE} ${selector.replace(/^(html|body)\s+/, "")}`;
}

function scopeStylesheet(css) {
    const out = [];
    for (const part of css.split("}")) {
        const open = part.lastIndexOf("{");
        if (open < 0) {
            out.push(part);
            continue;
        }
        const body = part.slice(open + 1);
        // Whatever precedes the selector: earlier at-rule preludes such as
        // "@media (...) {", or the end of a statement such as "@charset ...;".
        const [, head, rawSelector] = part.slice(0, open).match(/^([\s\S]*?)([^{};@]*)$/);
        const selector = rawSelector.trim();
        if (!selector || !selector.split(",").some((s) => GLOBAL_SELECTOR.test(s.trim()))) {
            out.push(part);
            continue;
        }
        if (DROPPED_SELECTOR.test(selector)) {
            out.push(head + REMOVED);
            continue;
        }
        if (selector === ":root") {
            // The cards read custom properties such as
            // --v-theme-overlay-multiplier from :root.
            const declarations = body.split(";").filter((d) => d.trim());
            const properties = declarations.filter((d) => d.trim().startsWith("--"));
            const rest = declarations.filter((d) => !d.trim().startsWith("--"));
            const rules = [];
            if (properties.length) rules.push(`:root{${properties.join(";")}`);
            if (rest.length) rules.push(`${SCOPE}{${rest.join(";")}`);
            out.push(head + (rules.length ? rules.join("}") : REMOVED));
            continue;
        }
        const scoped = selector.split(",").map(scopeSelector).join(",");
        const scopedBody = /^(html|body)$/.test(selector)
            ? body.replace(/overflow(-x|-y)?\s*:\s*[^;}]+;?/g, "")
            : body;
        out.push(`${head}${scoped}{${scopedBody}`);
    }
    return out.join("}").split(`${REMOVED}}`).join("").split(REMOVED).join("");
}

async function addStylesheet() {
    const response = await fetch(new URL("web-components.css", assets));
    // Leave the cards without the page copy rather than not load them at all.
    if (!response.ok) throw new Error(`HTTP ${response.status} fetching web-components.css`);
    const css = scopeStylesheet(await response.text())
        // Now inline, relative URLs such as the fonts' ../fonts/... would
        // resolve against the page; point them at the assets instead.
        .replace(
            /url\((['"]?)(?!data:|https?:|\/|#)([^'")]+)\1\)/g,
            (_, quote, url) => `url(${quote}${new URL(url, assets).href}${quote})`,
        );
    const style = document.createElement("style");
    style.id = "scrypted-nvr-scoped-css";
    style.textContent = css;
    document.head.appendChild(style);
}

await ensureSession();

try {
    await addStylesheet();
} catch (e) {
    console.warn("Scrypted NVR cards: could not add the scoped stylesheet", e);
}

await import(new URL("web-components.js", assets).href);
