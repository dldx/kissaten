/**
 * Staggered entrance for the first screenful of a long list, as a CSS
 * animation (tw-animate-css classes).
 *
 * Use this instead of a per-item Svelte `in:scale|global` transition. Svelte's
 * `scale` reads getComputedStyle for every item (a forced style recalc each)
 * and starts one Web Animation per item, which cost seconds on phones for
 * lists of hundreds of items. Items past INTRO_ITEMS render without animation,
 * so long lists settle at once and back-navigation lands on a still grid.
 *
 * Spread the result on each item's wrapper:
 *
 *   <div {...introAnimation(index, !introDone)}>
 *
 * and set `introDone` once the user filters the list, so items that move up
 * into the first INTRO_ITEMS don't replay the animation.
 */
export const INTRO_ITEMS = 24;

const INTRO_CLASS =
	"animate-in fade-in zoom-in fill-mode-backwards duration-400 ease-out motion-reduce:animate-none";

export function introAnimation(
	index: number,
	enabled = true,
	stepMs = 10,
): { class?: string; style?: string } {
	if (!enabled || index >= INTRO_ITEMS) return {};
	return { class: INTRO_CLASS, style: `animation-delay: ${index * stepMs}ms` };
}
