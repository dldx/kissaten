<script lang="ts">
	import "../../app.css";
	import "../../placeholder.css";
	import { page, navigating, updated } from "$app/state";
	import { ModeWatcher, toggleMode } from "mode-watcher";
	import SunIcon from "lucide-svelte/icons/sun";
	import MoonIcon from "lucide-svelte/icons/moon";
	import {
		Citrus,
		Droplets,
		Leaf,
		MapPin,
		Search,
		Share2,
		ClipboardList,
		WifiOff,
	} from "lucide-svelte";
	import { Button } from "$lib/components/ui/button/index.js";
	import Logo from "$lib/static/logo.svg?raw";
	import "@fontsource/knewave";
	import "@fontsource-variable/quicksand";
	import "@fontsource-variable/cabin";
	import CurrencySelector from "$lib/components/CurrencySelector.svelte";
	import AuthStatusButton from "$lib/components/AuthStatusButton.svelte";
	import "iconify-icon";
	import { Toaster } from "$lib/components/ui/sonner/index.js";
	import { toast } from "svelte-sonner";
	import { pwaState } from "$lib/pwa-install.svelte";
	import PWAInstallPrompt from "$lib/components/PWAInstallPrompt.svelte";
	import LoadingSpinner from "$lib/components/LoadingSpinner.svelte";
	import FeedbackDialog from "$lib/components/feedback/FeedbackDialog.svelte";
	import Fire from "virtual:icons/mdi/fire";
	import { afterNavigate, beforeNavigate, onNavigate } from "$app/navigation";
	import { markHydrated } from "$lib/offline/apiCache";
	import { nameBeanImages, trackViewTransition } from "$lib/utils/viewTransition";
	import { countTransitionImages, navEnd, navMark, navStart } from "$lib/utils/navTiming";
	import { smartSearchLoader } from "$lib/stores/smartSearchLoader.svelte";
	import { browser } from "$app/environment";
	import { cn } from "$lib/utils.js";
	import { runGlobalSync, syncState } from "$lib/sync/syncManager.svelte";
	import { openFeedbackDialog } from "$lib/stores/feedbackDialog.svelte";
	import { createOfflineBannerController } from "$lib/offline/offlineBanner";
	import { flushOutbox } from "$lib/offline/outbox";
	import { onMount, tick } from "svelte";
	import { defaultSeo, safeJsonLdStringify, toAbsoluteUrl } from "$lib/seo";

	const defaultOgImage = toAbsoluteUrl(defaultSeo.defaultImage);

	// Banner visibility (presentation only) — debounced by `offlineBanner` so
	// a flaky `navigator.onLine` sample on page load never flashes the banner.
	// Starts false identically on SSR and client; only the controller flips it.
	let showOfflineBanner = $state(false);
	const offlineBanner = createOfflineBannerController({
		onVisibleChange: (visible) => {
			showOfflineBanner = visible;
		},
	});

	// "New version available" toast — fires once either via SvelteKit's
	// `updated` check or the SW's `kissaten:update` postMessage (skipWaiting
	// backstop).
	let swUpdateToastShown = $state(false);
	function showUpdateToast() {
		if (swUpdateToastShown) return;
		swUpdateToastShown = true;
		toast("New version available", {
			description: "Reload to get the latest update",
			action: {
				label: "Reload",
				onClick: () => window.location.reload(),
			},
		});
	}

	onMount(() => {
		// Initial sync on app load (incremental — verification runs separately on focus)
		void runGlobalSync({ silent: true });

		// Sync when coming back online
		const handleOnline = () => {
			console.log("Device online, triggering sync...");
			void runGlobalSync({ silent: true });
		};
		window.addEventListener("online", handleOnline);

		// Offline banner + feedback outbox flush on the connection events.
		// SvelteKit reads `data-sveltekit-preload-data` live on every preload
		// check (utils.js `get_router_options` — no caching, walks up from the
		// anchor to the body), so toggling the body attribute cleanly stops
		// offline hover-preloads — and the DEV-only "Preloading data ... failed"
		// warning — without touching `app.html`'s `hover` default.
		const applyPreloadData = () => {
			document.body.setAttribute(
				"data-sveltekit-preload-data",
				navigator.onLine ? "hover" : "off",
			);
		};
		// Set once at mount from the current connection state (the
		// `showOfflineBanner` initial value is false on both SSR and client,
		// and the body does not exist yet at module scope).
		applyPreloadData();
		// Sample connectivity at mount; the banner is debounced by the
		// controller while the preload/outbox side effects stay immediate.
		offlineBanner.sample(navigator.onLine);
		const handleOnlineStatus = () => {
			offlineBanner.sample(true);
			applyPreloadData();
			if (navigator.onLine) void flushOutbox();
		};
		const handleOfflineStatus = () => {
			offlineBanner.sample(false);
			applyPreloadData();
		};
		window.addEventListener("online", handleOnlineStatus);
		window.addEventListener("offline", handleOfflineStatus);

		// Backstop for the skipWaiting flow: the activated SW posts a
		// `kissaten:update` message to every controlled client.
		const handleSwMessage = (event: MessageEvent) => {
			if (event.data?.type === "kissaten:update") showUpdateToast();
		};
		navigator.serviceWorker?.addEventListener("message", handleSwMessage);

		// Periodic consistency check on tab focus, but only if the tab was
		// hidden for at least an hour (to avoid hammering on every focus).
		// The timestamp persists in localStorage so it survives reloads.
		const HIDDEN_THRESHOLD_MS = 60 * 60 * 1000;
		const LAST_HIDDEN_KEY = "kissaten_last_hidden_at";
		const markHidden = () => {
			try {
				localStorage.setItem(LAST_HIDDEN_KEY, String(Date.now()));
			} catch {
				// localStorage may be unavailable; silent skip
			}
		};
		const handleVisibilityChange = () => {
			if (document.visibilityState !== "visible") {
				markHidden();
				return;
			}
			let lastHidden: number | null = null;
			try {
				const raw = localStorage.getItem(LAST_HIDDEN_KEY);
				lastHidden = raw ? Number(raw) : null;
			} catch {
				lastHidden = null;
			}
			if (lastHidden && Date.now() - lastHidden >= HIDDEN_THRESHOLD_MS) {
				console.log(
					"[sync] Tab regained focus after >1h, running verify-then-fix sync..."
				);
				void runGlobalSync({ mode: "verify-then-fix", silent: true });
			}
		};
		document.addEventListener("visibilitychange", handleVisibilityChange);

		return () => {
			offlineBanner.dispose();
			window.removeEventListener("online", handleOnline);
			window.removeEventListener("online", handleOnlineStatus);
			window.removeEventListener("offline", handleOfflineStatus);
			navigator.serviceWorker?.removeEventListener("message", handleSwMessage);
			document.removeEventListener("visibilitychange", handleVisibilityChange);
		};
	});

	// Toast when SvelteKit's `updated` check (`$app/state`) flips to true.
	$effect(() => {
		if (updated.current) showUpdateToast();
	});

	let showPwaPrompt = $state(false);
	let scrollY = $state(0);
	let lastScrollY = 0;
	let headerVisible = $state(true);
	let showLoader = $state(false);
	let loadingMessage = $state("");

	const coffeeLoadingMessages = [
		"Planting the seedlings...",
		"Sorting out the quakers...",
		"Picking the cherries...",
		"Grinding the beans...",
		"Milking the oats...",
		"Frothing the milk...",
		"Brewing some soup...",
	];

	// Global error handler for unhandled promise rejections
	if (browser) {
		window.addEventListener("unhandledrejection", (event) => {
			console.error("Unhandled Promise Rejection:", event.reason);
		});
	}

	// Show loader with delay for navigation or immediately for SmartSearch
	$effect(() => {
		if (navigating?.to) {
			loadingMessage =
				coffeeLoadingMessages[
					Math.floor(Math.random() * coffeeLoadingMessages.length)
				];

			const timer = setTimeout(() => {
				showLoader = true;
			}, 500);

			return () => {
				clearTimeout(timer);
				showLoader = false;
			};
		} else if (smartSearchLoader.isLoading) {
			loadingMessage =
				coffeeLoadingMessages[
					Math.floor(Math.random() * coffeeLoadingMessages.length)
				];
			showLoader = true;
		} else {
			showLoader = false;
		}
	});

	$effect(() => {
		const currentScrollY = scrollY;
		if (currentScrollY > 50) {
			if (currentScrollY > lastScrollY) {
				// Scrolling down
				headerVisible = false;
			} else {
				// Scrolling up
				headerVisible = true;
			}
		} else {
			headerVisible = true;
		}
		lastScrollY = currentScrollY;
	});

	let { children } = $props();

	// Shared navigation items
	const navigationItems = [
		{ href: "/search", label: "Beans", icon: Search },
		{ href: "/origins", label: "Origins", icon: MapPin },
		{ href: "/varietals", label: "Varietals", icon: Leaf },
		{ href: "/processes", label: "Processes", icon: Droplets },
		{ href: "/roasters", label: "Roasters", icon: Fire },
		{ href: "/flavours", label: "Flavours", icon: Citrus },
		// { href: "/tasting", label: "Tasting", icon: ClipboardList },
	];

	// Flip the offline cache wrapper from network-first to cache-first. On the
	// `from === null` hydration pass this runs after all hydration loads have
	// resolved (SvelteKit fires after-navigate callbacks once `_hydrate` is
	// done); every later call is also post-hydration. Idempotent, so calling it
	// on each navigation is harmless and recovers a deep-link that mounted no
	// covered layout first.
	afterNavigate(() => markHydrated());

	// `html { scroll-behavior: smooth }` would make SvelteKit's scroll on
	// navigation glide: a new page would open at the old page's offset and
	// slide up to the top, and back/forward would glide down from the top
	// (passing, and firing, infinite-scroll triggers on the way). Jump instead.
	// Changes within the same page (in-page #links, search filter updates)
	// keep smooth scrolling.
	beforeNavigate((navigation) => {
		const { type, from, to, willUnload } = navigation;
		if (willUnload) return;
		navStart(
			`${type} ${from?.url.pathname} -> ${to?.url.pathname}`,
			"event" in navigation ? navigation.event : undefined,
		);
		if (type === "popstate" || from?.url.pathname !== to?.url.pathname) {
			document.documentElement.style.scrollBehavior = "auto";
		}
	});
	afterNavigate(() => {
		document.documentElement.style.scrollBehavior = "";
	});

	onNavigate((navigation) => {
		navMark("load");
		// Without a transition, the page change ends when the new page has rendered.
		const renderedWithoutTransition = () => {
			navigation.complete.then(() => navEnd("render"), () => {});
		};
		if (!document.startViewTransition) return renderedWithoutTransition();
		// disable if page route remains the same
		if (
			navigation?.from?.route?.id === navigation?.to?.route?.id &&
			navigation?.from?.route?.id?.includes("/search")
		)
			return renderedWithoutTransition();
		// disable view transitions within the vault layout to avoid duplicate view-transition-names
		if (
			navigation?.from?.route?.id?.includes("/vault/") &&
			navigation?.to?.route?.id?.includes("/vault/")
		)
			return renderedWithoutTransition();

		return new Promise((resolve) => {
			const paths = [navigation.from?.url.pathname, navigation.to?.url.pathname] as const;
			let clearNames = nameBeanImages(...paths);
			const oldImages = countTransitionImages();
			const transition = document.startViewTransition(async () => {
				navMark("capture old", { oldImages });
				resolve();
				await navigation.complete;
				// Going back to search restores its list and scroll position in a
				// tick started before this one; wait so the bean is on screen.
				await tick();
				clearNames();
				clearNames = nameBeanImages(...paths);
				navMark("render", { newImages: countTransitionImages() });
			});
			trackViewTransition(transition);
			const onDone = () => clearNames();
			transition.finished.then(onDone, onDone);
			transition.ready.then(
				() => navMark("capture new"),
				(reason) => navMark("aborted", { reason: String(reason) }),
			);
			transition.finished.then(() => navEnd("animate"), () => navEnd("failed"));
		});
	});

	$effect(() => {
		if (pwaState.isInstallable && !pwaState.isRejected) {
			showPwaPrompt = true;
		}
	});

	import { mode } from "mode-watcher";

	import { loadIcons } from "iconify-icon";
	// Preload country flag icons
	loadIcons([
		"circle-flags:co",
		"circle-flags:et",
		"circle-flags:pa",
		"circle-flags:ke",
		"circle-flags:br",
		"circle-flags:cr",
		"circle-flags:gt",
		"circle-flags:in",
		"circle-flags:pe",
		"circle-flags:hn",
		"circle-flags:ec",
		"circle-flags:sv",
		"circle-flags:id",
		"circle-flags:rw",
		"circle-flags:mx",
		"circle-flags:ni",
		"circle-flags:ug",
		"circle-flags:cn",
		"circle-flags:tz",
		"circle-flags:bi",
		"circle-flags:bo",
		"circle-flags:ye",
		"circle-flags:vn",
		"circle-flags:mm",
		"circle-flags:pg",
		"circle-flags:tw",
		"circle-flags:jp",
		"circle-flags:gb",
		"circle-flags:us",
		"circle-flags:zm",
		"circle-flags:de",
		"circle-flags:cd",
		"circle-flags:tl",
		"circle-flags:th",
		"circle-flags:my",
		"circle-flags:do",
		"circle-flags:mg",
		"circle-flags:fj",
		"circle-flags:la",
		"circle-flags:ph",
		"circle-flags:cl",
		"circle-flags:za",
		"circle-flags:jm",
		"circle-flags:es",
	]);
