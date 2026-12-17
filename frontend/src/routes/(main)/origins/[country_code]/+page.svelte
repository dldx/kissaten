<script lang="ts">
    import type { PageData } from "./$types";
    import GeographyBreadcrumb from "$lib/components/GeographyBreadcrumb.svelte";
    import ElevationMountainChart from "$lib/components/ElevationMountainChart.svelte";
    import {
        TrendingUp,
        Droplets,
        Leaf,
        Search,
    } from "lucide-svelte";
    import { getProcessIcon, normalizeRegionName } from "$lib/utils";
    import "iconify-icon";
    import UniversalOriginSearch from "$lib/components/UniversalOriginSearch.svelte";
    import type { OriginSearchResult } from "$lib/originsApi";

    import InsightCard from "$lib/components/InsightCard.svelte";
    import ExpertInsightsSection from "$lib/components/ExpertInsightsSection.svelte";
    import { userSettings } from "$lib/stores/userSettings.svelte";
    import { api, groupPodcastHits, type GroupedPodcastHit } from "$lib/api";
    import { page } from "$app/state";
    import { toAbsoluteUrl } from "$lib/seo";

    let { data }: { data: PageData } = $props();
    const country = $derived(data.country);
    const regions = $derived(data.regions);

    const ogImage = $derived(
        toAbsoluteUrl(
            `/og/origin/${(country?.country_code || page.params.country_code || "").toUpperCase()}`
        )
    );

    let searchQuery = $state("");

    let podcasts = $state<GroupedPodcastHit[]>([]);
    let podcastsLoading = $state(false);

    $effect(() => {
        if (!userSettings.betaEnabled || !country) return;

        podcastsLoading = true;

        api.searchPodcasts(
            country.country_name,
            10,
            {}, // empty filters
            undefined,
            true, // ai_rerank
        )
            .then((res) => {
                if (res.success && res.data) {
                    podcasts = groupPodcastHits(res.data.hits);
                }
            })
            .catch((err) => {
                console.error("Error fetching podcast insights:", err);
            })
            .finally(() => {
                podcastsLoading = false;
            });
    });

    // Default results mapping summary regions to OriginSearchResult
    const defaultResults: OriginSearchResult[] = $derived(
        regions.map((r) => ({
            type: "region" as const,
            name: r.region_name,
            country_code: country.country_code,
            country_name: country.country_name,
            region_name: r.region_name,
            region_slug: normalizeRegionName(r.region_name),
            bean_count: r.bean_count,
        })),
    );

    // Prepare items for InsightCard
    const varietalItems = $derived(
        country?.varietals?.slice(0, 5).map((v) => ({
            label: v.variety,
            count: v.count,
            href: `/search?variety=${encodeURIComponent(v.variety)}&origin=${country.country_code}&apply_location_defaults=false`,
        })) || [],
    );

    const processItems = $derived(
        country?.processing_methods
            ?.filter((m) => m.process.toLowerCase() !== "unknown")
            .slice(0, 5)
            .map((m) => ({
                label: m.process,
                count: m.count,
                icon: getProcessIcon(m.process),
                href: `/search?process=${encodeURIComponent(m.process)}&origin=${country.country_code}&apply_location_defaults=false`,
            })) || [],
    );

    const noteItems = $derived(
        country?.common_tasting_notes?.slice(0, 5).map((n) => ({
            label: n.note,
            count: n.frequency,
            href: `/search?tasting_notes_query="${encodeURIComponent(n.note)}"&origin=${country.country_code}&apply_location_defaults=false`,
        })) || [],
    );
</script>

<svelte:head>
    <title
        >{country?.country_name || country?.country_code} | Coffee Origins | Kissaten</title
    >
    <meta
        name="description"
        content="Explore coffee regions and farms from {country?.country_name}. {country
            ?.statistics.total_beans} beans from {country?.statistics
            .total_regions} regions."
    />
    <link rel="canonical" href="https://kissaten.app{page.url.pathname}" />
    <meta property="og:image" content={ogImage} />
    <meta property="og:image:width" content="1200" />
    <meta property="og:image:height" content="630" />
    <meta property="og:image:alt" content={country?.country_name || "Coffee Origins"} />
    <meta name="twitter:image" content={ogImage} />
    <meta name="twitter:image:alt" content={country?.country_name || "Coffee Origins"} />
</svelte:head>

