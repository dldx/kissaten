<script lang="ts">
	import * as Command from "$lib/components/ui/command";
	import { Button } from "$lib/components/ui/button";
	import { cn, resizeImage } from "$lib/utils";
	import { Search, Loader2, X, Star, History, Sparkles, Camera, Image as ImageIcon } from "lucide-svelte";
	import * as Dialog from "$lib/components/ui/dialog";
	import { onMount, type Snippet } from "svelte";
	import { browser } from "$app/environment";
	import { slide } from "svelte/transition";
	import { api, type CoffeeBean } from "$lib/api";
	import {
		getRecentlyViewedBeans,
		getAllLocalCustomBeans,
		getBeanActivity,
		type BeanActivity
	} from "$lib/db/localdb";
	import { formatRelativeAge } from "$lib/utils/history";
	import { pushState } from "$app/navigation";
	import { page as pageState } from "$app/state";
	import CoffeeBeanCard from "../CoffeeBeanCard.svelte";
	import CoffeeBeanTile from "./CoffeeBeanTile.svelte";
	import * as Tooltip from "$lib/components/ui/tooltip";
	import { getCustomBeans, deleteCustomBean } from "$lib/api/custom_beans.remote";
	import { runGlobalSync } from "$lib/sync/syncManager.svelte";
	import { getUserWithoutRedirect } from "$lib/api/auth.remote";
	import AddBeanForm from "./AddBeanForm.svelte";
	import ImageCapture from "$lib/components/ui/ImageCapture.svelte";
	import { Plus, Trash2 } from "lucide-svelte";

	interface Props {
		/** The bean_url_path of the selected bean */
		value: string | null | undefined;
		/** The bean name */
		beanName?: string | null | undefined;
		/** The roaster name */
		roasterName?: string | null | undefined;
		/** The human-readable name/label of the bean (for backward compatibility if needed) */
		beanLabel?: string | null | undefined;
		/** The full selected bean object */
		selectedBean?: CoffeeBean | null;
		/** List of bean_url_paths that the user has saved (passed from page load) */
		savedBeanPaths?: string[];
		/** Enable AI smart image search — shows a camera button in the search input */
		enableImageSearch?: boolean;
		/** Pre-loaded country list from layout data, used for origin code → name resolution in image search */
		originOptions?: { value: string; text: string }[];
		/** When true, the empty-query list is grouped into Recently Brewed / Recently Viewed / Saved sections */
		groupSuggestionsByActivity?: boolean;
	}

	let {
		value = $bindable(null),
		beanName = $bindable(null),
		roasterName = $bindable(null),
		beanLabel = $bindable(null),
		selectedBean = $bindable(null),
		savedBeanPaths = [],
		enableImageSearch = false,
		originOptions = [],
		groupSuggestionsByActivity = false
	}: Props = $props();

	let currentUser = $state<any>(null);

	let open = $state(false);
	let viewportWidth = $state(browser ? window.innerWidth : 1024);
	let tooltipSide: "bottom" | "right" = $derived(viewportWidth < 1024 ? "bottom" : "right");
	// Hover-card tooltips are CSS-hidden below `sm`, so don't mount a Tooltip.Root
	// per item on phones: it is pure overhead there.
	let showBeanTooltips = $derived(viewportWidth >= 640);
	let searchQuery = $state("");
	let isLoading = $state(false);
	let apiResults = $state<CoffeeBean[]>([]);
	let localSuggestions = $state<CoffeeBean[]>([]);
	// beanUrlPath → activity summary (last brewed / tasted / viewed + rehydrated bean)
	let beanActivity = $state<Map<string, BeanActivity>>(new Map());
	let lastParsedParams = $state<any>(null);
	let currentPage = $state(1);
	let hasNextPage = $state(false);

	let isSearchOpen = $derived(open || (!!pageState.state?.searchOpenId && window.innerWidth < 640));

	let savedPage = $state(1);
	// Empty-query grouped sections render SECTION_PAGE_SIZE × sectionPage beans
	// each; scrolling near the bottom bumps sectionPage. Rendering every local
	// suggestion at once (600+ for an active user) froze the page for seconds
	// on phones.
	const SECTION_PAGE_SIZE = 5;
	let sectionPage = $state(1);
	let hasMoreSaved = $derived(savedBeanPaths.length > savedPage * 10);

	let isMoreLoading = $state(false);
	let searchTimeout: ReturnType<typeof setTimeout>;

	let listContainer = $state<HTMLDivElement | null>(null);
	let listValue = $state("");
	let containerRef = $state<HTMLDivElement | null>(null);

	// Image search state
	let imageFile = $state<File | null>(null);
	let imagePreview = $state<string | null>(null);
	let imageLoading = $state(false);

	// Add Bean Dialog state
	let showAddBeanDialog = $state(false);
	let addBeanInitialData = $state<Partial<CoffeeBean> | null>(null);

	// Sync state with history for mobile "go back" behavior
	$effect(() => {
		const isMobile = window.innerWidth < 640;
		const historyId = (pageState.state as any)?.searchOpenId;

		// When opening on mobile, push state if not already there
		if (isMobile && open && !historyId) {
			const newId = Math.random().toString(36).substring(7);
			pushState("", { ...pageState.state, searchOpenId: newId });
			// Once pushed, we rely on page.state.searchOpenId
			open = false;
		}
	});

	$effect(() => {
		function handleClickOutside(e: MouseEvent) {
			if (containerRef && !containerRef.contains(e.target as Node)) {
				handleClose();
			}
		}
		document.addEventListener('mousedown', handleClickOutside);
		return () => document.removeEventListener('mousedown', handleClickOutside);
	});

	onMount(async () => {
		console.log(`[BeanSearchCombobox] onMount. value: ${value}`);
		isLoading = true;

		// Fetch auth state once on mount
		try {
			currentUser = await getUserWithoutRedirect();
		} catch { /* guest user */ }

		try {
			// If we have a value but no selectedBean, try to fetch it
			if (value && !selectedBean) {
				const res = await api.searchBeansByPaths([value]);
				if (res.success && res.data && res.data.length > 0) {
					console.log(`[BeanSearchCombobox] Fetched selectedBean: ${res.data[0].name}`);
					selectedBean = res.data[0];
				}
			}

			// 1. Get recently viewed
			const recent = await getRecentlyViewedBeans();
			const recentBeans = recent.slice(0, 10).map((r) => r.beanData);
			console.log(`[BeanSearchCombobox] Recently viewed count: ${recentBeans.length}`);

			// 2. Get custom private beans from local mirror for offline support
			let customPrivateBeans: CoffeeBean[] = [];
			try {
				const localCustom = await getAllLocalCustomBeans();
				customPrivateBeans = localCustom.map(c => c.beanData);
				console.log(`[BeanSearchCombobox] Custom private beans (local) count: ${customPrivateBeans.length}`);
			} catch (e) {
				console.error("[BeanSearchCombobox] Failed to fetch local custom beans:", e);
			}

			// 3. Get the activity map (last brewed / tasted / viewed per bean) for ranking + captions
			try {
				beanActivity = await getBeanActivity();
			} catch (e) {
				console.error("[BeanSearchCombobox] Failed to load bean activity:", e);
			}
			// Beans with recorded brews/tastings that aren't in the recently-viewed list
			const activityBeans = [...beanActivity.values()]
				.map(a => a.bean)
				.filter((b): b is CoffeeBean => !!b);

			// Deduplicate by URL path (custom first, then recent, then activity-only beans)
			const seen = new Set<string>();
			localSuggestions = [...customPrivateBeans, ...recentBeans, ...activityBeans].filter((b) => {
				const path = b.bean_url_path || api.getBeanUrlPath(b);
				if (!path || seen.has(path)) return false;
				seen.add(path);
				return true;
			});

			// Recipes only store the bean path, so beans that were brewed but never
			// viewed/tasted/saved have no cached bean data. Fetch them so the
			// "Recently Brewed" section is complete.
			const brewedPathsMissingData = [...beanActivity.entries()]
				.filter(([path, a]) => !!a.lastBrewedAt && !a.bean && !seen.has(path) && path !== "custom" && !path.startsWith("/custom/"))
				.map(([path]) => path);
			if (groupSuggestionsByActivity && brewedPathsMissingData.length > 0) {
				try {
					const brewedRes = await api.searchBeansByPaths(brewedPathsMissingData.slice(0, 20));
					if (brewedRes.success && brewedRes.data) {
						const existingPaths = new Set(
							localSuggestions
								.map((b) => b.bean_url_path || api.getBeanUrlPath(b))
								.filter(Boolean)
						);
						const extraBrewed = brewedRes.data.filter((b) => {
							const path = b.bean_url_path || api.getBeanUrlPath(b);
							return !!path && !existingPaths.has(path);
						});
						localSuggestions = [...localSuggestions, ...extraBrewed];
					}
				} catch (e) {
					console.error("[BeanSearchCombobox] Failed to fetch brewed bean details:", e);
				}
			}
			console.log(`[BeanSearchCombobox] Initial localSuggestions: ${localSuggestions.length}`);
		} finally {
			isLoading = false;
		}
	});

	// Reactively fetch saved beans whenever savedBeanPaths changes
	$effect(() => {
		if (savedBeanPaths.length === 0) return;

		console.log(`[BeanSearchCombobox] savedBeanPaths updated: count ${savedBeanPaths.length}`);

		(async () => {
			try {
				console.log(`[BeanSearchCombobox] Fetching saved beans for paths:`, savedBeanPaths.slice(0, 10));
				const savedRes = await api.searchBeansByPaths(savedBeanPaths.slice(0, 10));

				if (savedRes.success && savedRes.data) {
					const savedBeans = savedRes.data;
					console.log(`[BeanSearchCombobox] Successfully fetched saved beans: ${savedBeans.length}`);

					// Merge with existing suggestions and deduplicate
					const combined = [...localSuggestions, ...savedBeans];
					const seen = new Set<string>();
					localSuggestions = combined.filter((b) => {
						const path = b.bean_url_path || api.getBeanUrlPath(b);
						if (seen.has(path)) return false;
						seen.add(path);
						return true;
					});
					console.log(`[BeanSearchCombobox] Updated localSuggestions (deduplicated): ${localSuggestions.length}`);
				} else {
					console.warn(`[BeanSearchCombobox] Failed to fetch saved beans:`, savedRes.error);
				}
			} catch (err) {
				console.error(`[BeanSearchCombobox] Error in saved beans effect:`, err);
			}
		})();
	});

	async function handleSearch(query: string) {
		searchQuery = query;
		clearTimeout(searchTimeout);

		if (query.trim().length < 2) {
			apiResults = [];
			currentPage = 1;
			hasNextPage = false;
			return;
		}

		console.log(`[BeanSearchCombobox] Triggering FTS search for: ${query}`);
		searchTimeout = setTimeout(async () => {
			isLoading = true;
			currentPage = 1;
			try {
				const res = await api.search({
					fts_query: query,
					per_page: 20,
					page: 1,
					sort_by: 'relevance'
				});

				console.log(`[BeanSearchCombobox] FTS results received:`, res.data?.length);
				if (res.success && res.data) {
					apiResults = res.data;
					hasNextPage = res.pagination?.has_next ?? false;
					lastParsedParams = { fts_query: query };
				}
			} catch (err) {
				console.error(`[BeanSearchCombobox] FTS search error:`, err);
			} finally {
				isLoading = false;
			}
		}, 600); // Shorter debounce for FTS
	}

	async function loadMore() {
		if (isMoreLoading) return;

		const hasMore = hasNextPage || hasMoreSaved;
		if (!hasMore) return;

		// If there is no active search (text or image), only paginate saved beans
		if (!searchQuery && !imagePreview && !hasMoreSaved) return;

		// If text searching, we need at least one source to have more data
		if (searchQuery && !hasNextPage && !hasMoreSaved) return;

		isMoreLoading = true;

		try {
			// Handle more saved beans if they exist
			if (hasMoreSaved) {
				const nextSavedPage = savedPage + 1;
				const pathsToFetch = savedBeanPaths.slice(savedPage * 10, nextSavedPage * 10);
				console.log(`[BeanSearchCombobox] Loading more saved beans:`, pathsToFetch);

				const savedRes = await api.searchBeansByPaths(pathsToFetch);
				if (savedRes.success && savedRes.data) {
					const combined = [...localSuggestions, ...savedRes.data];
					const seen = new Set<string>();
					localSuggestions = combined.filter((b) => {
						const path = b.bean_url_path || api.getBeanUrlPath(b);
						if (seen.has(path)) return false;
						seen.add(path);
						return true;
					});
					savedPage = nextSavedPage;
				}
			}

			// Handle more API results if they exist
			if (hasNextPage) {
				const nextPage = currentPage + 1;
				// Use the cached parameters if available, otherwise fallback to query
				let searchParams = lastParsedParams || { query: searchQuery };

				console.log(`[BeanSearchCombobox] Loading more API results with params:`, searchParams, `page: ${nextPage}`);

				const res = await api.search({
					...searchParams,
					per_page: 20,
					page: nextPage,
					sort_by: searchParams.fts_query ? 'relevance' : undefined
				});
				if (res.success && res.data) {
					apiResults = [...apiResults, ...res.data];
					currentPage = nextPage;
					hasNextPage = res.pagination?.has_next ?? false;
				}
			}
		} catch (err) {
			console.error(`[BeanSearchCombobox] Load more error:`, err);
		} finally {
			isMoreLoading = false;
		}
	}

	function handleScroll(e: Event) {
		const target = e.currentTarget as HTMLElement;
		const threshold = 100; // px from bottom
		if (target.scrollHeight - target.scrollTop - target.clientHeight >= threshold) return;
		if (groupedSuggestions.hasMore) {
			sectionPage += 1;
		}
		if ((hasNextPage || hasMoreSaved) && !isMoreLoading) {
			loadMore();
		}
	}

	async function onImageSelected(resized: File, base64: string) {
		imagePreview = base64;
		imageFile = resized;
		searchQuery = '';
		apiResults = [];
		clearTimeout(searchTimeout);
		await performImageSearch(resized);
	}

	async function performImageSearch(file: File) {
		isLoading = true;
		imageLoading = true;
		open = true;
		let extractionResult: { success: boolean; data?: CoffeeBean; error?: string; rateLimited?: boolean; rateLimitResetAt?: string | null } | null = null;
		try {
			extractionResult = await api.extractBeanForSearch(file);
			const countryMap = new Map<string, string>(
				originOptions.map(o => [o.value.toUpperCase(), o.text])
			);
			if (extractionResult.success && extractionResult.data) {
				const b = extractionResult.data;
				// Compile origins for search text
				const originParts: string[] = [];
				if (b.origins && Array.isArray(b.origins)) {
					for (const origin of b.origins) {
						if (origin.country) {
							const name = countryMap.get(origin.country.toUpperCase()) ?? origin.country;
							originParts.push(name);
						}
						if (origin.region) originParts.push(origin.region);
						if (origin.producer) originParts.push(origin.producer);
						if (origin.farm) originParts.push(origin.farm);
						if (origin.process) originParts.push(origin.process);
						if (origin.variety) originParts.push(origin.variety);
					}
				}

				// Tasting notes
				const notes = b.tasting_notes ? b.tasting_notes.map(n => typeof n === 'string' ? n : n.note) : [];

				// Combine all text-based params into a single FTS query string
				const parts: string[] = [
					b.name,
					b.roaster,
					...originParts,
					...notes,
					b.roast_level,
					b.roast_profile,
				].filter((v): v is string => !!v);
				const fts_query = parts.join(' ');
				searchQuery = fts_query;
				const ftsParams = fts_query ? { fts_query, per_page: 20, page: 1, sort_by: 'relevance' as const } : { per_page: 20, page: 1 };
				const res = await api.search(ftsParams);
				if (res.success && res.data) {
					apiResults = res.data;
					hasNextPage = res.pagination?.has_next ?? false;
					lastParsedParams = ftsParams;
					currentPage = 1;
				}
			} else if (extractionResult.rateLimited) {
				console.warn('[BeanSearchCombobox] Image extraction rate limited');
			}
		} catch (err) {
			console.error('[BeanSearchCombobox] Image search error:', err);
		} finally {
			imageLoading = false;
			isLoading = false;
			// Always populate addBeanInitialData if we have extracted data,
			// even if results were found, so manual entry starts pre-filled.
			if (extractionResult?.success && extractionResult.data) {
				const b = extractionResult.data;
				addBeanInitialData = {
					name: b.name || "",
					roaster: b.roaster || "",
					description: b.description || "",
					roast_level: b.roast_level as any,
					roast_profile: b.roast_profile as any,
					price: b.price || undefined,
					weight: b.weight || undefined,
					currency: b.currency || "GBP",
					is_decaf: b.is_decaf || false,
					cupping_score: b.cupping_score || null,
					tasting_notes: b.tasting_notes ? b.tasting_notes.map(n => typeof n === 'string' ? n : n.note) : [],
					origins: b.origins && b.origins.length > 0 ? b.origins.map(o => ({
						country: o.country || "",
						region: o.region || "",
						producer: o.producer || "",
						farm: o.farm || "",
						elevation_min: o.elevation_min || 0,
						elevation_max: o.elevation_max || 0,
						latitude: o.latitude || null,
						longitude: o.longitude || null,
						process: o.process || "",
						variety: o.variety || "",
						harvest_date: o.harvest_date || null,
						fob_price: o.fob_price || null,
						farm_gate_price: o.farm_gate_price || null,
						price_paid_to_producer: o.price_paid_to_producer || null,
						importer_name: o.importer_name || null,
					})) : [{
						country: "",
						region: "",
						producer: "",
						farm: "",
						elevation_min: 0,
						elevation_max: 0,
						latitude: null,
						longitude: null,
						process: "",
						variety: "",
						harvest_date: null,
						fob_price: null,
						farm_gate_price: null,
						price_paid_to_producer: null,
						importer_name: null,
					}],
					image_data: imagePreview as string
				} as any;
			}
		}
	}

	function clearImage() {
		imageFile = null;
		imagePreview = null;
		apiResults = [];
		hasNextPage = false;
		lastParsedParams = null;
		currentPage = 1;
	}

	function clear() {
		value = null;
		beanName = null;
		roasterName = null;
		beanLabel = null;
		selectedBean = null;
	}

	function handleSelect(bean: CoffeeBean) {
		const path = bean.bean_url_path || api.getBeanUrlPath(bean);
		console.log(`[BeanSearchCombobox] handleSelect: path=${path}, name=${bean.name}, roaster=${bean.roaster}`);
		value = path;
		selectedBean = bean;
		beanName = bean.name;
		roasterName = bean.roaster;
		beanLabel = `${bean.name} · ${bean.roaster}`;

		open = false;
		searchQuery = "";
		apiResults = [];
	}

	function handleTooltipContentClick(e: MouseEvent) {
		// Prevent tooltip content from stealing focus or triggering list item select
		e.stopPropagation();
	}

	function handleClose() {
		const isMobile = window.innerWidth < 640;
		const historyId = (pageState.state as any)?.searchOpenId;
		if (isMobile && historyId) {
			window.history.back();
		}
		open = false;
		searchQuery = '';
		apiResults = [];
		sectionPage = 1;
		if (enableImageSearch) clearImage();
	}

	const suggestions = $derived.by(() => {
		const query = searchQuery.trim().toLowerCase();

		// Empty query: sort by latest activity (most recent first); beans with
		// no recorded activity keep their existing relative order (custom first,
		// then the rest). Cap at 15.
		if (!query) {
			return [...localSuggestions]
				.sort((a, b) => {
					const aAct = latestActivity(a.bean_url_path || api.getBeanUrlPath(a));
					const bAct = latestActivity(b.bean_url_path || api.getBeanUrlPath(b));
					if (aAct && bAct) return bAct.ts - aAct.ts;
					if (aAct) return -1;
					if (bAct) return 1;
					return 0;
				})
				.slice(0, 15);
		}

		// Active query: score = matchScore * 2 + recencyScore (see helpers below).
		const now = Date.now();
		return localSuggestions
			.filter((b) => {
				const name = b.name?.toLowerCase() || "";
				const roaster = b.roaster?.toLowerCase() || "";
				const origins = b.origins || [];
				return (
					name.includes(query) ||
					roaster.includes(query) ||
					origins.some(o =>
						(o.country?.toLowerCase() || "").includes(query) ||
						(o.country_full_name?.toLowerCase() || "").includes(query) ||
						(o.process?.toLowerCase() || "").includes(query) ||
						(o.variety?.toLowerCase() || "").includes(query)
					)
				);
			})
			.map((b) => {
				const act = latestActivity(b.bean_url_path || api.getBeanUrlPath(b));
				const ageDays = act ? (now - act.ts) / 86_400_000 : Infinity;
				const recencyScore = act ? Math.max(0, 3 * (1 - ageDays / 14)) : 0;
				return { bean: b, score: textMatchScore(b, query) * 2 + recencyScore };
			})
			.sort((a, b) => b.score - a.score)
			.slice(0, 15)
			.map((s) => s.bean);
	});

	interface SuggestionSection {
		title: string;
		beans: CoffeeBean[];
	}

	/**
	 * Empty-query suggestions grouped by activity, in priority order:
	 * Recently Brewed → Recently Viewed → Saved → anything else. Each bean
	 * appears at most once, in the first group it qualifies for. Each section
	 * shows at most SECTION_PAGE_SIZE × sectionPage beans; `hasMore` is true
	 * when any section was truncated.
	 */
	const groupedSuggestions = $derived.by<{ sections: SuggestionSection[]; hasMore: boolean }>(() => {
		if (!groupSuggestionsByActivity) return { sections: [], hasMore: false };
		if (searchQuery.trim() || imagePreview) return { sections: [], hasMore: false };

		const sectionLimit = SECTION_PAGE_SIZE * sectionPage;
		let hasMore = false;

		const pathOf = (bean: CoffeeBean) => bean.bean_url_path || api.getBeanUrlPath(bean);
		const candidates = localSuggestions
			.map((bean) => ({ bean, path: pathOf(bean) }))
			.filter((entry): entry is { bean: CoffeeBean; path: string } => !!entry.path);

		const used = new Set<string>();
		const sections: SuggestionSection[] = [];

		const addSection = (
			title: string,
			entries: { bean: CoffeeBean; path: string }[]
		) => {
			const beans: CoffeeBean[] = [];
			for (const entry of entries) {
				if (used.has(entry.path)) continue;
				// Claim every qualifying bean, even past the limit, so a bean
				// truncated from an earlier section doesn't resurface in a later one.
				used.add(entry.path);
				if (beans.length < sectionLimit) {
					beans.push(entry.bean);
				} else {
					hasMore = true;
				}
			}
			if (beans.length > 0) sections.push({ title, beans });
		};

		const byActivity = (
			kind: "lastBrewedAt" | "lastViewedAt"
		) =>
			candidates
				.filter((entry) => !!beanActivity.get(entry.path)?.[kind])
				.sort(
					(a, b) =>
						(beanActivity.get(b.path)?.[kind] ?? 0) -
						(beanActivity.get(a.path)?.[kind] ?? 0)
				);

		addSection("Recently Brewed", byActivity("lastBrewedAt"));
		addSection("Recently Viewed", byActivity("lastViewedAt"));

		const savedRank = new Map(savedBeanPaths.map((path, index) => [path, index]));
		const saved = candidates
			.filter((entry) => savedRank.has(entry.path))
			.sort(
				(a, b) =>
					(savedRank.get(a.path) ?? Number.MAX_SAFE_INTEGER) -
					(savedRank.get(b.path) ?? Number.MAX_SAFE_INTEGER)
			);
		addSection("Saved", saved);

		// Remaining beans (mostly tasted-only), most recent activity first.
		const latestTs = new Map(candidates.map((c) => [c.path, latestActivity(c.path)?.ts ?? 0]));
		const more = [...candidates].sort(
			(a, b) => (latestTs.get(b.path) ?? 0) - (latestTs.get(a.path) ?? 0)
		);
		addSection("More", more);

		return { sections, hasMore };
	});

	/**
	 * Latest activity for a bean path, picking the most recent timestamp with
	 * tie-break priority brewed > tasted > viewed. Returns null when there is
	 * no recorded activity.
	 */
	function latestActivity(path: string): { ts: number; kind: 'brewed' | 'tasted' | 'viewed' } | null {
		const entry = beanActivity.get(path);
		if (!entry) return null;
		const candidates: { ts: number; kind: 'brewed' | 'tasted' | 'viewed' }[] = [];
		if (entry.lastBrewedAt) candidates.push({ ts: entry.lastBrewedAt, kind: 'brewed' });
		if (entry.lastTastedAt) candidates.push({ ts: entry.lastTastedAt, kind: 'tasted' });
		if (entry.lastViewedAt) candidates.push({ ts: entry.lastViewedAt, kind: 'viewed' });
		if (candidates.length === 0) return null;
		const priority: Record<'brewed' | 'tasted' | 'viewed', number> = { brewed: 3, tasted: 2, viewed: 1 };
		return candidates.sort((a, b) => {
			if (b.ts !== a.ts) return b.ts - a.ts;
			return priority[b.kind] - priority[a.kind];
		})[0];
	}

	/**
	 * Textual match score for the active query:
	 * 3 = bean name or roaster starts with query,
	 * 2 = name/roaster contains query,
	 * 1 = origin country / varietal / process match,
	 * 0 = no match.
	 */
	function textMatchScore(bean: CoffeeBean, query: string): number {
		const name = bean.name?.toLowerCase() || "";
		const roaster = bean.roaster?.toLowerCase() || "";
		if (name.startsWith(query) || roaster.startsWith(query)) return 3;
		if (name.includes(query) || roaster.includes(query)) return 2;
		const origins = bean.origins || [];
		const originMatch = origins.some(o =>
			(o.country?.toLowerCase() || "").includes(query) ||
			(o.country_full_name?.toLowerCase() || "").includes(query) ||
			(o.process?.toLowerCase() || "").includes(query) ||
			(o.variety?.toLowerCase() || "").includes(query)
		);
		return originMatch ? 1 : 0;
	}
