<script lang="ts">
	import SearchFilters from "$lib/components/search/SearchFilters.svelte";
	import SearchResults from "$lib/components/search/SearchResults.svelte";
	import { LoaderState } from "$lib/components/infinite-scroll";
	import type { ActionData, PageData, Snapshot } from "./$types";
	import { browser } from "$app/environment";
	import { replaceState } from "$app/navigation";
	import { page } from "$app/state";
	import { tick } from "svelte";
	import { viewTransitionSettled } from "$lib/utils/viewTransition";
	import { searchStore, type SavedSearchResults } from "$lib/stores/search";
	import { debugLog, debugWarn } from "$lib/utils/debugLog";

	interface Props {
		data: PageData;
		form: ActionData;
	}

	let { data, form }: Props = $props();

	// Offline state for the search page: we keep showing the cached results
	// from the last visit, disable load-more, and replace the smart-search CTA
	// with a "requires a connection" note.
	let isOffline = $state(false);
	$effect(() => {
		const update = () => {
			isOffline = typeof navigator !== "undefined" && !navigator.onLine;
		};
		update();
		window.addEventListener("online", update);
		window.addEventListener("offline", update);
		return () => {
			window.removeEventListener("online", update);
			window.removeEventListener("offline", update);
		};
	});

	// Initialize store with server-loaded data.
	// This runs on server and client, ensuring store is populated before render.
	searchStore.set({
		// Data from server
		allResults: data.searchResults,
		metadata: data.metadata,
		totalResults: data.totalResults,
		searchQuery: data.searchParams.searchQuery,
		smartSearchQuery: data.searchParams.smartQuery || "",
		tastingNotesQuery: data.searchParams.tastingNotesQuery || "",
		roasterFilter: data.searchParams.roasterFilter || [],
		roasterLocationFilter: data.searchParams.roasterLocationFilter || [],
		originFilter: data.searchParams.originFilter || [],
		roastLevelFilter: data.searchParams.roastLevelFilter,
		roastProfileFilter: data.searchParams.roastProfileFilter,
		processFilter: data.searchParams.processFilter || "",
		varietyFilter: data.searchParams.varietyFilter || "",
		minPrice: data.searchParams.minPrice,
		maxPrice: data.searchParams.maxPrice,
		minWeight: data.searchParams.minWeight,
		maxWeight: data.searchParams.maxWeight,
		minElevation: data.searchParams.minElevation || "",
		maxElevation: data.searchParams.maxElevation || "",
		minLargeWeight: data.searchParams.minLargeWeight || "",
		regionFilter: data.searchParams.regionFilter || "",
		producerFilter: data.searchParams.producerFilter || "",
		farmFilter: data.searchParams.farmFilter || "",
		inStockOnly: data.searchParams.inStockOnly,
		isTastingKit: data.searchParams.isTastingKit || false,
		isDecaf: data.searchParams.isDecaf,
		isSingleOrigin: data.searchParams.isSingleOrigin,
		tastingNotesOnly: data.searchParams.tastingNotesOnly || false,
		sortBy: data.searchParams.sortBy || "date_added",
		sortOrder: data.searchParams.sortOrder || "random",
		perPage: data.searchParams.perPage,
		smartSearchAvailable: data.smartSearchAvailable,
		smartSearchRateLimited: false,
		rateLimitResetAt: null,
		scrollToTop: false,
		introFrom: data.searchResults.length,

		// Client-side state with default values
		pageNumber: 1,
		error: data.searchError || "",
		smartSearchLoading: false,
	});

	// Going back to the search page re-runs its load, which only returns the
	// first page, and SvelteKit restores the scroll position before calling
	// snapshot.restore. So we save the loaded list and scroll position when
	// leaving, put the list back on return, then scroll there ourselves.
	type SearchSnapshot = {
		search: string;
		pageNumber: number;
		scrollY: number;
		// Only in the in-memory copy (back/forward in the same tab session).
		results?: Omit<SavedSearchResults, "pageNumber">;
	};

	export const snapshot: Snapshot<SearchSnapshot> = {
		capture: () => {
			const persisted: SearchSnapshot = {
				search: page.url.search,
				pageNumber: $searchStore.pageNumber,
				scrollY: Math.round(window.scrollY),
			};
			return {
				...persisted,
				results: {
					allResults: $searchStore.allResults,
					metadata: $searchStore.metadata,
					totalResults: $searchStore.totalResults,
				},
				// SvelteKit also writes snapshots to sessionStorage with
				// JSON.stringify. Leave the beans (~3 KB each) out of that copy;
				// after a reload the pages are fetched again instead.
				toJSON: () => persisted,
			} as SearchSnapshot;
		},
		restore: async (saved) => {
			if (!saved || saved.search !== page.url.search) return;
			debugLog("SearchPage", "snapshot.restore pageNumber=", saved.pageNumber, "scrollY=", saved.scrollY, "inMemory=", !!saved.results);
			if (saved.results) {
				searchStore.restoreResults({ ...saved.results, pageNumber: saved.pageNumber });
			} else if (saved.pageNumber > 1) {
				if (!(await searchStore.restorePages(saved.pageNumber))) return;
			}
			await tick();
			window.scrollTo({ top: saved.scrollY, behavior: "instant" });

			// The view transition from the bean page is still running here. If
			// it is aborted (it times out while a long list renders, or the
			// viewport size changes), the browser resets the scroll position as
			// it ends. Put it back then, unless the user has started scrolling.
			let userScrolled = false;
			const onInput = () => (userScrolled = true);
			const inputEvents = ["wheel", "touchstart", "keydown", "pointerdown"] as const;
			for (const type of inputEvents) window.addEventListener(type, onInput, { passive: true });
			await viewTransitionSettled();
			for (const type of inputEvents) window.removeEventListener(type, onInput);
			if (!userScrolled && Math.round(window.scrollY) !== saved.scrollY) {
				debugLog("SearchPage", "snapshot.restore: scroll was reset to", window.scrollY, "-> re-applying", saved.scrollY);
				window.scrollTo({ top: saved.scrollY, behavior: "instant" });
			}
		},
	};

	// Initialize loader state for infinite scroll
	const loaderState = new LoaderState();
	let showFilters = $state(
		browser
			? window.location.hash === "#advanced-search"
				? true
				: false
			: false,
	);

	// Load more results for infinite scroll
	const loadMore = async () => {
		debugLog("SearchPage", "loadMore: start pageNumber=", $searchStore.pageNumber, "allResults=", $searchStore.allResults.length, "totalResults=", $searchStore.totalResults);
		// Offline: never trigger a (doomed) request; the store guard also
		// catches store-level callers.
		if (typeof navigator !== "undefined" && !navigator.onLine) {
			debugWarn("SearchPage", "loadMore: offline, skipping");
			return;
		}
		try {
			await searchStore.loadMore();
			if ($searchStore.allResults.length >= $searchStore.totalResults) {
				loaderState.complete();
				debugLog("SearchPage", "loadMore: -> complete()", "allResults=", $searchStore.allResults.length, "total=", $searchStore.totalResults);
			} else {
				loaderState.loaded();
				debugLog("SearchPage", "loadMore: -> loaded()", "allResults=", $searchStore.allResults.length, "total=", $searchStore.totalResults);
			}
		} catch (err) {
			console.error("Error loading more results:", err);
			debugWarn("SearchPage", "loadMore: caught error -> loaderState.error()", err);
			loaderState.error();
		}
	};

	$effect(() => {
		if ($searchStore.allResults.length >= $searchStore.totalResults) {
			loaderState.complete();
		} else {
			loaderState.reset();
		}
	});

	$effect(() => {
		if (form?.sharedImage) {
			fetch(form.sharedImage)
				.then((res) => res.blob())
				.then((blob) => {
					const file = new File(
						[blob],
						form.sharedImageName || "shared-image.jpg",
						{
							type: form.sharedImageType || "image/jpeg",
						},
					);
					searchStore.performImageSearch(file, data.userDefaults);
				});
		}
	});

	// Handle service worker cached shared image (client-side resized)
	$effect(() => {
		if (browser) {
			const urlParams = new URLSearchParams(window.location.search);
			const sharedImageKey = urlParams.get('shared-image');

			if (sharedImageKey) {
				console.log('[Search] Found shared-image key:', sharedImageKey);

				// Retrieve image from IndexedDB
				const request = indexedDB.open('SharedImagesDB', 1);

				request.onerror = () => {
					console.error('[Search] Error opening IndexedDB:', request.error);
				};

				request.onsuccess = () => {
					const db = request.result;
					const transaction = db.transaction(['images'], 'readonly');
					const store = transaction.objectStore('images');
					const getRequest = store.get(sharedImageKey);

					getRequest.onsuccess = () => {
						const blob = getRequest.result;
						if (blob) {
							console.log('[Search] Got blob from IndexedDB, size:', blob.size, 'type:', blob.type);
							const file = new File([blob], 'shared-image.jpg', {
								type: 'image/jpeg',
								lastModified: Date.now()
							});

						// Clean up: remove query param
						const newUrl = new URL(window.location.href);
						newUrl.searchParams.delete('shared-image');
						replaceState(newUrl.toString(), {});

							// Perform search
							console.log('[Search] Performing image search with file:', file.name, file.size);
							searchStore.performImageSearch(file, data.userDefaults);

							// Clean up IndexedDB
							const deleteTransaction = db.transaction(['images'], 'readwrite');
							const deleteStore = deleteTransaction.objectStore('images');
							deleteStore.delete(sharedImageKey);
							console.log('[Search] Cleaned up IndexedDB entry');
						} else {
							console.error('[Search] Shared image not found in IndexedDB');
						}
						db.close();
					};

					getRequest.onerror = () => {
						console.error('[Search] Error retrieving image from IndexedDB:', getRequest.error);
						db.close();
					};
				};
			}
		}
	});

	// Check if any filters are applied
	const hasFiltersApplied = $derived(
		!!(
			$searchStore.searchQuery ||
			$searchStore.tastingNotesQuery ||
			$searchStore.roasterFilter.length > 0 ||
			$searchStore.roasterLocationFilter.length > 0 ||
			$searchStore.originFilter.length > 0 ||
			$searchStore.regionFilter ||
			$searchStore.producerFilter ||
			$searchStore.farmFilter ||
			$searchStore.roastLevelFilter ||
			$searchStore.roastProfileFilter ||
			$searchStore.processFilter.length > 0 ||
			$searchStore.varietyFilter.length > 0 ||
			$searchStore.minPrice ||
			$searchStore.maxPrice ||
			$searchStore.minWeight ||
			$searchStore.maxWeight ||
		$searchStore.minElevation ||
		$searchStore.maxElevation ||
		$searchStore.minLargeWeight ||
		$searchStore.inStockOnly ||
		$searchStore.isTastingKit ||
			$searchStore.isDecaf ||
			$searchStore.isSingleOrigin ||
			$searchStore.tastingNotesOnly
		),
	);
