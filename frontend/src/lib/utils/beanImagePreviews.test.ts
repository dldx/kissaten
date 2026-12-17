import { describe, expect, it } from 'vitest';
import { getBeanImagePreview, rememberBeanImage } from './beanImagePreviews';

const image = (currentSrc: string, naturalWidth: number, naturalHeight: number) => ({
	src: 'fallback.webp',
	currentSrc,
	naturalWidth,
	naturalHeight,
});

describe('bean image previews', () => {
	it('returns null for a bean whose image has not loaded', () => {
		expect(getBeanImagePreview('/foo/unseen')).toBeNull();
	});

	it('remembers the file that was shown and its shape', () => {
		rememberBeanImage('/foo/bar', image('bar.w800.webp', 400, 500));
		expect(getBeanImagePreview('/foo/bar')).toEqual({ src: 'bar.w800.webp', ratio: 0.8 });
	});

	it('keeps the most recently loaded file', () => {
		rememberBeanImage('/foo/twice', image('a.w1200.webp', 1200, 1200));
		rememberBeanImage('/foo/twice', image('a.w400.webp', 400, 400));
		expect(getBeanImagePreview('/foo/twice')?.src).toBe('a.w400.webp');
	});

	it('uses src when the browser reports no currentSrc', () => {
		rememberBeanImage('/foo/src', image('', 100, 100));
		expect(getBeanImagePreview('/foo/src')?.src).toBe('fallback.webp');
	});

	it('keeps only the shape of inline images', () => {
		rememberBeanImage('/custom/inline', image('data:image/png;base64,AAAA', 300, 200));
		expect(getBeanImagePreview('/custom/inline')).toEqual({ src: null, ratio: 1.5 });
	});

	it('ignores images without a size or a path', () => {
		rememberBeanImage('/foo/empty', image('empty.webp', 0, 0));
		expect(getBeanImagePreview('/foo/empty')).toBeNull();
		rememberBeanImage('', image('x.webp', 10, 10));
		expect(getBeanImagePreview('')).toBeNull();
	});
});
