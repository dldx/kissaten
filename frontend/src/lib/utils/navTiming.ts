import { isDebugEnabled } from "./debugLog";

/**
 * Times the steps of a page change and logs one summary per navigation.
 * Off unless `localStorage["kissaten:debug"]` includes "nav" (see debugLog).
 *
 * Steps, in order:
 * - input:       the tap/back press waited for the main thread
 * - load:        the new page's load() ran (network)
 * - capture old: the browser snapshotted the old page for the view transition
 * - render:      the new page was rendered (including a restored search list)
 * - capture new: the browser snapshotted the new page
 * - animate:     the transition itself ran (its CSS lasts 300 ms; more is lag)
 */
type Navigation = {
	label: string;
	start: number;
	marks: [name: string, at: number][];
	info: Record<string, unknown>;
	frames: number[];
	stopFrames: () => void;
};

let current: Navigation | null = null;

/** Start timing. `event` is the click/popstate event that triggered the navigation. */
export function navStart(label: string, event?: Event): void {
	current?.stopFrames();
	current = null;
	if (!isDebugEnabled("nav")) return;

	const now = performance.now();
	const nav: Navigation = {
		label,
		start: event && event.timeStamp > 0 && event.timeStamp <= now ? event.timeStamp : now,
		marks: [["input", now]],
		info: {},
		frames: [],
		stopFrames: () => cancelAnimationFrame(raf),
	};
	let last = now;
	const onFrame = (at: number) => {
		nav.frames.push(at - last);
		last = at;
		raf = requestAnimationFrame(onFrame);
	};
	let raf = requestAnimationFrame(onFrame);
	current = nav;
}

/** Record that a step has just finished. */
export function navMark(name: string, info: Record<string, unknown> = {}): void {
	if (!current) return;
	current.marks.push([name, performance.now()]);
	Object.assign(current.info, info);
}

/** Finish timing and log the summary. */
export function navEnd(name: string, info: Record<string, unknown> = {}): void {
	const nav = current;
	if (!nav) return;
	navMark(name, info);
	nav.stopFrames();
	current = null;

	let previous = nav.start;
	const steps = nav.marks.map(([step, at]) => {
		const took = Math.round(at - previous);
		previous = at;
		return `${step} ${took}`;
	});
	const details = {
		...nav.info,
		frames: nav.frames.length,
		longestFrame: Math.round(Math.max(0, ...nav.frames)),
	};
	console.debug(
		`[nav] ${nav.label}: ${Math.round(previous - nav.start)} ms = ${steps.join(" | ")}`,
		JSON.stringify(details),
	);
}

/** Number of elements the view transition will snapshot and animate separately. */
export function countTransitionImages(): number {
	if (!current) return 0;
	return [...document.querySelectorAll<HTMLElement>('[style*="view-transition-name"]')].filter(
		(el) => getComputedStyle(el).viewTransitionName !== "none",
	).length;
}