</script>

<svelte:window bind:scrollY />
<svelte:head>
	{#if mode.current == "dark"}
		<meta name="theme-color" content="#0a0b1f" />
	{:else}
		<meta name="theme-color" content="#faf6f3" />
	{/if}

	<meta property="og:site_name" content={defaultSeo.siteName} />
	<meta property="og:locale" content={defaultSeo.locale} />
	<meta property="og:image" content={defaultOgImage} />
	<meta property="og:image:width" content="1200" />
	<meta property="og:image:height" content="630" />
	<meta name="twitter:card" content="summary_large_image" />
	<meta name="twitter:image" content={defaultOgImage} />

	{@html `<script type="application/ld+json">${safeJsonLdStringify({
		'@context': 'https://schema.org',
		'@type': 'Organization',
		name: defaultSeo.siteName,
		url: defaultSeo.siteUrl,
		logo: `${defaultSeo.siteUrl}/logo_full.png`,
		sameAs: ['https://github.com/dldx']
	})}</script>`}

	{@html `<script type="application/ld+json">${safeJsonLdStringify({
		'@context': 'https://schema.org',
		'@type': 'WebSite',
		name: defaultSeo.siteName,
		url: defaultSeo.siteUrl,
		potentialAction: {
			'@type': 'SearchAction',
			target: {
				'@type': 'EntryPoint',
				urlTemplate: `${defaultSeo.siteUrl}/search?q={search_term_string}`
			},
			'query-input': 'required name=search_term_string'
		}
	})}</script>`}
</svelte:head>
<ModeWatcher />
<Toaster />
<div class="relative flex flex-col min-h-screen">
	<header
		class={"top-0 z-50 sticky bg-background/95 supports-backdrop-filter:bg-background/80 backdrop-blur border-b w-full transition-transform duration-300 " +
			(headerVisible
				? "translate-y-0"
				: "-translate-y-full sm:translate-y-0")}
		style="view-transition-name: header"
	>
		<div class="flex justify-between items-center h-14">
			<div class="flex items-center">
				<a class="flex items-center space-x-2 sm:mx-6" href="/">
					<h1
						class="flex flex-1 items-center gap-2 font-bold text-xl"
					>
						<span class="w-8">{@html Logo}</span>
						<span class="relative">
							Kissaten
							<span
								class="top-0 -right-3 absolute px-1 border border-red-500/50 rounded-lg font-black text-[0.4rem] text-red-500/80 uppercase tracking-widest rotate-12 transform"
							>
								Beta
							</span>
						</span>
					</h1>
				</a>
				<!-- Desktop Navigation -->
				<nav
					class="hidden relative md:flex items-center p-1 font-medium text-sm"
				>
					<div class="bubble active"></div>
					<div class="bubble hover"></div>
					{#each navigationItems as { href, label, icon: Icon }}
						<a
							class={cn(
								"group flex items-center gap-1.5 px-3 py-1.5 transition-all nav-link",
								page.url.pathname.includes(href)
									? "active text-primary-foreground"
									: "text-muted-foreground hover:text-foreground",
							)}
							{href}
						>
							<Icon class="hidden lg:block w-4 h-4" />
							<span>{label}</span>
						</a>
					{/each}
				</nav>
			</div>

			<div class="flex items-center space-x-2 pr-2">
				<CurrencySelector />
				<!-- Theme Toggle Button -->
				<Button onclick={toggleMode} variant="outline" size="icon">
					<SunIcon
						class="w-[1.2rem] h-[1.2rem] rotate-0 dark:-rotate-90 scale-100 dark:scale-0 transition-all"
					/>
					<MoonIcon
						class="absolute w-[1.2rem] h-[1.2rem] rotate-90 dark:rotate-0 scale-0 dark:scale-100 transition-all"
					/>
					<span class="sr-only">Toggle theme</span>
				</Button>
				<!-- Auth Status Button -->
				<AuthStatusButton />

				{#if pwaState.isStandalone && typeof navigator !== "undefined" && navigator.share}
					<Button
						onclick={() => {
							navigator.share({
								title: document.title || "Kissaten",
								url: window.location.href,
							});
						}}
						variant="outline"
						size="icon"
					>
						<Share2 class="w-[1.2rem] h-[1.2rem]" />
						<span class="sr-only">Share</span>
					</Button>
				{/if}
			</div>
		</div>
	</header>
	<main class="flex-1 pb-0">
		{#if showOfflineBanner}
			<div class="flex items-center justify-center gap-2 bg-amber-500/10 text-amber-800 dark:text-amber-300 text-sm px-4 py-2">
				<WifiOff class="w-4 h-4" />
				You're offline — only previously saved or cached content is available
			</div>
		{/if}
		{#key page.url.pathname}
			{@render children()}
		{/key}
	</main>
	<footer class="mb-16 sm:mb-0 md:px-8 py-6 md:py-0 border-t">
		<div
			class="flex md:flex-row flex-col justify-center items-center gap-4 md:h-24 text-muted-foreground text-sm text-center text-balance leading-loose container"
		>
			<p class="text-center">
				Kissaten is an open data project by <a
					target="_blank"
					class="font-semibold hover:underline"
					href="https://github.com/dldx">Durand D'souza</a
				>.
			</p>
			<p class="text-center">
				If you spot any errors or have a suggestion, please <button
					type="button"
					onclick={openFeedbackDialog}
					class="font-medium hover:underline"
					>get in touch :)</button
				>
			</p>
		</div>
	</footer>

	<!-- Mobile Bottom Toolbar -->
	<div
		class="md:hidden right-0 bottom-0 left-0 z-50 fixed bg-background/95 supports-backdrop-filter:bg-background/80 backdrop-blur pb-safe border-t"
		style="view-transition-name: header-mobile"
	>
		<nav class="relative flex justify-around items-center p-1 dark:p-0">
			<div class="bubble active"></div>
			<div class="bubble hover"></div>
			{#each navigationItems as { href, label, icon: Icon }}
				<a
					class={cn(
						"z-10 relative flex flex-col justify-center items-center p-2 rounded-md w-full transition-all nav-link",
						page.url.pathname.includes(href)
							? "active text-primary-foreground"
							: "text-muted-foreground hover:text-foreground",
					)}
					{href}
				>
					<Icon class="mb-1 w-5 h-5" />
					<span class="font-medium text-[0.65rem] text-center"
						>{label}</span
					>
				</a>
			{/each}
		</nav>
	</div>
</div>

<FeedbackDialog />

{#if showPwaPrompt}
	<PWAInstallPrompt onDismiss={() => (showPwaPrompt = false)} />
{/if}

{#if showLoader}
	<div
		class="z-50 fixed inset-0 flex justify-center items-center bg-background/80 backdrop-blur-sm"
	>
		<div class="flex flex-col items-center gap-4">
			<LoadingSpinner />
			<p class="text-muted-foreground text-sm">{loadingMessage}</p>
		</div>
	</div>
{/if}

<style>
	@keyframes fade-in {
		from {
			opacity: 0;
		}
	}

	@keyframes fade-out {
		to {
			opacity: 0;
		}
	}

	@keyframes slide-from-right {
		from {
			transform: translateX(60px);
		}
	}

	@keyframes slide-to-left {
		to {
			transform: translateX(-30px);
		}
	}

	:root::view-transition-old(root) {
		animation:
			90ms cubic-bezier(0.4, 0, 1, 1) both fade-out,
			300ms cubic-bezier(0.4, 0, 0.2, 1) both slide-to-left;
	}

	:root::view-transition-new(root) {
		animation:
			210ms cubic-bezier(0, 0, 0.2, 1) 90ms both fade-in,
			300ms cubic-bezier(0.4, 0, 0.2, 1) both slide-from-right;
	}
	@media (prefers-reduced-motion) {
		::view-transition-group(*),
		::view-transition-old(*),
		::view-transition-new(*) {
			animation: none !important;
		}
	}

	.nav-link {
		position: relative;
		z-index: 10;
	}

	.nav-link:hover {
		anchor-name: --nav-hover;
	}

	.nav-link.active {
		anchor-name: --nav-active;
	}

	.bubble {
		position: absolute;
		transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1);
		border-radius: var(--radius-sm);
		pointer-events: none;
		inset: anchor(top) anchor(right) anchor(bottom) anchor(left);
	}

	.bubble.active {
		position-anchor: --nav-active;
		z-index: 2;
		background: var(--color-primary);
	}

	.bubble.hover {
		z-index: 1;
		background: var(--color-accent);
		position-anchor: --nav-hover;
		opacity: 0;
	}

	nav:has(.nav-link:hover) .bubble.hover {
		opacity: 0.15;
	}
</style>
