import { command, getRequestEvent, query } from '$app/server';
import { db } from '$lib/server/database';
import { customBeans } from '$lib/server/database/schema';
import { eq, desc, and, gte, isNull, count, asc } from 'drizzle-orm';
import { z } from 'zod';
import { nanoid } from 'nanoid';
import { beanFormSchema } from '$lib/schemas/beanFormSchema';
import { KissatenAPI, type CoffeeBean } from '$lib/api';
import { createHash } from 'node:crypto';
import { env } from '$env/dynamic/private';
import { resolveInternalApiBase } from '$lib/server/internalApi';

function requireAuth() {
	const { locals } = getRequestEvent();
	if (!locals.user) {
		throw new Error('Authentication required. Please sign in to continue.');
	}
	return locals.user;
}

export const extractBeanFromImage = command(z.string(), async (base64Image) => {
	requireAuth();

	// Extract content type and data
	const matches = base64Image.match(/^data:([A-Za-z-+/]+);base64,(.+)$/);
	if (!matches || matches.length !== 3) {
		throw new Error('Invalid image format');
	}

	const contentType = matches[1];
	const imageBuffer = Buffer.from(matches[2], 'base64');
	const blob = new Blob([imageBuffer], { type: contentType });

	const serverApi = new KissatenAPI(resolveInternalApiBase(env));
	const result = await serverApi.extractBeanForSearch(blob);

	if (!result.success || !result.data) {
		throw new Error(result.error || 'Failed to extract bean data');
	}

	return result.data;
});

export const getCustomBeans = query(async () => {
	const { locals } = getRequestEvent();

	// If not authenticated, silently return empty array instead of 500 error
	if (!locals.user) {
		return [];
	}

	const currentUser = locals.user;

	const results = await db
		.select()
		.from(customBeans)
		.where(eq(customBeans.userId, currentUser.id))
		.orderBy(desc(customBeans.updatedAt));

	return results.map(rowToCustomBean).filter(b => b !== null);
});

function rowToCustomBean(row: { id: string; beanData: string }) {
	try {
		const data = JSON.parse(row.beanData) as CoffeeBean;

		// Migrating custom beans: ensure variety_canonical exists for UI consistency
		if (data.origins && data.origins.length > 0) {
			data.origins = data.origins.map(o => ({
				...o,
				variety_canonical: o.variety_canonical || (o.variety ? [o.variety] : [])
			}));
		}

		// Ensure it has its local ID for references
		return {
			...data,
			id: row.id,
			is_custom: true,
			bean_url_path: `/custom/${row.id}`
		};
	} catch (e) {
		console.error(`Failed to parse custom bean data for ${row.id}:`, e);
		return null;
	}
}

/**
 * Bean URL paths of the user's custom beans (same rows and order as
 * getCustomBeans), without the bean data. getCustomBeans() includes base64
 * `image_data`, and a query called from a universal load during SSR is
 * embedded in the page: /tasting was 3.5 MB of HTML, 3.2 MB of it images,
 * just to build a list of paths.
 */
export const getCustomBeanPaths = query(async () => {
	const { locals } = getRequestEvent();
	if (!locals.user) {
		return [];
	}

	const rows = await db
		.select({ id: customBeans.id })
		.from(customBeans)
		.where(eq(customBeans.userId, locals.user.id))
		.orderBy(desc(customBeans.updatedAt));

	return rows.map(row => `/custom/${row.id}`);
});

/** One of the user's custom beans by its `/custom/<id>` path, or null. */
export const getCustomBeanByPath = query(z.string(), async (path) => {
	const { locals } = getRequestEvent();
	if (!locals.user || !path.startsWith('/custom/')) {
		return null;
	}

	const [row] = await db
		.select()
		.from(customBeans)
		.where(and(
			eq(customBeans.userId, locals.user.id),
			eq(customBeans.id, path.slice('/custom/'.length))
		))
		.limit(1);

	return row ? rowToCustomBean(row) : null;
});

