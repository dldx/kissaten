import { api } from '$lib/api.js';

export interface CarouselItem {
	type: 'bean' | 'roaster' | 'process' | 'varietal';
	data: any;
	key: string;
}

export interface HomePageData {
	carouselItems: CarouselItem[];
	coffeeBeans: any[];
	roasters: any[];
	processes: any[];
	varietals: any[];
	stats: {
		totalBeans: number;
		totalRoasters: number;
		totalFarms: number;
		totalFlavours: number;
		totalRoasterCountries: number;
		totalOriginCountries: number;
	};
}

export async function load({ fetch }) {
	// Streamed: the page races this against a timeout and falls back to the
	// offline cache (see +page.svelte).
    const dataPromise = fetchHomePageData(fetch);

	return {
		dataPromise
	};
}

async function fetchHomePageData(fetch: typeof globalThis.fetch): Promise<HomePageData> {
	const data: HomePageData = {
		carouselItems: [],
		coffeeBeans: [],
		roasters: [],
		processes: [],
		varietals: [],
		stats: {
			totalBeans: 5000,
			totalRoasters: 150,
			totalFarms: 1000,
			totalFlavours: 200,
			totalRoasterCountries: 20,
			totalOriginCountries: 45
		}
	};

	try {
		// Only the stats counters are rendered on the home page. The carousel
		// fields stay in HomePageData (homeCache.ts builds the same shape) but are
		// no longer fetched: they pulled the full roasters, processes (430 KB) and
		// varietals (447 KB) lists to pick 4 random items each, and since this
		// universal load re-runs on the client, phones downloaded and parsed ~1 MB
		// of JSON on every home visit for nothing.
		const statsResponse = await api.getGlobalStats(fetch);

		if (statsResponse.success && statsResponse.data) {
			data.stats = {
				totalBeans: statsResponse.data.total_beans,
				totalRoasters: statsResponse.data.total_roasters,
				totalFarms: statsResponse.data.total_farms,
				totalFlavours: statsResponse.data.total_flavours,
				totalRoasterCountries: statsResponse.data.total_roaster_countries,
				totalOriginCountries: statsResponse.data.total_origin_countries
			};
		}
	} catch (error) {
		console.error('Failed to fetch home page stats:', error);
	}

	return data;
}