</script>

<svelte:window bind:innerWidth={viewportWidth} />

<div class="w-full min-w-0">
	{#if value}
		<div class="group relative min-w-0">
			<CoffeeBeanTile bean={selectedBean} label={beanLabel} noLink />
			<Button
				variant="ghost"
				size="icon"
				class="top-2 right-2 absolute hover:bg-destructive/10 opacity-40 hover:opacity-100 rounded-full w-7 h-7 hover:text-destructive transition-all shrink-0"
				onclick={clear}
			>
				<X size={14} />
			</Button>
		</div>
	{:else}
		{#if isSearchOpen}
			<div
				class="sm:hidden z-40 fixed inset-0"
				role="presentation"
				onclick={handleClose}
			/>
		{/if}
		<Tooltip.Provider>
			<div class={cn(
				"border border-emerald-500/20 rounded-md focus-within:ring-2 focus-within:ring-primary ring-offset-background focus-within:ring-offset-2 overflow-hidden transition-all",
				isSearchOpen
					? "max-sm:fixed max-sm:inset-x-0 max-sm:top-0 max-sm:z-50 max-sm:rounded-none max-sm:border-x-0 max-sm:border-t-0 relative w-full sm:focus-within:left-0 sm:focus-within:w-full"
					: "relative w-full sm:focus-within:left-0 focus-within:-left-6 sm:focus-within:w-full focus-within:w-[calc(100vw-3rem)]"
			)} bind:this={containerRef}>
				<Command.Root shouldFilter={false} loop={false} class="**:data-[slot=command-input-wrapper]:border-b-0 border-none">
					<div class="relative bg-emerald-50/10 w-full">
						<Command.Input
							placeholder={imagePreview ? "Refine your image search..." : "Search for a bean..."}
							value={searchQuery}
							class={cn("pl-2 border-none focus-visible:ring-0 h-11", enableImageSearch && "pr-10")}
							oninput={(e) => handleSearch(e.currentTarget.value)}
							onfocus={() => (open = true)}
							disabled={imageLoading}
							onkeydown={(e) => {
								if (e.key === 'Escape') {
									handleClose();
								}
							}}
							iconClass={"invisible" /* Hide default icon since we have a custom one */ }
						/>
						<div class="top-1/2 left-3 absolute -translate-y-1/2 pointer-events-none">
							{#if isLoading}
								<Loader2 class="w-4 h-4 text-muted-foreground animate-spin" />
							{:else}
								<Search class="w-4 h-4 text-emerald-500" />
							{/if}
						</div>
						{#if isSearchOpen}
							<button
								type="button"
								onclick={handleClose}
								class="sm:hidden top-1/2 right-3 absolute p-1 -translate-y-1/2"
								aria-label="Close search"
							>
								<X class="w-4 h-4 text-muted-foreground" />
							</button>
						{/if}
						{#if enableImageSearch && !isSearchOpen}
							<div class="top-1/2 right-3 absolute -translate-y-1/2">
								<ImageCapture
									onImageSelected={onImageSelected}
									onClear={clearImage}
									preview={imagePreview}
									loading={imageLoading}
									showClearButton={true}
									class={imagePreview ? "w-7 h-7" : "w-4 h-4 p-0"}
								/>
							</div>
						{/if}
					</div>
					{#if isSearchOpen}
						<div
							transition:slide={{ duration: 200, axis: 'y' }}
							class={cn(
								"z-50 bg-popover border-t transition-all",
								isSearchOpen && "max-sm:h-[calc(100svh-2.75rem)]"
							)}
							role="presentation"
							onmousedown={(e) => e.preventDefault()}
						>
						{#snippet suggestionCommandItem(bean: CoffeeBean, props: Record<string, unknown>)}
							<Command.Item
								{...props}
								value={bean.name + " " + bean.roaster + " " + (bean.bean_url_path || "")}
								onSelect={() => handleSelect(bean)}
								class="group/item relative flex items-center gap-2 p-2 rounded-none w-full"
							>
								<div class="flex-1 min-w-0">
									<CoffeeBeanTile {bean} size="md" noLink class="bg-transparent hover:bg-muted/50 border-none rounded-none w-full p-1.5" />
								</div>
							</Command.Item>
						{/snippet}

						{#snippet resultCommandItem(bean: CoffeeBean, props: Record<string, unknown>)}
							<Command.Item
								{...props}
								value={bean.name + " " + bean.roaster + " " + (bean.bean_url_path || "")}
								onSelect={() => handleSelect(bean)}
								class="p-0 rounded-none w-full"
							>
								<CoffeeBeanTile {bean} size="md" noLink class="bg-transparent hover:bg-muted/50 border-none rounded-none w-full p-1.5" />
							</Command.Item>
						{/snippet}

						<!-- Hover-card tooltip on sm+ screens only; phones get the bare item. -->
						{#snippet withBeanTooltip(bean: CoffeeBean, item: Snippet<[CoffeeBean, Record<string, unknown>]>)}
							{#if showBeanTooltips}
								<Tooltip.Root delayDuration={300}>
									<Tooltip.Trigger>
										{#snippet child({ props })}
											{@render item(bean, props)}
										{/snippet}
									</Tooltip.Trigger>
									<Tooltip.Portal>
										<Tooltip.Content
											side={tooltipSide}
											class="bg-transparent shadow-none p-0 border-none"
											sideOffset={10}
											avoidCollisions={true}
											collisionPadding={12}
											sticky="always"
											onmousedown={handleTooltipContentClick}
										>
											<div class="w-[min(20rem,calc(100vw-1.5rem))] pointer-events-none">
												<CoffeeBeanCard {bean} />
											</div>
										</Tooltip.Content>
									</Tooltip.Portal>
								</Tooltip.Root>
							{:else}
								{@render item(bean, {})}
							{/if}
						{/snippet}

						<Command.List
							onscroll={handleScroll}
							class="max-h-72 max-sm:max-h-full overflow-x-hidden overflow-y-auto scroll-py-3"
							loop={false}
							shouldFilter={false}
							bind:value={listValue}
						>
							<Command.Empty>
								{#if isLoading}
									<div class="flex justify-center items-center py-6">
										<Loader2 size={24} class="text-muted-foreground animate-spin" />
									</div>
							{:else if imagePreview}
								<p class="py-6 text-sm text-center">No results found for this image.</p>
							{:else if searchQuery.trim().length === 0}
								<p class="py-6 text-sm text-center">Type to search for coffee</p>
							{:else}
								<p class="py-6 text-sm text-center">No beans found for "{searchQuery}"</p>
							{/if}
						</Command.Empty>

						<div class="flex justify-between items-center bg-muted/20 px-3 py-2">
							<span class="font-medium text-muted-foreground text-xs uppercase tracking-wider">Results</span>
							<Button
								variant="ghost"
								size="sm"
								class="gap-1.5 hover:bg-primary/10 px-2 border border-primary/20 border-dashed h-7 hover:text-primary text-xs transition-colors"
								onclick={() => {
									if (!currentUser) {
										showAddBeanDialog = true;
									} else {
										// Direct entry if logged in
										showAddBeanDialog = true;
									}
									// If we have a search query, use it as initial name
									if (searchQuery && !imagePreview) {
										addBeanInitialData = { name: searchQuery };
									}
								}}
							>
								<Plus class="w-3 h-3" />
								<span>Add bean</span>
							</Button>
						</div>

						{#if groupedSuggestions.sections.length > 0}
							{#each groupedSuggestions.sections as section}
								<Command.Group heading={section.title} class="[&_[data-command-group-items]]:flex [&_[data-command-group-items]]:flex-col p-0">
									{#each section.beans as bean}
										{@render withBeanTooltip(bean, suggestionCommandItem)}
									{/each}
								</Command.Group>
							{/each}
						{:else if suggestions.length > 0}
							<Command.Group heading="Recently Viewed & Saved" class="[&_[data-command-group-items]]:flex [&_[data-command-group-items]]:flex-col p-0">
								{#each suggestions as bean}
									{@render withBeanTooltip(bean, suggestionCommandItem)}
								{/each}
							</Command.Group>
						{/if}

							{#if apiResults.length > 0}
								<Command.Group heading={imagePreview ? "Image Search Results" : "Search Results"} class="[&_[data-command-group-items]]:flex [&_[data-command-group-items]]:flex-col p-0">
									{#each apiResults as bean}
										{#if !suggestions.some(s => (s.bean_url_path || api.getBeanUrlPath(s)) === (bean.bean_url_path || api.getBeanUrlPath(bean)))}
											{@render withBeanTooltip(bean, resultCommandItem)}
										{/if}
									{/each}
									{#if isMoreLoading}
										<div class="flex justify-center py-4">
											<Loader2 size={20} class="text-muted-foreground animate-spin" />
										</div>
									{/if}
								</Command.Group>
							{/if}
						</Command.List>
						</div>
					{/if}
				</Command.Root>
			</div>

			<Dialog.Root bind:open={showAddBeanDialog}>
				<Dialog.Content class="sm:max-w-2xl max-h-[90vh] overflow-y-auto">
					<Dialog.Header>
						<Dialog.Title>Bring your own beans</Dialog.Title>
						{#if !currentUser}
							<Dialog.Description>
								Please sign in to save custom beans to your private vault.
							</Dialog.Description>
						{/if}
					</Dialog.Header>
					{#if currentUser}
						<AddBeanForm
							initialData={addBeanInitialData}
							onSuccess={async (res) => {
								console.log(`[BeanSearchCombobox] onSuccess called. res:`, res);
								console.log(`[BeanSearchCombobox] Current page.state before close:`, JSON.stringify(pageState.state));
								showAddBeanDialog = false;

								// res is { id, bean_url_path, bean? }
								// We need to fetch the full bean details to populate the UI correctly
								let newBean: CoffeeBean | null = null;
								if (res.bean) {
									newBean = res.bean;
								} else {
									const fetchRes = await api.searchBeansByPaths([res.bean_url_path]);
									if (fetchRes.success && fetchRes.data?.length) {
										newBean = fetchRes.data[0];
									}
								}

								if (newBean) {
									console.log(`[BeanSearchCombobox] Calling handleSelect with bean: ${newBean.name}`);
									handleSelect(newBean);
								} else {
									console.log(`[BeanSearchCombobox] Fallback: setting value=${res.bean_url_path}`);
									value = res.bean_url_path;
									open = false;
									searchQuery = "";
									apiResults = [];
								}
								console.log(`[BeanSearchCombobox] page.state after select:`, JSON.stringify(pageState.state));
							}}
							onCancel={() => (showAddBeanDialog = false)}
						/>
					{:else}
						<div class="flex flex-col justify-center items-center gap-4 py-8">
							<div class="bg-primary/10 p-4 rounded-full">
								<Star class="w-8 h-8 text-primary" />
							</div>
							<p class="px-4 text-muted-foreground text-center">
								Custom beans are stored privately in your vault so you can use them for tastings and reviews.
							</p>
							<Button href="/login" class="w-full sm:w-auto">
								Sign in to continue
							</Button>
						</div>
					{/if}
				</Dialog.Content>
			</Dialog.Root>
		</Tooltip.Provider>
	{/if}
</div>