</script>

<svelte:head>
	<title>Search Coffee Beans | Kissaten</title>
	<meta
		name="description"
		content="Search and discover coffee beans from roasters worldwide"
	/>
	<meta name="robots" content="noindex,follow" />
	<link rel="canonical" href="https://kissaten.app/search" />
</svelte:head>

<div class="mx-auto px-2 lg:px-4 py-4 lg:py-8 container">
	<div class="flex lg:flex-row flex-col gap-2 lg:gap-8">
		<!-- Mobile title -->
		<h1 class="hidden mb-4 font-bold text-3xl">Coffee Beans</h1>

		<!-- Desktop Sidebar Filters -->
		<div class={showFilters ? "hidden lg:block" : "hidden"}>
			<SearchFilters
				bind:searchQuery={$searchStore.searchQuery}
				bind:tastingNotesQuery={$searchStore.tastingNotesQuery}
				bind:roasterFilter={$searchStore.roasterFilter}
				bind:roasterLocationFilter={$searchStore.roasterLocationFilter}
				bind:originFilter={$searchStore.originFilter}
				bind:roastLevelFilter={$searchStore.roastLevelFilter}
				bind:roastProfileFilter={$searchStore.roastProfileFilter}
				bind:processFilter={$searchStore.processFilter}
				bind:varietyFilter={$searchStore.varietyFilter}
				bind:minPrice={$searchStore.minPrice}
				bind:maxPrice={$searchStore.maxPrice}
				bind:minWeight={$searchStore.minWeight}
				bind:maxWeight={$searchStore.maxWeight}
			bind:minElevation={$searchStore.minElevation}
			bind:maxElevation={$searchStore.maxElevation}
			bind:minLargeWeight={$searchStore.minLargeWeight}
			bind:regionFilter={$searchStore.regionFilter}
			bind:producerFilter={$searchStore.producerFilter}
			bind:farmFilter={$searchStore.farmFilter}
			bind:inStockOnly={$searchStore.inStockOnly}
			bind:isTastingKit={$searchStore.isTastingKit}
			bind:isDecaf={$searchStore.isDecaf}
			bind:isSingleOrigin={$searchStore.isSingleOrigin}
			bind:sortBy={$searchStore.sortBy}
			bind:sortOrder={$searchStore.sortOrder}
			bind:showFilters
			originOptions={data.originOptions}
			allRoasters={data.allRoasters}
			roasterLocationOptions={data.roasterLocationOptions}
			onSearch={searchStore.performNewSearch}
			onClearFilters={searchStore.clearFilters}
		/>
	</div>

	<!-- Search Results with integrated filters -->
	<SearchResults
		results={$searchStore.allResults}
		maxPossibleScore={$searchStore.metadata.max_possible_score}
		totalResults={$searchStore.totalResults}
		{loaderState}
		error={$searchStore.error}
		{hasFiltersApplied}
		onLoadMore={loadMore}
		onClearFilters={searchStore.clearFilters}
		onRetrySearch={searchStore.performNewSearch}
		bind:smartSearchValue={$searchStore.smartSearchQuery}
		smartSearchLoading={$searchStore.smartSearchLoading}
		smartSearchAvailable={$searchStore.smartSearchAvailable && !isOffline}
		smartSearchRateLimited={$searchStore.smartSearchRateLimited}
		rateLimitResetAt={$searchStore.rateLimitResetAt}
		onSmartSearch={searchStore.performSmartSearch}
		onImageSearch={searchStore.performImageSearch}
		bind:searchQuery={$searchStore.searchQuery}
		bind:tastingNotesQuery={$searchStore.tastingNotesQuery}
		bind:roasterFilter={$searchStore.roasterFilter}
		bind:roasterLocationFilter={$searchStore.roasterLocationFilter}
		bind:originFilter={$searchStore.originFilter}
		bind:roastLevelFilter={$searchStore.roastLevelFilter}
		bind:roastProfileFilter={$searchStore.roastProfileFilter}
		bind:processFilter={$searchStore.processFilter}
		bind:varietyFilter={$searchStore.varietyFilter}
		bind:minPrice={$searchStore.minPrice}
		bind:maxPrice={$searchStore.maxPrice}
		bind:minWeight={$searchStore.minWeight}
		bind:maxWeight={$searchStore.maxWeight}
		bind:minElevation={$searchStore.minElevation}
		bind:maxElevation={$searchStore.maxElevation}
		bind:minLargeWeight={$searchStore.minLargeWeight}
		bind:regionFilter={$searchStore.regionFilter}
			bind:producerFilter={$searchStore.producerFilter}
			bind:farmFilter={$searchStore.farmFilter}
			bind:inStockOnly={$searchStore.inStockOnly}
			bind:isTastingKit={$searchStore.isTastingKit}
			bind:isDecaf={$searchStore.isDecaf}
			bind:isSingleOrigin={$searchStore.isSingleOrigin}
			bind:sortBy={$searchStore.sortBy}
			bind:sortOrder={$searchStore.sortOrder}
			bind:showFilters
			originOptions={data.originOptions}
			allRoasters={data.allRoasters}
			roasterLocationOptions={data.roasterLocationOptions}
			onSearch={searchStore.performNewSearch}
			userDefaults={data.userDefaults}
			introFrom={$searchStore.introFrom}
			resultsNotesQuery={$searchStore.metadata?.tasting_notes_query}
			isOffline={isOffline}
		/>
	</div>
</div>
