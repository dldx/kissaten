import { browser } from "$app/environment";

const DEBUG_FLAG = "kissaten:debug";
const SCROLL_TAG = "scroll";

/**
 * Runtime-gated debug logging.
 *
 * Disabled by default. To toggle on (in development or production), list the
 * topics to log:
 *   localStorage.setItem("kissaten:debug", "scroll")     // infinite scroll
 *   localStorage.setItem("kissaten:debug", "nav")        // page-change timings
 *   localStorage.setItem("kissaten:debug", "scroll,nav")
 *
 * To toggle off:
 *   localStorage.removeItem("kissaten:debug")
 */
export function isDebugEnabled(topic: string): boolean {
	if (!browser) return false;
	try {
		const raw = localStorage.getItem(DEBUG_FLAG);
		return raw?.split(",").map((s) => s.trim()).includes(topic) ?? false;
	} catch {
		return false;
	}
}

function isScrollDebugEnabled(): boolean {
	return isDebugEnabled(SCROLL_TAG);
}

export function debugLog(tag: string, ...args: unknown[]): void {
	if (!isScrollDebugEnabled()) return;
	console.debug(`[${tag}]`, ...args);
}

export function debugWarn(tag: string, ...args: unknown[]): void {
	if (!isScrollDebugEnabled()) return;
	console.warn(`[${tag}]`, ...args);
}