<div class="mx-auto px-4 py-8 max-w-7xl container">
    <GeographyBreadcrumb
        countryCode={country?.country_code}
        countryName={country?.country_name}
    />

    {#if country}
        <!-- Header Section -->
        <div
            class="bg-white dark:bg-slate-800/80 shadow-sm mb-8 p-8 border border-gray-200 dark:border-slate-700 rounded-xl"
        >
            <div class="flex md:flex-row flex-col items-center gap-8 mb-8">
                <div
                    class="flex justify-center items-center bg-gray-50 dark:bg-slate-700/60 p-6 rounded-2xl w-32 md:w-48 h-32 md:h-48 shrink-0"
                >
                    <iconify-icon
                        icon={`circle-flags:${country.country_code.toLowerCase()}`}
                        style="font-size: 120px;"
                    ></iconify-icon>
                </div>
                <div class="md:text-left text-center">
                    <h1
                        class="mb-4 font-bold text-gray-900 dark:text-cyan-100 text-4xl md:text-6xl tracking-tight"
                    >
                        {country.country_name}
                    </h1>
                    <p
                        class="max-w-2xl text-gray-600 dark:text-cyan-300/80 text-xl leading-relaxed"
                    >
                        Discover {country.statistics.total_beans} coffee beans from
                        {country.statistics.total_regions} distinct regions across
                        {country.country_name}.
                    </p>
                </div>
            </div>

            <!-- Quick Stats Grid -->
            <div class="gap-4 grid grid-cols-2 lg:grid-cols-4 mb-8">
                <a
                    href={`/search?origin=${country.country_code}&apply_location_defaults=false`}
                    class="group bg-gray-50 hover:bg-gray-100 dark:bg-slate-700/40 dark:hover:bg-slate-700/60 shadow-sm hover:shadow-md p-4 border border-gray-100 hover:border-gray-200 dark:border-slate-600 dark:hover:border-slate-500 rounded-xl text-center transition-all cursor-pointer"
                >
                    <div class="relative flex justify-center items-center mb-1 min-h-8 sm:min-h-9 overflow-hidden">
                        <span class="font-bold text-gray-900 dark:text-cyan-100 text-2xl sm:text-3xl transition-transform group-hover:-translate-x-3">
                            {country.statistics.total_beans.toLocaleString()}
                        </span>
                        <Search class="top-1/2 right-1/2 absolute opacity-0 group-hover:opacity-100 w-5 h-5 text-gray-600 dark:text-cyan-300 transition-all -translate-y-1/2 translate-x-1/2 group-hover:translate-x-16 duration-300" />
                    </div>
                    <div
                        class="font-medium text-gray-500 dark:group-hover:text-cyan-300 dark:text-cyan-400/60 group-hover:text-gray-700 text-xs uppercase tracking-wider transition-colors"
                    >
                        View Beans
                    </div>
                </a>
                <div
                    class="bg-gray-50 dark:bg-slate-700/40 p-4 border border-gray-100 dark:border-slate-600 rounded-xl text-center"
                >
                    <div
                        class="mb-1 font-bold text-gray-900 dark:text-cyan-100 text-2xl sm:text-3xl"
                    >
                        {country.statistics.total_regions}
                    </div>
                    <div
                        class="font-medium text-gray-500 dark:text-cyan-400/60 text-xs uppercase tracking-wider"
                    >
                        Regions
                    </div>
                </div>
                <div
                    class="bg-gray-50 dark:bg-slate-700/40 p-4 border border-gray-100 dark:border-slate-600 rounded-xl text-center"
                >
                    <div
                        class="mb-1 font-bold text-gray-900 dark:text-cyan-100 text-2xl sm:text-3xl"
                    >
                        {country.statistics.total_farms}
                    </div>
                    <div
                        class="font-medium text-gray-500 dark:text-cyan-400/60 text-xs uppercase tracking-wider"
                    >
                        Farms
                    </div>
                </div>
                <div
                    class="bg-gray-50 dark:bg-slate-700/40 p-4 border border-gray-100 dark:border-slate-600 rounded-xl text-center"
                >
                    <div
                        class="mb-1 font-bold text-gray-900 dark:text-cyan-100 text-2xl sm:text-3xl"
                    >
                        {country.statistics.avg_elevation
                            ? `${Math.round(country.statistics.avg_elevation)}m`
                            : "N/A"}
                    </div>
                    <div
                        class="font-medium text-gray-500 dark:text-cyan-400/60 text-xs uppercase tracking-wider"
                    >
                        Avg Elevation
                    </div>
                </div>
            </div>

            <!-- Detailed Insights -->
            <div class="gap-6 grid md:grid-cols-3">
                <!-- Varietals -->
                {#if varietalItems.length > 0}
                    <InsightCard
                        title="Common Varietals"
                        icon={Leaf}
                        items={varietalItems}
                        variant="blue"
                    />
                {/if}

                <!-- Processing Distribution -->
                {#if processItems.length > 0}
                    <InsightCard
                        title="Processing Methods"
                        icon={Droplets}
                        items={processItems}
                        variant="orange"
                    />
                {/if}

                <!-- Common Tasting Notes -->
                {#if noteItems.length > 0}
                    <InsightCard
                        title="Common Tasting Notes"
                        icon={TrendingUp}
                        items={noteItems}
                        variant="purple"
                    />
                {/if}
            </div>

            <!-- Elevation Chart -->
            {#if country.elevation_distribution && (country.elevation_distribution.min || country.elevation_distribution.max)}
                <div class="relative bg-white dark:bg-slate-800/80 shadow-sm mt-8 p-6 border border-gray-200 dark:border-slate-700 rounded-xl">
                    <h3 class="sm:top-6 sm:left-6 z-10 sm:absolute mb-2 sm:mb-0 font-bold text-gray-900 dark:text-cyan-100 text-xl">
                        Elevation Range
                    </h3>
                    <ElevationMountainChart
                        regions={data.regions}
                        countryCode={country.country_code}
                        farmElevationMin={country.elevation_distribution.min}
                        farmElevationMax={country.elevation_distribution.max}
                    />
                </div>
            {/if}

            <!-- Expert Insights Section -->
            <ExpertInsightsSection
                {podcasts}
                topic={country.country_name}
                subtitle={`Learn about coffee production in ${country.country_name}`}
                isLoading={podcastsLoading}
            />
        </div>

        <!-- Regions Section -->
        <div class="mb-12">
            <div
                class="flex md:flex-row flex-col justify-between md:items-end gap-6 mb-8"
            >
                <div>
                    <h2
                        class="font-bold text-gray-900 dark:text-cyan-100 text-3xl"
                    >
                        Coffee Regions
                    </h2>
                    <p class="mt-1 text-gray-600 dark:text-cyan-400/80">
                        Explore regions and farms in {country.country_name}
                    </p>
                </div>
            </div>

            <UniversalOriginSearch
                {defaultResults}
                bind:searchQuery
                countryCode={country.country_code}
                placeholder="Search regions or farms in this country..."
            />
        </div>
    {/if}
</div>
