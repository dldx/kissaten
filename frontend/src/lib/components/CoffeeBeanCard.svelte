<script lang="ts">
	import {
		Card,
		CardContent,
		CardDescription,
		CardHeader,
		CardTitle,
	} from "$lib/components/ui/card";
	import CoffeeBeanImage from "./CoffeeBeanImage.svelte";
	import BreakableText from "./BreakableText.svelte";
	import type { CoffeeBean } from "$lib/api";
	import { api } from "$lib/api";
	import { page } from "$app/state";
	import { formatPrice, getFlavourCategoryColors } from "$lib/utils";
	import { makeTastingNoteMatcher } from "$lib/utils/tastingNoteMatch";
	import { currencyState } from "$lib/stores/currency.svelte";
	import {
		TASTING_CONVERSATION,
		DEFECT_CONVERSATION,
		getCategoryForNote,
	} from "$lib/tasting/conversation";
	import "iconify-icon";
	import {
		Droplets,
		Leaf,
		Flame,
		Coffee,
		Star,
		Ban,
		Combine,
		Calendar,
		Trash2,
		ExternalLink,
		History,
	} from "lucide-svelte";
	import beanSvg from "./bean.svg?raw";
	import { Button } from "$lib/components/ui/button";
	import BeanNotesEditor from "./vault/BeanNotesEditor.svelte";
	import SaveBeanButton from "./vault/SaveBeanButton.svelte";
	import BeanCardActions from "./bean/BeanCardActions.svelte";
	import { getTastingsForBean, type TastingSession } from "$lib/db/localdb";
	import { slide } from "svelte/transition";

	interface Props {
		bean: CoffeeBean & {
			savedAt?: string;
			savedBeanId?: string;
			notes?: string;
		};
		class?: string;
		// Vault-specific props (optional)
		vaultMode?: boolean;
		disableLink?: boolean;
		onRemove?: (savedBeanId: string) => void;
		onNotesChange?: (notes: string) => void;
		// When true, show the largest-bag price instead of the default bag price
		useBulkPrice?: boolean;
		// The tasting-notes filter these results came from: notes that match
		// it are highlighted, and shown even if they are beyond the first few.
		highlightNotesQuery?: string | null;
	}

	let {
		bean,
		class: className = "",
		vaultMode = false,
		disableLink = vaultMode,
		onRemove,
		onNotesChange,
		useBulkPrice = false,
		highlightNotesQuery = null,
	}: Props = $props();

	// "auto" lets the browser use the image's real width (lazy images only).
	// Browsers without it use the rest: cards sit two to a row below lg, except
	// in the vault, where they fill the row on phones.
	const imageSizes = $derived(
		`auto, ${vaultMode ? "(max-width: 640px) 100vw, " : ""}(max-width: 1024px) 50vw, 400px`,
	);

	const MAX_TASTING_NOTES = 4;
	const noteMatcher = $derived(makeTastingNoteMatcher(highlightNotesQuery));

	// The first few notes in their original order (order reflects
	// prominence). If a term of the tasting-notes filter matches none of them,
	// the first note that matches it is added after them, so the reason the
	// bean is in the results stays visible.
	const shownNotes = $derived.by(() => {
		const notes = (bean?.tasting_notes ?? []).map((note) => {
			const name = typeof note === "string" ? note : note.note;
			const primaryCategory = typeof note === "string" ? null : (note.primary_category ?? null);
			return { name, primaryCategory, terms: noteMatcher?.(name, primaryCategory) ?? [] };
		});
		const shown = notes.slice(0, MAX_TASTING_NOTES);
		if (noteMatcher) {
			const covered = new Set(shown.flatMap((note) => note.terms));
			for (const note of notes.slice(MAX_TASTING_NOTES)) {
				if (note.terms.some((term) => !covered.has(term))) {
					shown.push(note);
					note.terms.forEach((term) => covered.add(term));
				}
			}
		}
		return shown.map((note) => ({ ...note, matched: note.terms.length > 0 }));
	});

	// Helper to get display data from origins
	const primaryOrigin = $derived(api.getPrimaryOrigin(bean));
	const originDisplay = $derived(api.getOriginDisplayString(bean));
	const processes = $derived(api.getBeanProcesses(bean));
	const varieties = $derived(api.getVarieties(bean));

	// Reactively convert price using local currency state.
	// When the bean's currency already matches the selected currency (e.g. the
	// search API pre-converted via `convert_to_currency`), short-circuit and
	// return the price as-is. This avoids recomputing when `rates` loads after
	// the API already returned converted prices — `rates` is no longer a
	// dependency of this branch.
	const convertedPrice = $derived(
		bean.currency && bean.currency === currencyState.selectedCurrency
			? { price: bean.price, currency: bean.currency }
			: currencyState.convert(bean.price, bean.currency || "")
	);

	// When in bulk-price mode, show the largest bag's price/weight instead.
	const showBulkPrice = $derived(
		useBulkPrice && bean.price_large_price != null && bean.price_large_weight != null
	);
	const displayPrice = $derived(
		showBulkPrice ? bean.price_large_price! : convertedPrice.price
	);
	const displayCurrency = $derived(
		showBulkPrice ? bean.currency : convertedPrice.currency
	);
	const displayWeight = $derived(
		showBulkPrice ? bean.price_large_weight! : bean.weight
	);

	const beanUrl = $derived(`/roasters${api.getBeanUrlPath(bean)}`);

	const countryNameFromCode = $derived((code: string) => {
		if (!code) return "";
		if (code.length > 2) return code;
		const options = page.data.originOptions || [];
		const country = options.find((o: any) => o.value === code.toUpperCase());
		return country ? country.text : code;
	});

	// Check if bean is new (added within the last week)
	const isNewBean = $derived.by(() => {
		if (!bean.date_added) return false;
		const dateAdded = new Date(bean.date_added);
		const oneWeekAgo = new Date();
		oneWeekAgo.setDate(oneWeekAgo.getDate() - 7);
		return dateAdded > oneWeekAgo;
	});

	// Tasting history for this bean
	let beanTastings = $state<TastingSession[]>([]);

	// Derive the primitive first: a new `bean` object with the same URL must
	// not re-trigger the IndexedDB lookup below.
	const beanUrlPath = $derived(bean?.bean_url_path);

	$effect(() => {
		const path = beanUrlPath;
		// Only query tasting history in vault mode — the result is only
		// rendered inside the `{#if vaultMode}` block below. This avoids one
		// IndexedDB query per card in non-vault grids (search, roaster,
		// process, varietal pages).
		if (vaultMode && path) {
			getTastingsForBean(path).then((tastings) => {
				beanTastings = tastings;
			});
		}
	});
