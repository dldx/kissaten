// The view transition started for the current navigation (see the main
// layout's onNavigate), so pages can wait for it to end.
let current: ViewTransition | null = null;

export function trackViewTransition(transition: ViewTransition): void {
	current = transition;
	const clear = () => {
		if (current === transition) current = null;
	};
	transition.finished.then(clear, clear);
}

/** Resolves once the running view transition, if any, has finished or been skipped. */
export function viewTransitionSettled(): Promise<void> {
	return current ? current.finished.then(noop, noop) : Promise.resolve();
}

function noop() {}

/**
 * Give the image of the bean being opened, and of the bean being left, its own
 * `view-transition-name` so it morphs between the list and the bean page.
 *
 * Only those images are named, and only while on screen: the browser snapshots
 * and animates every named element separately, off-screen ones included. Naming
 * all images in a list of 100 cards froze phones for several seconds.
 *
 * Call it on the old page before the transition starts, then again once the
 * new page has rendered and scrolled. Returns a function that clears the names.
 */
export function nameBeanImages(fromPath?: string, toPath?: string): () => void {
	const named: HTMLElement[] = [];
	const from = beanPath(fromPath);
	const to = beanPath(toPath);
	if (from !== to) {
		nameVisibleImage(from, "bean-image-from", named);
		nameVisibleImage(to, "bean-image-to", named);
	}
	return () => {
		for (const el of named) el.style.removeProperty("view-transition-name");
	};
}

// "/roasters/<roaster>/<bean>" -> "/<roaster>/<bean>" (a bean's bean_url_path)
function beanPath(pathname?: string): string | null {
	const match = pathname?.match(/^\/roasters(\/[^/]+\/[^/]+)\/?$/);
	if (!match) return null;
	try {
		return decodeURIComponent(match[1]);
	} catch {
		return match[1];
	}
}

function nameVisibleImage(path: string | null, name: string, named: HTMLElement[]): void {
	if (!path) return;
	// A bean can be listed twice on a page, but a name may be used only once.
	for (const el of document.querySelectorAll<HTMLElement>("[data-bean-image]")) {
		if (el.dataset.beanImage !== path) continue;
		const { top, bottom, width } = el.getBoundingClientRect();
		if (width === 0 || bottom <= 0 || top >= window.innerHeight) continue;
		el.style.setProperty("view-transition-name", name);
		named.push(el);
		return;
	}
}
