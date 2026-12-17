import { SvelteMap } from "svelte/reactivity";

/**
 * The bean images loaded so far in this tab, by bean path (see
 * `api.getBeanUrlPath`). The bean page shows the file a card already loaded, at
 * the right height, until its own larger file is ready.
 */
export interface BeanImagePreview {
	/** The loaded file, or null for inline images, which need no preview. */
	src: string | null;
	/** Width / height. */
	ratio: number;
}

const previews = new SvelteMap<string, BeanImagePreview>();

/** Record a loaded image. The latest one wins: it is the likeliest to still be in memory. */
export function rememberBeanImage(
	path: string,
	image: Pick<HTMLImageElement, "src" | "currentSrc" | "naturalWidth" | "naturalHeight">,
): void {
	const { naturalWidth, naturalHeight } = image;
	if (!path || !naturalWidth || !naturalHeight) return;
	const src = image.currentSrc || image.src;
	previews.set(path, {
		src: /^(data|blob):/.test(src) ? null : src,
		ratio: naturalWidth / naturalHeight,
	});
}

export function getBeanImagePreview(path: string): BeanImagePreview | null {
	return previews.get(path) ?? null;
}