export const addCustomBean = command(beanFormSchema, async (data) => {
	const currentUser = requireAuth();

	const id = `custom_${nanoid()}`;

	// Prepare the CoffeeBean object for storage
	const coffeeBean = {
		...data,
		id: id,
		url: data.url || `https://kissaten.app/custom/${id}`,
		bean_url_path: `/custom/${id}`,
		scraped_at: new Date().toISOString(),
		date_added: new Date().toISOString(),
		scraper_version: 'custom-user-submission',
		filename: `custom_${id}.json`,
		in_stock: true,
		score: 0,
		roaster_country_code: data.origins[0]?.country || 'XX',
		image_url: data.image_url || null,
		is_custom: true,
		// Map origins for consistent display in the UI (global vs custom)
		origins: data.origins.map(o => ({
			...o,
			variety_canonical: o.variety ? [o.variety] : []
		}))
	} as unknown as CoffeeBean;

	await db.insert(customBeans).values({
		id,
		userId: currentUser.id,
		beanData: JSON.stringify(coffeeBean),
		updatedAt: new Date(),
	});

	return {
		id,
		bean_url_path: `/custom/${id}`,
		bean: coffeeBean
	};
});

export const deleteCustomBean = command(z.string(), async (id) => {
	const currentUser = requireAuth();

	// Soft delete for sync propagation
	await db.update(customBeans)
		.set({ deletedAt: new Date(), updatedAt: new Date() })
		.where(and(eq(customBeans.id, id), eq(customBeans.userId, currentUser.id)));

	return { success: true };
});

// Schema for custom bean sync data
const customBeanSyncSchema = z.object({
	id: z.string(),
	beanData: z.string(),
	updatedAt: z.number(),
	deletedAt: z.number().nullable().optional()
});

/**
 * Push a batch of custom beans to the server
 */
export const pushCustomBeans = command(z.array(customBeanSyncSchema), async (beans) => {
	const currentUser = requireAuth();

	for (const bean of beans) {
		const existing = await db
			.select()
			.from(customBeans)
			.where(and(
				eq(customBeans.id, bean.id),
				eq(customBeans.userId, currentUser.id)
			))
			.get();

		if (!existing) {
			await db.insert(customBeans).values({
				id: bean.id,
				userId: currentUser.id,
				beanData: bean.beanData,
				updatedAt: new Date(bean.updatedAt),
				deletedAt: bean.deletedAt ? new Date(bean.deletedAt) : null
			});
		} else if (bean.updatedAt > existing.updatedAt.getTime()) {
			await db.update(customBeans)
				.set({
					beanData: bean.beanData,
					updatedAt: new Date(bean.updatedAt),
					deletedAt: bean.deletedAt ? new Date(bean.deletedAt) : null
				})
				.where(eq(customBeans.id, bean.id));
		}
	}
	return { success: true };
});

/**
 * Pull custom beans updated since a specific timestamp
 */
export const pullCustomBeans = query(z.number(), async (since) => {
	const currentUser = requireAuth();

	const results = await db
		.select()
		.from(customBeans)
		.where(and(
			eq(customBeans.userId, currentUser.id),
			gte(customBeans.updatedAt, new Date(since))
		))
		.orderBy(desc(customBeans.updatedAt));

	return results.map(row => ({
		id: row.id,
		data: row.beanData,
		updatedAt: row.updatedAt.getTime(),
		deletedAt: row.deletedAt ? row.deletedAt.getTime() : null
	}));
});

/**
 * Count of the user's non-deleted custom beans. Cheap index-only query used
 * for sync consistency verification.
 */
export const getCustomBeansCount = query(async () => {
	const currentUser = requireAuth();
	const [row] = await db
		.select({ c: count() })
		.from(customBeans)
		.where(and(
			eq(customBeans.userId, currentUser.id),
			isNull(customBeans.deletedAt)
		));
	return row?.c ?? 0;
});

/**
 * SHA-256 digest over the (syncId, updatedAt) of every non-deleted custom bean
 * owned by the user, sorted by syncId so the result is identical to what the
 * client computes. Used to detect sync drift without downloading the full payload.
 */
export const getCustomBeansDigest = query(async () => {
	const currentUser = requireAuth();
	const rows = await db
		.select({ id: customBeans.id, updatedAt: customBeans.updatedAt })
		.from(customBeans)
		.where(and(
			eq(customBeans.userId, currentUser.id),
			isNull(customBeans.deletedAt)
		))
		.orderBy(asc(customBeans.id));

	const joined = rows.map(r => `${r.id}:${r.updatedAt.getTime()}`).join('|');
	return createHash('sha256').update(joined).digest('hex');
});
