import { writable } from "svelte/store";
import { api, type CoffeeBean } from "$lib/api";
import type { SearchParams } from "$lib/api";
import { goto } from "$app/navigation";
import { browser } from "$app/environment";
import { currencyState } from "./currency.svelte";
import type { UserDefaults } from "$lib/types/userDefaults";
import { smartSearchLoader } from "./smartSearchLoader.svelte";
import { debugLog, debugWarn } from "$lib/utils/debugLog";

interface SearchConfig {
  scrollToTop: boolean;
}

// Debounce helper for URL updates
let urlUpdateTimeout: ReturnType<typeof setTimeout> | null = null;
let lastUrlUpdate = 0;
const URL_UPDATE_DEBOUNCE = 100; // ms

// The backend's per_page limit, used when re-fetching several pages at once.
const MAX_PER_PAGE = 100;

export interface SavedSearchResults {
  allResults: CoffeeBean[];
  metadata: Record<string, any>;
  totalResults: number;
  pageNumber: number;
}

function createSearchStore() {
  const { subscribe, set, update } = writable({
    allResults: [] as CoffeeBean[],
    metadata: {} as Record<string, any>,
    pageNumber: 1,
    totalResults: 0,
    error: "",
    searchQuery: "",
    smartSearchQuery: "",
    ftsQuery: "",
    tastingNotesQuery: "",
    roasterFilter: [] as string[],
    roasterLocationFilter: [] as string[],
    originFilter: [] as string[],
    roastLevelFilter: "",
    roastProfileFilter: "",
    processFilter: "",
    varietyFilter: "",
    minPrice: "",
    maxPrice: "",
    minWeight: "",
    maxWeight: "",
    minElevation: "",
    maxElevation: "",
    minLargeWeight: "",
    regionFilter: "",
    producerFilter: "",
    farmFilter: "",
    inStockOnly: false,
    isTastingKit: false,
    isDecaf: undefined as boolean | undefined,
    isSingleOrigin: undefined as boolean | undefined,
    tastingNotesOnly: false,
    sortBy: "date_added",
    sortOrder: "desc", // Newest beans first
    perPage: 10,
    smartSearchLoading: false,
    smartSearchAvailable: true,
    smartSearchRateLimited: false,
    rateLimitResetAt: null as string | null,
    scrollToTop: false,
    // Cards at this index or later play the intro animation when inserted.
    // Cards that were already on the page (server render, restored list)
    // sit below it so they don't animate.
    introFrom: 0,
  });

  let state: any;

  // Bumped whenever the result list is replaced (new search, restore) so a
  // loadMore still in flight for the old list doesn't append to the new one.
  let generation = 0;
  // Set while restorePages() re-fetches a saved list; loadMore waits for it.
  let restoring: Promise<boolean> | null = null;
  subscribe((value) => {
    state = value;
  });

  function buildSearchParams(page: number = 1): SearchParams {
    return {
      query: state.searchQuery || undefined,
      fts_query: state.ftsQuery || undefined,
      tasting_notes_query: state.tastingNotesQuery || undefined,
      roaster: state.roasterFilter.length > 0 ? state.roasterFilter : undefined,
      roaster_location:
        state.roasterLocationFilter.length > 0
          ? state.roasterLocationFilter
          : undefined,
      origin: state.originFilter.length > 0 ? state.originFilter : undefined,
      region: state.regionFilter || undefined,
      producer: state.producerFilter || undefined,
      farm: state.farmFilter || undefined,
      roast_level: state.roastLevelFilter || undefined,
      roast_profile: state.roastProfileFilter || undefined,
      process: state.processFilter || undefined,
      variety: state.varietyFilter || undefined,
      min_price: state.minPrice ? parseFloat(state.minPrice) : undefined,
      max_price: state.maxPrice ? parseFloat(state.maxPrice) : undefined,
      min_weight: state.minWeight ? parseInt(state.minWeight) : undefined,
      max_weight: state.maxWeight ? parseInt(state.maxWeight) : undefined,
      min_elevation: state.minElevation
        ? parseInt(state.minElevation)
        : undefined,
      max_elevation: state.maxElevation
        ? parseInt(state.maxElevation)
        : undefined,
      min_large_weight: state.minLargeWeight
        ? parseInt(state.minLargeWeight)
        : undefined,
      in_stock_only: state.inStockOnly,
      is_tasting_kit: state.isTastingKit || undefined,
      is_decaf: state.isDecaf,
      is_single_origin: state.isSingleOrigin,
      page: page,
      per_page: state.perPage,
      sort_by: state.sortBy,
      sort_order: state.sortOrder,
      convert_to_currency: currencyState.selectedCurrency || undefined,
    };
  }

  function updateURL() {
    if (!browser) return;

    const params = new URLSearchParams();
    if (state.searchQuery) params.set("q", state.searchQuery);
    if (state.tastingNotesQuery)
      params.set("tasting_notes_query", state.tastingNotesQuery);
    if (state.smartSearchQuery)
      params.set("smart_query", state.smartSearchQuery);
    if (state.roasterFilter.length > 0) {
      state.roasterFilter.forEach((r: string) => params.append("roaster", r));
    }
    if (state.roasterLocationFilter.length > 0) {
      state.roasterLocationFilter.forEach((rl: string) =>
        params.append("roaster_location", rl),
      );
    } else {
      params.set("apply_location_defaults", "false");
    }
    if (state.originFilter.length > 0) {
      state.originFilter.forEach((c: string) => params.append("origin", c));
    }
    if (state.regionFilter) {
      params.set("region", state.regionFilter);
    }
    if (state.producerFilter) {
      params.set("producer", state.producerFilter);
    }
    if (state.farmFilter) {
      params.set("farm", state.farmFilter);
    }
    if (state.roastLevelFilter)
      params.set("roast_level", state.roastLevelFilter);
    if (state.roastProfileFilter)
      params.set("roast_profile", state.roastProfileFilter);
    if (state.processFilter) params.set("process", state.processFilter);
    if (state.varietyFilter) params.set("variety", state.varietyFilter);
    if (state.minPrice) params.set("min_price", state.minPrice);
    if (state.maxPrice) params.set("max_price", state.maxPrice);
    if (state.minWeight) params.set("min_weight", state.minWeight);
    if (state.maxWeight) params.set("max_weight", state.maxWeight);
    if (state.minElevation) params.set("min_elevation", state.minElevation);
    if (state.maxElevation) params.set("max_elevation", state.maxElevation);
    if (state.minLargeWeight)
      params.set("min_large_weight", state.minLargeWeight);
    if (state.inStockOnly) params.set("in_stock_only", "true");
    if (state.isTastingKit) params.set("is_tasting_kit", "true");
    if (state.isDecaf !== undefined && state.isDecaf !== null)
      params.set("is_decaf", state.isDecaf.toString());
    if (state.isSingleOrigin !== undefined && state.isSingleOrigin !== null)
      params.set("is_single_origin", state.isSingleOrigin.toString());
    params.set("sort_by", state.sortBy);
    params.set("sort_order", state.sortOrder);

    const newUrl = `/search${params.toString() ? "?" + params.toString() : ""}`;

    // Debounce URL updates to prevent rapid navigation
    const now = Date.now();
    if (now - lastUrlUpdate < URL_UPDATE_DEBOUNCE) {
      if (urlUpdateTimeout) clearTimeout(urlUpdateTimeout);
      urlUpdateTimeout = setTimeout(() => {
        goto(newUrl, { replaceState: true, noScroll: !state.scrollToTop });
        lastUrlUpdate = Date.now();
      }, URL_UPDATE_DEBOUNCE);
    } else {
      goto(newUrl, { replaceState: true, noScroll: !state.scrollToTop });
      lastUrlUpdate = now;
    }
  }

  async function performNewSearch() {
    generation++;
    update((s) => ({ ...s, pageNumber: 1, error: "", introFrom: 0 }));
    const params = buildSearchParams(1);
    try {
      const response = await api.search(params);

      if (response.success && response.data) {
        set({
          ...state,
          allResults: response.data,
          metadata: response.metadata,
          totalResults: response.pagination?.total_items || 0,
          error: "", // Clear any previous errors
        });
      } else {
        set({
          ...state,
          error: response.message || "Search failed",
          allResults: [],
          totalResults: 0,
        });
      }
    } catch (error) {
      // Handle network errors or API errors (like 400 Bad Request)
      const errorMessage =
        error instanceof Error
          ? error.message
          : "An unexpected error occurred. Please check your search filters.";

      set({
        ...state,
        error: errorMessage,
        allResults: [],
        totalResults: 0,
      });
    }

    updateURL();
  }

  async function loadMore() {
    if (restoring) {
      // The restored list replaces whatever this call would load.
      await restoring;
      return;
    }
    if (state.allResults.length >= state.totalResults) {
      debugLog(
        "SearchStore",
        "loadMore early-return: allResults",
        state.allResults.length,
        ">= totalResults",
        state.totalResults,
      );
      return;
    }
    // Offline guard: pagination is network-only. Early-return and, only when
    // there is nothing cached to show, surface the offline message so the UI
    // doesn't sit silently at zero.
    if (typeof navigator !== "undefined" && !navigator.onLine) {
      debugWarn("SearchStore", "loadMore: offline, skipping request");
      if (state.allResults.length === 0) {
        update((s) => ({
          ...s,
          error: s.error || "You're offline — can't load more results.",
        }));
      }
      return;
    }
    const gen = generation;
    update((s) => ({ ...s, pageNumber: s.pageNumber + 1 }));
    const params = buildSearchParams(state.pageNumber);
    debugLog(
      "SearchStore",
      "loadMore: requesting page",
      state.pageNumber,
      "sortBy=",
      params.sort_by,
      "sortOrder=",
      params.sort_order,
    );
    try {
      const response = await api.search(params);
      if (gen !== generation) {
        debugLog("SearchStore", "loadMore: discarding page for a replaced result list");
        return;
      }
      if (response.success && response.data) {
        const incoming = response.data;
        debugLog(
          "SearchStore",
          "loadMore: got",
          incoming.length,
          "beans (page",
          state.pageNumber,
          ")",
        );

        // Duplicate-id guard: keyed {#each ... (bean.id)} in SearchResults throws
        // RangeError("Invalid array length") inside Svelte's reconcile when
        // duplicate keys are appended, which aborts the effect flush and leaves
        // the rendered list frozen. Non-deterministic pagination on the backend
        // (e.g. sort_by=price with ties and no tiebreaker) can overlap pages,
        // so dedupe incoming beans by id before appending. The backend also now
        // appends sb.id as a tiebreaker; this guard is defense-in-depth.
        const existingIds = new Set(state.allResults.map((b) => b.id));
        const dupes = incoming.filter((b) => existingIds.has(b.id));
        if (dupes.length > 0) {
          debugWarn(
            "SearchStore",
            "loadMore: DUPLICATE ids detected on page",
            state.pageNumber,
            "— count=",
            dupes.length,
            "sortBy=",
            state.sortBy,
            "sortOrder=",
            state.sortOrder,
          );
          dupes.slice(0, 10).forEach((b) => {
            debugWarn(
              "SearchStore",
              "  dup id=",
              b.id,
              "name=",
              b.name,
              "roaster=",
              b.roaster,
            );
          });
        }
        const uniqueIncoming = incoming.filter((b) => !existingIds.has(b.id));

        update((s) => ({
          ...s,
          allResults: [...s.allResults, ...uniqueIncoming],
          totalResults: response.pagination?.total_items || s.totalResults,
        }));
        debugLog(
          "SearchStore",
          "loadMore: appended",
          uniqueIncoming.length,
          "(skipped",
          dupes.length,
          "dupes) -> allResults now",
          state.allResults.length,
          "of",
          state.totalResults,
        );
      } else {
        debugWarn("SearchStore", "loadMore: response not successful", response);
      }
    } catch (error) {
      // Log error but don't clear existing results for loadMore
      console.error("Error loading more results:", error);
      debugWarn("SearchStore", "loadMore: caught error:", error);
      update((s) => ({
        ...s,
        error:
          error instanceof Error
            ? error.message
            : "Failed to load more results",
      }));
    }
  }

  async function performSmartSearch(
    query: string,
    userDefaults: UserDefaults,
    searchConfig?: SearchConfig,
  ): Promise<string | null> {
    if (!query || !state.smartSearchAvailable) return null;
    update((s) => ({ ...s, smartSearchLoading: true, error: "" }));
    const smartSearchResult = await api.smartSearchParameters(query);

    if (smartSearchResult.rateLimited) {
      update((s) => ({
        ...s,
        searchQuery: "",
        ftsQuery: query,
        sortBy: "relevance",
        smartSearchRateLimited: true,
        rateLimitResetAt: smartSearchResult.rateLimitResetAt ?? null,
      }));
      await performNewSearch();
      update((s) => ({ ...s, smartSearchLoading: false }));
      return null;
    }

    if (smartSearchResult.success && smartSearchResult.searchParams) {
      const params = smartSearchResult.searchParams;
      // If the current roaster location filter is set to the user's default and the AI doesn't suggest any location, keep it that way
      // If the AI suggests different locations, override them

      const appliedDefaultRoasterLocations =
        state.roasterLocationFilter.join() ===
          userDefaults.roasterLocations.join() && !params.roaster_location
          ? userDefaults.roasterLocations
          : params.roaster_location || [];

      update((s) => ({
        ...s,
        searchQuery: params.query || "",
        ftsQuery: "",
        tastingNotesQuery: params.tasting_notes_query || "",
        roasterFilter: [
          ...new Set(
            Array.isArray(params.roaster)
              ? params.roaster
              : params.roaster
                ? [params.roaster]
                : [],
          ),
        ],
        roasterLocationFilter: [
          ...new Set(
            Array.isArray(params.roaster_location)
              ? params.roaster_location
              : params.roaster_location
                ? [params.roaster_location]
                : appliedDefaultRoasterLocations,
          ),
        ],
        originFilter: [
          ...new Set(
            Array.isArray(params.origin)
              ? params.origin
              : params.origin
                ? [params.origin]
                : [],
          ),
        ],
        regionFilter: params.region || "",
        producerFilter: params.producer || "",
        farmFilter: params.farm || "",
        roastLevelFilter: params.roast_level || "",
        roastProfileFilter: params.roast_profile || "",
        processFilter: params.process || "",
        varietyFilter: params.variety || "",
        minPrice: params.min_price?.toString() || "",
        maxPrice: params.max_price?.toString() || "",
        minWeight: params.min_weight?.toString() || "",
        maxWeight: params.max_weight?.toString() || "",
        minElevation: params.min_elevation?.toString() || "",
        maxElevation: params.max_elevation?.toString() || "",
        inStockOnly: params.in_stock_only || false,
        isTastingKit: params.is_tasting_kit || false,
        isDecaf: params.is_decaf ?? undefined,
        isSingleOrigin: params.is_single_origin ?? undefined,
        sortBy: params.sort_by || "name",
        sortOrder: params.sort_order || "asc",
        smartSearchQuery: query,
        smartSearchRateLimited: false,
        rateLimitResetAt: null,
        scrollToTop: searchConfig?.scrollToTop || false,
      }));
      await performNewSearch();
    } else {
      update((s) => ({
        ...s,
        searchQuery: "",
        ftsQuery: query,
        sortBy: "relevance",
        error: smartSearchResult.error || "AI search failed",
      }));
      await performNewSearch();
    }
    update((s) => ({ ...s, smartSearchLoading: false }));
    return smartSearchResult.queryHash ?? null;
  }

  async function performImageSearch(
    image: File,
    userDefaults: UserDefaults,
  ): Promise<string | null> {
    if (!image) return null;
    smartSearchLoader.setLoading(true);
    update((s) => ({ ...s, smartSearchLoading: true, error: "" }));
    const smartSearchResult = await api.smartImageSearchParameters(image);

    if (smartSearchResult.rateLimited) {
      update((s) => ({
        ...s,
        searchQuery: "",
        ftsQuery: "",
        sortBy: "relevance",
        smartSearchRateLimited: true,
        rateLimitResetAt: smartSearchResult.rateLimitResetAt ?? null,
      }));
      await performNewSearch();
      update((s) => ({ ...s, smartSearchLoading: false }));
      smartSearchLoader.setLoading(false);
      return null;
    }

    if (smartSearchResult.success && smartSearchResult.searchParams) {
      const params = smartSearchResult.searchParams;
      update((s) => ({
        ...s,
        searchQuery: params.query || "",
        ftsQuery: "",
        tastingNotesQuery: params.tasting_notes_query || "",
        roasterFilter: [
          ...new Set(
            Array.isArray(params.roaster)
              ? params.roaster
              : params.roaster
                ? [params.roaster]
                : [],
          ),
        ],
        roasterLocationFilter: [
          ...new Set(
            Array.isArray(params.roaster_location)
              ? params.roaster_location
              : params.roaster_location
                ? [params.roaster_location]
                : [],
          ),
        ],
        originFilter: [
          ...new Set(
            Array.isArray(params.origin)
              ? params.origin
              : params.origin
                ? [params.origin]
                : [],
          ),
        ],
        regionFilter: params.region || "",
        producerFilter: params.producer || "",
        farmFilter: params.farm || "",
        roastLevelFilter: params.roast_level || "",
        roastProfileFilter: params.roast_profile || "",
        processFilter: params.process || "",
        varietyFilter: params.variety || "",
        minPrice: params.min_price?.toString() || "",
        maxPrice: params.max_price?.toString() || "",
        minWeight: params.min_weight?.toString() || "",
        maxWeight: params.max_weight?.toString() || "",
        minElevation: params.min_elevation?.toString() || "",
        maxElevation: params.max_elevation?.toString() || "",
        inStockOnly: params.in_stock_only || false,
        isTastingKit: params.is_tasting_kit || false,
        isDecaf: params.is_decaf ?? undefined,
        isSingleOrigin: params.is_single_origin ?? undefined,
        sortBy: "relevance",
        sortOrder: "desc",
      }));
      await performNewSearch();
    } else {
      update((s) => ({
        ...s,
        searchQuery: "",
        ftsQuery: "",
        sortBy: "relevance",
        error: smartSearchResult.error || "AI image search failed",
      }));
      await performNewSearch();
    }
    smartSearchLoader.setLoading(false);
    update((s) => ({ ...s, smartSearchLoading: false }));
    return smartSearchResult.queryHash ?? null;
  }

  /**
   * Put back a result list saved by the search page's snapshot, when going
   * back or forward to it in the same tab session.
   */
  function restoreResults(saved: SavedSearchResults) {
    generation++;
    update((s) => ({
      ...s,
      ...saved,
      error: "",
      introFrom: saved.allResults.length,
    }));
  }

  /**
   * Re-fetch the first `pages` pages of the current search, in requests of up
   * to MAX_PER_PAGE beans. Used after a reload, when the snapshot kept only
   * the page count. Resolves to false if nothing was restored.
   */
  function restorePages(pages: number): Promise<boolean> {
    const wanted = pages * state.perPage;
    if (wanted <= state.allResults.length) return Promise.resolve(true);
    if (typeof navigator !== "undefined" && !navigator.onLine) {
      return Promise.resolve(false);
    }
    const gen = ++generation;
    const run = async () => {
      const results: CoffeeBean[] = [];
      const seen = new Set<string | number>();
      let totalResults = state.totalResults;
      let metadata = state.metadata;
      for (let page = 1; results.length < wanted; page++) {
        const response = await api.search({
          ...buildSearchParams(page),
          per_page: MAX_PER_PAGE,
        });
        if (gen !== generation || !response.success || !response.data) {
          return false;
        }
        for (const bean of response.data) {
          if (!seen.has(bean.id)) {
            seen.add(bean.id);
            results.push(bean);
          }
        }
        totalResults = response.pagination?.total_items ?? totalResults;
        metadata = response.metadata ?? metadata;
        if (response.data.length < MAX_PER_PAGE) break;
      }
      if (gen !== generation) return false;
      const allResults = results.slice(0, wanted);
      update((s) => ({
        ...s,
        allResults,
        metadata,
        totalResults,
        pageNumber: Math.ceil(allResults.length / s.perPage),
        error: "",
        introFrom: allResults.length,
      }));
      return true;
    };
    const promise = run()
      .catch((error) => {
        debugWarn("SearchStore", "restorePages failed:", error);
        return false;
      })
      .finally(() => {
        if (restoring === promise) restoring = null;
      });
    restoring = promise;
    return promise;
  }

  function clearFilters() {
    set({
      ...state,
      searchQuery: "",
      smartSearchQuery: "",
      ftsQuery: "",
      tastingNotesQuery: "",
      roasterFilter: [],
      roasterLocationFilter: [],
      originFilter: [],
      regionFilter: "",
      producerFilter: "",
      farmFilter: "",
      roastLevelFilter: "",
      roastProfileFilter: "",
      processFilter: "",
      varietyFilter: "",
      minPrice: "",
      maxPrice: "",
      minWeight: "",
      maxWeight: "",
      minElevation: "",
      maxElevation: "",
      minLargeWeight: "",
      inStockOnly: false,
      isTastingKit: false,
      isDecaf: undefined,
      isSingleOrigin: undefined,
      tastingNotesOnly: false,
      sortBy: "name",
      sortOrder: "asc",
    });
    performNewSearch();
  }

  return {
    subscribe,
    set,
    performNewSearch,
    loadMore,
    performSmartSearch,
    performImageSearch,
    clearFilters,
    restoreResults,
    restorePages,
  };
}

export const searchStore = createSearchStore();
