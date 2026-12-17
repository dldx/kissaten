<script lang="ts">
	import { api, type CoffeeBean } from "$lib/api";
	import { getBeanImagePreview, rememberBeanImage } from "$lib/utils/beanImagePreviews";
	import { defaultWidths } from "$lib/utils/cfImage";
	import ResponsiveImage from "./ResponsiveImage.svelte";
	import { Coffee } from "lucide-svelte";
	import { untrack } from "svelte";

	interface Props {
		bean: CoffeeBean;
		class?: string;
		size?: "sm" | "md" | "lg" | "xl";
		fluid?: boolean;
		sizes?: string;
		showFallback?: boolean;
		clickable?: boolean;
		// The main image of a bean's page: loaded first and at full resolution,
		// with its space reserved, starting from the file a card already loaded.
		// Remount it ({#key}) when the bean changes.
		hero?: boolean;
		onclick?: () => void;
	}

	let {
		bean,
		class: className = "",
		size = "md",
		fluid = false,
		sizes,
		showFallback = true,
		clickable = false,
		hero = false,
		onclick,
	}: Props = $props();

	let imageUrl = $derived((bean as any)?.image_data || bean?.image_url);

	let imageLoaded = $state(false);
	let imageError = $state(false);

	// One size for every screen, so that the page and its expanded view share a
	// file and expanding it downloads nothing.
	const HERO_WIDTHS = [1600];

	const path = $derived(api.getBeanUrlPath(bean));
	const preview = untrack(() => (hero ? getBeanImagePreview(path) : null));
	let previewFailed = $state(false);
	// Also stays up if the full image fails to load, e.g. offline.
	const previewSrc = $derived(imageLoaded || previewFailed ? null : preview?.src);

	// Without this the box has no height until the image's size is known, and
	// the page below it jumps. Most bean images are square; beans without one
	// get the shape of a card.
	const heroRatio = $derived.by(() => {
		if (!hero) return null;
		if (preview) return preview.ratio;
		if (!imageUrl || imageError) return 4 / 3;
		return imageLoaded ? null : 1;
	});

	async function handleLoad(event: Event) {
		const image = event.currentTarget as HTMLImageElement;
		rememberBeanImage(path, image);
		// Swap only once the image can be painted, so there's no blank frame.
		if (previewSrc) await image.decode().catch(() => {});
		imageLoaded = true;
	}

	// When the device is offline, skip the fallback-logo fetch entirely and
	// render an inline placeholder instead (unvisited logos can't load anyway).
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

	const sizeClasses = {
		sm: "w-16 h-16",
		md: "w-24 h-24",
		lg: "w-32 h-32",
		xl: "w-48 h-48",
	};

	const sizeToWidth = {
		sm: 64,
		md: 96,
		lg: 128,
		xl: 192,
	};

	// Fallback logo path derived once; empty if we can't construct it
	const fallbackLogoSrc = $derived(
		bean?.bean_url_path
			? `/static/data/roasters/${bean.bean_url_path.split("/")[1]}/logo_sticker.png`
			: "",
	);

	// Fallback sizes for fluid or fixed contexts
	const effectiveSizes = $derived(
		sizes ??
			(fluid
				? "(max-width: 640px) 100vw, (max-width: 1024px) 50vw, 400px"
				: `${sizeToWidth[size]}px`),
	);
	// The fallback logo has no set width, which `sizes="auto"` needs: without one
	// the browser lays the image out at a placeholder size.
	const logoSizes = $derived(effectiveSizes.replace(/^auto,\s*/, ""));
</script>

{#snippet content()}
	{#if previewSrc}
		<img
			src={previewSrc}
			alt=""
			aria-hidden="true"
			decoding="sync"
			class="absolute inset-0 w-full h-full object-cover"
			onerror={() => (previewFailed = true)}
		/>
	{:else if imageUrl && !imageLoaded && !imageError}
		<!-- Static (not animate-pulse): lazy images below the fold stay
		     "loading" indefinitely, and a running CSS animation per card
		     forced a style recalc every frame on large grids (the vault
		     spent ~60% of main-thread time on it). -->
		<div
			class="z-0 absolute inset-0 flex justify-center items-center bg-gray-200"
		>
			<div class="text-gray-400 text-xs">Loading...</div>
		</div>
	{/if}

	{#if imageUrl && !imageError}
		<ResponsiveImage
			src={imageUrl}
			alt="{bean.name} from {bean.roaster}"
			{...fluid
				? { widths: hero ? HERO_WIDTHS : defaultWidths.bean }
				: { width: sizeToWidth[size], dprs: [1, 2, 3] }}
			sizes={effectiveSizes}
			fit="cover"
			loading={hero ? "eager" : "lazy"}
			fetchpriority={hero ? "high" : "auto"}
			class={`z-10 relative w-full h-full object-cover transition-opacity duration-300 ${previewSrc ? "invisible" : ""}`}
			onload={handleLoad}
			onerror={() => (imageError = true)}
		/>
	{/if}

	{#if (!imageUrl || imageError) && showFallback && !previewSrc}
		<div class="flex justify-center items-center w-full h-full placeholder-bg">
			{#if bean.is_custom || bean.bean_url_path?.startsWith('/custom')}
				<div class="flex flex-col justify-center items-center text-muted-foreground/40">
					<Coffee class="w-12 h-12 mb-2" />
					<span class="text-[10px] font-medium uppercase tracking-widest">Custom Bean</span>
				</div>
			{:else}
				{#if isOffline}
					<div class="flex flex-col justify-center items-center text-muted-foreground/40">
						<Coffee class="w-12 h-12 mb-2" />
						<span class="text-[10px] font-medium uppercase tracking-widest">Unavailable offline</span>
					</div>
				{:else}
					{#if fluid}
						<ResponsiveImage
							src={fallbackLogoSrc}
							alt="{bean.roaster} logo"
							widths={defaultWidths.logo}
							sizes={logoSizes}
							fit="contain"
							class="drop-shadow-xs max-w-[70%] max-h-[70%] object-contain"
						/>
					{:else}
						<ResponsiveImage
							src={fallbackLogoSrc}
							alt="{bean.roaster} logo"
							width={(size === 'sm' || size === 'md') ? 70 : 134}
							dprs={[1, 2, 3]}
							sizes={logoSizes}
							fit="contain"
							class="drop-shadow-xs max-w-[70%] max-h-[70%] object-contain"
						/>
					{/if}
				{/if}
			{/if}
		</div>
	{/if}
{/snippet}

{#if bean}
	{#if clickable}
		<button
			class={`relative ${fluid ? "w-full h-full" : sizeClasses[size]} rounded-lg overflow-hidden bg-gray-100 dark:bg-slate-800 cursor-pointer hover:opacity-90 transition-opacity ${className}`}
			style:aspect-ratio={heroRatio}
			data-bean-image={path}
			{onclick}
			type="button"
		>
			{@render content()}
		</button>
	{:else}
		<div
			class={`relative ${fluid ? "w-full h-full" : sizeClasses[size]} rounded-lg overflow-hidden bg-gray-100 dark:bg-slate-800 ${className}`}
			style:aspect-ratio={heroRatio}
			data-bean-image={path}
		>
			{@render content()}
		</div>
	{/if}
{/if}