</script>

<Card
	class={`flex flex-col hover:shadow-lg dark:hover:shadow-cyan-500/20 dark:hover:shadow-2xl transition-all duration-300 ${!disableLink ? "cursor-pointer" : ""} dark:border-cyan-500/30 dark:bg-linear-to-br dark:from-slate-900/80 dark:to-slate-800/80 dark:hover:border-cyan-400/60 dark:hover:-translate-y-1 ${className}`}
	onclick={(event: MouseEvent) => {
		if (disableLink) return;
		// When a parent wraps the card in an <a href> (e.g. the search
		// results grid), that anchor is the single navigation source.
		// Calling goto() here as well would navigate twice and push a
		// duplicate history entry, so the browser Back button would need
		// two presses to leave the bean page.
		const card = event.currentTarget as HTMLElement | null;
		if (card?.closest?.("a[href]")) return;
		import("$app/navigation").then((nav) => nav.goto(beanUrl));
	}}
>
	<CardHeader class="relative p-0 overflow-hidden">
		<!-- Image Section - Emphasized -->
		<CoffeeBeanImage
			{bean}
			fluid={true}
			sizes={imageSizes}
			class="dark:opacity-90 rounded-t-lg w-full h-full aspect-4/3"
		/>

		<!-- New Bean Banner - Diagonal Left -->
		{#if isNewBean}
			<div
				class="top-0 left-0 z-1 absolute w-8 sm:w-10 h-8 sm:h-10"
				title="Spotted within the last week!"
			>
				<div
					class="top-0.5 sm:top-1 -left-7 sm:-left-8 absolute flex justify-center items-center bg-yellow-400 dark:bg-yellow-500 shadow-lg w-20 sm:w-24 h-5 sm:h-6 font-(family-name:--font-fun) text-yellow-900 dark:text-yellow-900 text-[10px] sm:text-xs -rotate-45 origin-center transform"
				>
					<div class="scale-75 sm:scale-100">
						{@html beanSvg}
					</div>
				</div>
			</div>
		{/if}

		<!-- Save to Vault Button (Ribbon variant) -->
		<SaveBeanButton {bean} variant="ribbon" savedBeanId={bean.savedBeanId} />

		<div class="p-2 sm:p-4 pb-1 sm:pb-2">
			<CardTitle
				class="bean-title-shadow mb-0.5 font-semibold text-gray-900 dark:text-cyan-100 text-sm sm:text-base"
			>
				{bean.name}
			</CardTitle>

			<CardDescription
				class="bean-description-shadow text-[10px] text-gray-600 dark:text-cyan-300/80 sm:text-xs"
			>
				{bean.roaster}, {countryNameFromCode(bean.roaster_location)}
			</CardDescription>
		</div>
	</CardHeader>

	<CardContent class="flex-1 flex flex-col p-2 sm:p-4 pt-0">
		<!-- Origin Info -->
		<div class="mb-2 sm:mb-4">
			<div class="font-medium text-[11px] sm:text-xs bean-origin-shadow [overflow-wrap:anywhere]">
				<BreakableText text={originDisplay} />
			</div>
			{#if primaryOrigin?.elevation_min && primaryOrigin.elevation_min > 0}
				<div class="text-[10px] sm:text-xs">
					{#if primaryOrigin.elevation_max && primaryOrigin.elevation_max > primaryOrigin.elevation_min}
						{primaryOrigin.elevation_min}-{primaryOrigin.elevation_max}m
						elevation
					{:else}
						{primaryOrigin.elevation_min}m elevation
					{/if}
				</div>
			{/if}
		</div>

		<!-- Process & Variety -->
		<div class="flex flex-wrap gap-1 mb-2 sm:mb-4">
			{#if varieties.length > 0}
				<span
					class="inline-flex items-center bg-green-100 dark:bg-emerald-900/40 px-1 sm:px-1.5 py-0.5 dark:border dark:border-emerald-400/50 rounded font-medium text-[10px] sm:text-xs bean-tag-variety"
				>
					<Leaf class="mr-0.5 sm:mr-1 w-2.5 sm:w-3 h-2.5 sm:h-3" />
					<span class="line-clamp-1">
						{#each [...new Set(varieties)] as variety, index (variety)}
							{#if index > 0}/&#8203;{/if}{variety}
						{/each}
					</span>
				</span>
			{/if}
			{#if processes.length > 0}
				<span
					class="inline-flex items-center bg-blue-100 dark:bg-cyan-900/40 px-1 sm:px-1.5 py-0.5 dark:border dark:border-cyan-400/50 rounded font-medium text-[10px] sm:text-xs bean-tag-process"
				>
					<Droplets
						class="mr-0.5 sm:mr-1 w-2.5 sm:w-3 h-2.5 sm:h-3"
					/>
					<span class="line-clamp-1">
						{#each [...new Set(processes)] as process, index (process)}
							{#if index > 0}/{/if}{process}
						{/each}
					</span>
				</span>
			{/if}
			{#if bean?.roast_level}
				<span
					class="inline-flex items-center bg-orange-100 dark:bg-orange-900/40 px-1 sm:px-1.5 py-0.5 dark:border dark:border-orange-400/50 rounded font-medium text-[10px] text-orange-800 dark:text-orange-200 sm:text-xs bean-tag-roast-level"
				>
					<Flame class="mr-0.5 sm:mr-1 w-2.5 sm:w-3 h-2.5 sm:h-3" />
					{bean?.roast_level}
				</span>
			{/if}
			{#if bean?.roast_profile}
				<span
					class="inline-flex items-center bg-purple-100 dark:bg-purple-900/40 px-1 sm:px-1.5 py-0.5 dark:border dark:border-purple-400/50 rounded font-medium text-[10px] sm:text-xs bean-tag-roast-profile"
				>
					<Coffee class="mr-0.5 sm:mr-1 w-2.5 sm:w-3 h-2.5 sm:h-3" />
					{bean.roast_profile == "Both"
						? "Filter & Espresso"
						: bean.roast_profile} profile
				</span>
			{/if}
			{#if bean?.cupping_score && bean?.cupping_score > 0}
				<span
					class="inline-flex items-center bg-yellow-100 dark:bg-yellow-900/40 px-1 sm:px-1.5 py-0.5 dark:border dark:border-yellow-400/50 rounded font-medium text-[10px] sm:text-xs bean-tag-cupping-score"
				>
					<Star class="mr-0.5 sm:mr-1 w-2.5 sm:w-3 h-2.5 sm:h-3" />
					{bean?.cupping_score}
				</span>
			{/if}
			{#if bean?.is_decaf}
				<span
					class="inline-flex items-center bg-red-100 dark:bg-red-900/40 px-1 sm:px-1.5 py-0.5 dark:border dark:border-red-400/50 rounded font-medium text-[10px] sm:text-xs bean-tag-decaf"
				>
					<Ban class="mr-0.5 sm:mr-1 w-2.5 sm:w-3 h-2.5 sm:h-3" />
					Decaf
				</span>
			{/if}
			{#if !bean?.is_single_origin}
				<span
					class="inline-flex items-center bg-indigo-100 dark:bg-pink-900/40 px-1 sm:px-1.5 py-0.5 dark:border dark:border-pink-400/50 rounded font-medium text-[10px] sm:text-xs bean-tag-blend"
				>
					<Combine class="mr-0.5 sm:mr-1 w-2.5 sm:w-3 h-2.5 sm:h-3" />
					Blend
				</span>
			{/if}
		</div>

		<!-- Tasting Notes -->
		{#if bean?.tasting_notes && bean?.tasting_notes.length > 0}
			<div class="mb-2 sm:mb-4">
				<div
					class="bean-tasting-notes-shadow mb-1 font-medium text-[10px] sm:text-xs"
				>
					Tasting Notes
				</div>
				<div class="flex flex-wrap gap-1">
					{#each shownNotes as { name: noteName, primaryCategory, matched }}
						{@const cat = primaryCategory
							? null
							: getCategoryForNote(noteName)}
						{@const categoryKey =
							primaryCategory ?? cat?.name ?? ""}
						{@const flavourCategoryColors =
							getFlavourCategoryColors(categoryKey)}
						<span
							class={[
								"inline-block bean-tasting-note-shadow px-1 sm:px-1.5 py-0.5 rounded text-[10px] sm:text-xs",
								flavourCategoryColors.bg,
								flavourCategoryColors.darkBg,
								flavourCategoryColors.text,
								flavourCategoryColors.darkText,
								matched
									? "font-semibold ring-1 ring-current"
									: "dark:border dark:border-cyan-500/30",
							]}
							data-match={matched ? "true" : undefined}
							title={matched ? "Matches your tasting-note filter" : undefined}
						>
							{noteName}
						</span>
					{/each}
				</div>
			</div>
		{/if}

		<!-- Price & Weight. On narrow cards the stock badge drops below the price
		     (kept to the right) instead of wrapping "Out of / Stock". -->
		<div class="flex flex-wrap justify-between items-center gap-x-1 mt-auto">
			<div class="bean-price-shadow font-bold text-sm sm:text-base">
				{#if displayPrice}
					{formatPrice(displayPrice, displayCurrency)}<span
						class="text-[10px] sm:text-xs"
					>
						{#if displayWeight}
							/{displayWeight}g
						{/if}
					</span>
				{/if}
			</div>

			<!-- Stock Status -->
			{#if bean.in_stock !== null}
				<div class="mt-1 ml-auto">
					<span
						class="inline-block px-1 sm:px-1.5 py-0.5 border dark:border rounded font-medium text-[10px] sm:text-xs whitespace-nowrap"
						class:bg-green-100={bean.in_stock}
						class:text-green-800={bean.in_stock}
						class:bg-red-100={!bean.in_stock}
						class:text-red-800={!bean.in_stock}
						class:dark:bg-emerald-900={bean.in_stock}
						class:dark:border-emerald-400={bean.in_stock}
						class:dark:text-emerald-200={bean.in_stock}
						class:dark:bg-red-900={!bean.in_stock}
						class:dark:border-red-400={!bean.in_stock}
						class:dark:text-red-200={!bean.in_stock}
						class:bean-stock-in={bean.in_stock}
						class:bean-stock-out={!bean.in_stock}
					>
						{bean.in_stock ? "In Stock" : "Out of Stock"}
					</span>
				</div>
			{/if}
		</div>

		<!-- Vault Features (shown only when enabled) -->
		{#if vaultMode}
			<!-- Notes Section -->
			{#if bean.savedBeanId}
				<!-- Actions Row -->
				<div
					class="flex flex-wrap justify-center items-center gap-1 mt-3 pt-3 dark:border-cyan-500/20 border-t"
					transition:slide={{ duration: 200 }}
				>
					{#if beanTastings.length > 0}
						<Button
							variant="ghost"
							size="sm"
							href={`/tasting/history${api.getBeanUrlPath(bean)}`}
							class="dark:hover:bg-cyan-900/20 h-7 dark:hover:text-cyan-300 dark:text-cyan-400 text-xs"
							onclick={(e) => e.stopPropagation()}
						>
							<History class="mr-1 w-3 h-3" />
							{beanTastings.length} {beanTastings.length === 1 ? "tasting" : "tastings"}
						</Button>
					{/if}
					<Button
						variant="ghost"
						size="sm"
						href={`/roasters${api.getBeanUrlPath(bean)}`}
						class="dark:hover:bg-cyan-900/20 h-7 dark:hover:text-cyan-300 dark:text-cyan-400 text-xs"
						onclick={(e) => e.stopPropagation()}
					>
						<ExternalLink class="mr-1 w-3 h-3" />
						View
					</Button>
					<BeanCardActions
						{bean}
						class="dark:hover:bg-cyan-900/20 dark:hover:text-cyan-300 dark:text-cyan-400 text-xs"
					/>
				</div>

				<div class="mt-3 pt-3 dark:border-cyan-500/20 border-t">
					<label
						for="notes-{bean.id}"
						class="block mb-2 font-medium text-gray-700 dark:text-emerald-300 text-sm"
					>
						Your Notes
					</label>
					<BeanNotesEditor
						savedBeanId={bean.savedBeanId}
						initialNotes={bean.notes || ""}
						id="notes-{bean.id}"
						textareaClass="min-h-[100px]"
						onNoteChange={onNotesChange}
					/>
				</div>

				<!-- Saved Date & Unsave (below notes) -->
				<div
					class="flex justify-between items-center mt-3 pt-3 dark:border-cyan-500/20 border-t"
				>
					<div class="flex items-center gap-3">
						{#if bean.savedAt}
							<span
								class="flex items-center gap-1 text-gray-600 dark:text-cyan-400/80 text-xs"
							>
								<Calendar class="w-3 h-3" />
								Saved {new Date(bean.savedAt).toLocaleDateString(undefined, {
									year: "numeric",
									month: "short",
									day: "numeric",
								})}
							</span>
						{/if}
					</div>
					<SaveBeanButton
						{bean}
						notes={bean.notes}
						variant="ghost-unsave"
						savedBeanId={bean.savedBeanId}
						onUnsave={() => onRemove?.(bean.savedBeanId!)}
					/>
				</div>
			{:else}
				<!-- Unsaved: just the save button, centered -->
				<div
					class="flex-1 flex justify-center items-center mt-3 pt-3 dark:border-cyan-500/20 border-t"
					transition:slide={{ duration: 200 }}
				>
					<SaveBeanButton
						{bean}
						variant="ghost-save"
						savedBeanId={bean.savedBeanId}
					/>
				</div>
			{/if}
		{/if}
	</CardContent>
</Card>
