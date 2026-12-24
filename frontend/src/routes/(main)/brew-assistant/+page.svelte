<script lang="ts">
	import { onMount } from "svelte";
	import { fade } from "svelte/transition";
	import { browser } from "$app/environment";
	import { Button } from "$lib/components/ui/button/index.js";
	import { Badge } from "$lib/components/ui/badge/index.js";
	import * as Popover from "$lib/components/ui/popover/index.js";
	import {
		Card,
		CardContent,
		CardDescription,
		CardHeader,
		CardTitle,
	} from "$lib/components/ui/card/index.js";
	import { Input } from "$lib/components/ui/input/index.js";
	import { userSettings } from "$lib/stores/userSettings.svelte";
	import {
		db,
		getTastingHistory,
		getRecipesForBean,
		saveBrewRecipe,
		updateRecipeFeedback,
		markRecipeUsed,
		trackBeanView,
		type TastingSession,
		type GeneratedRecipe,
		type LocalBrewRecipe
	} from "$lib/db/localdb";
	import { runGlobalSync } from "$lib/sync/syncManager.svelte";
	import { getBrewToken } from "$lib/api/brew.remote";
	import { api, type CoffeeBean } from "$lib/api";
	import BeanSearchCombobox from "$lib/components/tasting/BeanSearchCombobox.svelte";
	import {
		Play,
		Pause,
		RotateCcw,
		Video,
		CheckCircle,
		Volume2,
		VolumeX,
		Thermometer,
		Scale,
		Settings,
		ChevronLeft,
		Zap,
		User,
		Info,
		Coffee,
    FlaskConical,
		CheckCircle2,
		AlertCircle,
		ThumbsUp,
		ThumbsDown,
		ClipboardList,
		Plus,
		Trash2,
		Save,
		Eye,
		Shield,
		History,
		X,
		ArrowRight
	} from "lucide-svelte";
	import LoadingIcon from "virtual:icons/line-md/loading-twotone-loop";

	let { data } = $props();

	// App State
	let savedBeansList = $state<{ label: string; urlPath: string; data: CoffeeBean; notes?: string }[]>([]);
	let savedBeanPaths = $state<string[]>([]);
	let selectedBeanUrlPath = $state<string | null | undefined>("");
	let selectedBeanDetails = $state<CoffeeBean | null>(null);
	let isCustomDose = $state(false);

	// Persisted State (initialized from localStorage to prevent overwrite bugs)
	let doseG = $state<number>(browser ? Number(localStorage.getItem("brew_dose_g") || 15.0) : 15.0);
	let selectedBrewer = $state<string>(browser ? localStorage.getItem("brew_selected_brewer") || "V60" : "V60");
	let userBrewers = $state<string[]>(browser ? JSON.parse(localStorage.getItem("brew_user_brewers") || "[]") : []);
	let selectedGrinder = $state<string>(browser ? localStorage.getItem("brew_selected_grinder") || "Comandante C40" : "Comandante C40");
	let userGrinders = $state<string[]>(browser ? JSON.parse(localStorage.getItem("brew_user_grinders") || "[]") : []);
	let soundEnabled = $state<boolean>(browser ? localStorage.getItem("brew_sound_enabled") !== "false" : true);

	// First-visit walkthrough (dismissed permanently via localStorage)
	let showIntro = $state(browser ? localStorage.getItem("brew_intro_dismissed") !== "true" : true);

	function dismissIntro() {
		showIntro = false;
		if (browser) localStorage.setItem("brew_intro_dismissed", "true");
	}

	// UI state for adding new equipment
	let isAddingBrewer = $state(false);
	let newBrewerName = $state("");
	let isAddingGrinder = $state(false);
	let newGrinderName = $state("");

	let additionalGuidance = $state<string>("");

	// Fetch status
	let isLoadingBeans = $state(true);
	let isGenerating = $state(false);
	let errorMsg = $state("");

	// Loaded Recipe
	// Recipe Storage & Suggestions
	let currentLocalRecipeId = $state<number | null>(null);
	let pastRecipes = $state<LocalBrewRecipe[]>([]);
	let showSuggestions = $state(false);

	let recipe = $state<GeneratedRecipe | null>(null);
	let recipeSection = $state<HTMLDivElement | null>(null);
	let scrollToRecipeOnNext = $state(false);

	// After a fresh recipe is generated, scroll it into view so it isn't
	// hidden below the fold on smaller screens. Only fires on generation,
	// not when loading a past recipe.
	$effect(() => {
		if (recipe && scrollToRecipeOnNext) {
			scrollToRecipeOnNext = false;
			requestAnimationFrame(() => {
				recipeSection?.scrollIntoView({ behavior: "smooth" });
			});
		}
	});

	// Brewing Live State
	let isTimerRunning = $state(false);
	let elapsedTime = $state(0); // in seconds
	let timerInterval: any = null;
	let currentStepId = $state<number | null>(null);
	let stepProgress = $state(0); // 0 to 100

	// Derived info for the upcoming step
	let nextStepInfo = $derived.by(() => {
		if (!recipe) return null;

		// If timer hasn't started, next is the first step
		if (elapsedTime === 0) {
			const first = recipe.steps[0];
			if (!first) return null;
			return { title: first.title, startTime: first.time_range.split(/[-to]/)[0].trim() };
		}

		if (currentStepId === null) return null;

		const currentIndex = recipe.steps.findIndex(s => s.id === currentStepId);
		if (currentIndex === -1 || currentIndex >= recipe.steps.length - 1) return null;

		const next = recipe.steps[currentIndex + 1];
		return {
			title: next.title,
			startTime: next.time_range.split(/[-to]/)[0].trim()
		};
	});

	// Screen Wake Lock state to keep screen on during brewing
	let wakeLock = $state<any>(null);

	async function requestWakeLock() {
		if (!browser || !('wakeLock' in navigator) || wakeLock) return;
		try {
			wakeLock = await (navigator as any).wakeLock.request('screen');
			wakeLock.addEventListener('release', () => {
				wakeLock = null;
			});
		} catch (err) {
			console.warn("Screen Wake Lock failed:", err);
		}
	}

	async function releaseWakeLock() {
		if (wakeLock) {
			try {
				await wakeLock.release();
				wakeLock = null;
			} catch (err) {
				console.error("Wake Lock release failed:", err);
			}
		}
	}

	$effect(() => {
		if (isTimerRunning) {
			requestWakeLock();
		} else {
			releaseWakeLock();
		}
	});

	// Re-acquire wake lock when tab becomes visible again
	$effect(() => {
		if (browser && 'wakeLock' in navigator) {
			const handleVisibilityChange = () => {
				if (document.visibilityState === 'visible' && isTimerRunning) {
					requestWakeLock();
				}
			};
			document.addEventListener("visibilitychange", handleVisibilityChange);
			return () => {
				document.removeEventListener("visibilitychange", handleVisibilityChange);
			};
		}
	});

	// Suggestion Engine: Watch for bean changes and load past recipes
	$effect(() => {
		if (selectedBeanUrlPath && selectedBeanUrlPath !== "custom") {
			// Clear current recipe when bean changes to prevent stale UI
			recipe = null;
			currentLocalRecipeId = null;
			elapsedTime = 0;
			isTimerRunning = false;
			clearInterval(timerInterval);

			getRecipesForBean(selectedBeanUrlPath).then(recipes => {
				pastRecipes = recipes;
				showSuggestions = recipes.length > 0;
			});
		} else {
			pastRecipes = [];
			showSuggestions = false;
			if (selectedBeanUrlPath === "custom") {
				recipe = null;
				currentLocalRecipeId = null;
			}
		}
	});

	$effect(() => {
		if (selectedBeanUrlPath && selectedBeanUrlPath !== "custom" && selectedBeanDetails) {
			trackBeanView($state.snapshot(selectedBeanDetails));
		}
	});

	function loadPastRecipe(past: LocalBrewRecipe) {
		recipe = past.recipeData;
		currentLocalRecipeId = past.id!;
		currentStepId = recipe.steps.length > 0 ? recipe.steps[0].id : null;

		// Load parameters too
		doseG = past.parameters.doseG;
		selectedBrewer = past.parameters.brewer;
		selectedGrinder = past.parameters.grinder;

		markRecipeUsed(past.id!);
	}

	// Re-hydrated Selected Bean Fields
	// Origin context for the brew engine. Custom beans carry the same
	// Bean[] origin shape as catalog beans, so this works for both.
	function extractOriginInfo(b: CoffeeBean) {
		const origins = b.origins ?? [];
		const uniq = (xs: (string | null | undefined)[]) => [...new Set(xs.filter(Boolean))] as string[];
		return {
			origin: uniq(origins.map(o => o.country_full_name || o.country)).join(", "),
			origin_region: uniq(origins.map(o => o.region)).join(", "),
			producer: uniq(origins.map(o => o.producer || o.farm)).join(", ")
		};
	}

	let currentBeanInfo = $derived.by(() => {
		if (!selectedBeanUrlPath || selectedBeanUrlPath === "custom") {
			return {
				name: "Custom Coffee Bean",
				roaster: "Custom Roaster",
				process: "Washed",
				variety: "Arabica",
				roast_level: "Medium-Light",
				roast_profile: "Filter",
				description: "",
				tasting_notes: [],
				personal_notes: "",
				origin: "",
				origin_region: "",
				producer: ""
			};
		}
		if (selectedBeanDetails) {
			const b = selectedBeanDetails;
			const varieties = b.origins ? b.origins.map(o => o.variety).filter(Boolean).join(", ") : "";
			const processes = b.origins ? b.origins.map(o => o.process).filter(Boolean).join(", ") : "";
			const found = savedBeansList.find(item => item.urlPath === selectedBeanUrlPath);
			return {
				name: b.name,
				roaster: b.roaster,
				process: processes || b.roast_profile || "Unknown Process",
				variety: varieties || "Unknown Variety",
				roast_level: b.roast_level || "Medium-Light",
				roast_profile: b.roast_profile || "Filter",
				description: b.description || "",
				tasting_notes: b.tasting_notes ? b.tasting_notes.map((n: any) => typeof n === "string" ? n : n.note) : [],
				personal_notes: found?.notes || "",
				...extractOriginInfo(b)
			};
		}
		const found = savedBeansList.find(b => b.urlPath === selectedBeanUrlPath);
		if (found) {
			const b = found.data;
			const varieties = b.origins ? b.origins.map(o => o.variety).filter(Boolean).join(", ") : "";
			const processes = b.origins ? b.origins.map(o => o.process).filter(Boolean).join(", ") : "";
			return {
				name: b.name,
				roaster: b.roaster,
				process: processes || b.roast_profile || "Unknown Process",
				variety: varieties || "Unknown Variety",
				roast_level: b.roast_level || "Medium-Light",
				roast_profile: b.roast_profile || "Filter",
				description: b.description || "",
				tasting_notes: b.tasting_notes ? b.tasting_notes.map((n: any) => typeof n === "string" ? n : n.note) : [],
				personal_notes: found.notes || "",
				...extractOriginInfo(b)
			};
		}
		return null;
	});

	// Save brew configurations to localStorage
	$effect(() => {
		if (browser) {
			localStorage.setItem("brew_dose_g", String(doseG));
			localStorage.setItem("brew_selected_brewer", selectedBrewer);
			localStorage.setItem("brew_user_brewers", JSON.stringify(userBrewers));
			localStorage.setItem("brew_selected_grinder", selectedGrinder);
			localStorage.setItem("brew_user_grinders", JSON.stringify(userGrinders));
			localStorage.setItem("brew_sound_enabled", String(soundEnabled));
		}
	});

	function addBrewer() {
		const name = newBrewerName.trim();
		if (name && !userBrewers.includes(name)) {
			userBrewers = [...userBrewers, name];
			selectedBrewer = name;
			newBrewerName = "";
			isAddingBrewer = false;
		}
	}

	function deleteBrewer(name: string) {
		userBrewers = userBrewers.filter(b => b !== name);
		if (selectedBrewer === name) selectedBrewer = "V60";
	}

	function addGrinder() {
		const name = newGrinderName.trim();
		if (name && !userGrinders.includes(name)) {
			userGrinders = [...userGrinders, name];
			selectedGrinder = name;
			newGrinderName = "";
			isAddingGrinder = false;
		}
	}

	function deleteGrinder(name: string) {
		userGrinders = userGrinders.filter(g => g !== name);
		if (selectedGrinder === name) selectedGrinder = "Comandante C40";
	}

	// Sound oscillator helper to play clean browser alerts without file links
	function playSound(type: 'start' | 'next' | 'complete' = 'next') {
		if (!soundEnabled || typeof window === 'undefined') return;
		try {
			const ctx = new (window.AudioContext || (window as any).webkitAudioContext)();
			const osc = ctx.createOscillator();
			const gain = ctx.createGain();
			osc.connect(gain);
			gain.connect(ctx.destination);

			if (type === 'start') {
				osc.type = 'sine';
				osc.frequency.setValueAtTime(523.25, ctx.currentTime); // C5
				osc.frequency.setValueAtTime(659.25, ctx.currentTime + 0.12); // E5
				gain.gain.setValueAtTime(0.08, ctx.currentTime);
				gain.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.35);
				osc.start();
				osc.stop(ctx.currentTime + 0.35);
			} else if (type === 'next') {
				osc.type = 'sine';
				osc.frequency.setValueAtTime(587.33, ctx.currentTime); // D5
				osc.frequency.setValueAtTime(880.00, ctx.currentTime + 0.1); // A5
				gain.gain.setValueAtTime(0.08, ctx.currentTime);
				gain.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.25);
				osc.start();
				osc.stop(ctx.currentTime + 0.25);
			} else if (type === 'complete') {
				osc.type = 'triangle';
				osc.frequency.setValueAtTime(261.63, ctx.currentTime); // C4
				osc.frequency.setValueAtTime(329.63, ctx.currentTime + 0.15); // E4
				osc.frequency.setValueAtTime(392.00, ctx.currentTime + 0.3); // G4
				osc.frequency.setValueAtTime(523.25, ctx.currentTime + 0.45); // C5
				gain.gain.setValueAtTime(0.12, ctx.currentTime);
				gain.gain.exponentialRampToValueAtTime(0.01, ctx.currentTime + 0.82);
				osc.start();
				osc.stop(ctx.currentTime + 0.82);
			}
		} catch (e) {
			console.warn("Audio Context beep failed", e);
		}
	}

	onMount(async () => {
		if (browser) {
			try {
				const [savedLocal, customLocal] = await Promise.all([
					db.savedBeans.filter(b => !b.deletedAt).toArray(),
					db.customBeans.filter(b => !b.deletedAt).toArray()
				]);

				const list: typeof savedBeansList = [];

				for (const s of savedLocal) {
					if (s.beanData) {
						list.push({
							label: `${s.beanData.name} (${s.beanData.roaster})`,
							urlPath: s.beanUrlPath,
							data: s.beanData,
							notes: s.notes || ""
						});
					}
				}

				for (const c of customLocal) {
					if (c.beanData) {
						list.push({
							label: `${c.beanData.name} — Custom (${c.beanData.roaster})`,
							urlPath: c.beanUrlPath,
							data: c.beanData,
							notes: ""
						});
					}
				}

				savedBeansList = list;
				savedBeanPaths = [
					...savedLocal.map(b => b.beanUrlPath),
					...customLocal.map(b => b.beanUrlPath)
				];

				// Preload from context if provided
				if (data.beanUrlPath) {
					const hasBean = list.find(b => b.urlPath === data.beanUrlPath);
					if (hasBean) {
						selectedBeanUrlPath = data.beanUrlPath;
						selectedBeanDetails = hasBean.data;
					} else {
						// Download bean metadata from core catalog
						await fetchBeanInfoFromAPI(data.beanUrlPath);
					}
				} else {
					selectedBeanUrlPath = "";
				}
			} catch (e) {
				console.error("Failed to list saved beans", e);
				selectedBeanUrlPath = "";
			} finally {
				isLoadingBeans = false;
			}
		}
	});

	async function fetchBeanInfoFromAPI(urlPath: string) {
		try {
			// Use the API search by path for better robustness and support for all URL structures
			const res = await api.searchBeansByPaths([urlPath]);
			if (res.success && res.data && res.data.length > 0) {
				const apiBean = res.data[0];
				savedBeansList = [{
					label: `${apiBean.name} (${apiBean.roaster})`,
					urlPath,
					data: apiBean,
					notes: ""
				}, ...savedBeansList];
				selectedBeanUrlPath = urlPath;
				selectedBeanDetails = apiBean;
			}
		} catch (err) {
			console.error("Could not fetch remote bean from API catalog", err);
			selectedBeanUrlPath = "";
		}
	}

	function truncate(text: string, max = 80): string {
		if (!text) return "";
		return text.length > max ? text.slice(0, max - 1).trimEnd() + "…" : text;
	}

	function formatTastingForAI(t: TastingSession): string {
		const notes = t.brewingNotes!.trim();
		const beanLabel = t.beanName || t.sourceBean || "Unknown Bean";
		const roasterLabel = t.roasterName || "Unknown Roaster";

		const beanDetails: string[] = [];
		if (t.beanData) {
			if (t.beanData.roast_level) beanDetails.push(`Roast Level: ${t.beanData.roast_level}`);
			if (t.beanData.roast_profile) beanDetails.push(`Roast Profile: ${t.beanData.roast_profile}`);

			if (t.beanData.origins && t.beanData.origins.length > 0) {
				const origins = t.beanData.origins;
				const originsProps = origins.map((org, idx) => {
					const detail = [];
					if (org.country_full_name || org.country) detail.push(`Origin: ${org.country_full_name || org.country}`);
					if (org.region) detail.push(`Region: ${org.region}`);
					if (org.process) detail.push(`Process: ${org.process}`);
					if (org.variety) detail.push(`Variety: ${org.variety}`);
					if (org.elevation_min || org.elevation_max) {
						const elev = org.elevation_min === org.elevation_max
							? `${org.elevation_min}m`
							: `${org.elevation_min}-${org.elevation_max}m`;
						detail.push(`Elevation: ${elev}`);
					}
					return `Origin-${idx + 1}[${detail.join(", ")}]`;
				}).join(" ");
				if (originsProps) beanDetails.push(originsProps);
			}
		}

		const sessionRatings: string[] = [];
		if (t.basics) {
			const basicsList = Object.entries(t.basics)
				.filter(([_, val]) => val)
				.map(([key, val]) => `${key}: ${val}`);
			if (basicsList.length > 0) {
				sessionRatings.push(`Basics(${basicsList.join(", ")})`);
			}
		}
		if (t.mouthfeel) {
			const mouthfeelList = Object.entries(t.mouthfeel)
				.filter(([_, val]) => val)
				.map(([key, val]) => `${key}: ${val}`);
			if (mouthfeelList.length > 0) {
				sessionRatings.push(`Mouthfeel(${mouthfeelList.join(", ")})`);
			}
		}
		if (t.intensity) {
			const intensityList = Object.entries(t.intensity)
				.filter(([_, val]) => typeof val === "number" || val)
				.map(([key, val]) => `${key}: ${val}`);
			if (intensityList.length > 0) {
				sessionRatings.push(`Intensity(${intensityList.join(", ")})`);
			}
		}
		if (t.selectedNotes && t.selectedNotes.length > 0) {
			sessionRatings.push(`Flavor Notes: ${t.selectedNotes.join(", ")}`);
		}

		const formattedDate = t.date ? new Date(t.date).toLocaleDateString() : "Unknown Date";
		const beanInfoStr = beanDetails.length > 0 ? ` {${beanDetails.join(" | ")}}` : "";
		const ratingsStr = sessionRatings.length > 0 ? ` [Profile: ${sessionRatings.join(" | ")}]` : "";

		return `On ${formattedDate}, brewed ${beanLabel} by ${roasterLabel}${beanInfoStr}${ratingsStr} -> Note: "${notes}"`;
	}

	type AiCachedSession = {
		session: TastingSession;
		formatted: string;
	};

	let aiSessionsCache = $state<{ entries: AiCachedSession[] } | null>(null);
	let isLoadingAiSessions = $state(false);

	async function loadAiSessions(force = false) {
		if (isLoadingAiSessions) return;
		if (!force && aiSessionsCache) return;
		isLoadingAiSessions = true;
		try {
			const tastings = await getTastingHistory();
			const entries: AiCachedSession[] = tastings
				.filter(t => t.brewingNotes && t.brewingNotes.trim().length > 4)
				.map(t => ({ session: t, formatted: formatTastingForAI(t) }));
			aiSessionsCache = { entries };
		} catch (e) {
			console.error("Failed to load past brewing notes", e);
			aiSessionsCache = { entries: [] };
		} finally {
			isLoadingAiSessions = false;
		}
	}

	let popoverOpen = $state(false);
	$effect(() => {
		if (popoverOpen) {
			loadAiSessions();
		}
	});

	function isSameBeanAsSelected(t: TastingSession): boolean {
		if (!currentBeanInfo) return false;
		const selectedName = currentBeanInfo.name?.trim().toLowerCase();
		if (!selectedName) return false;

		// Prefer URL-path match when both sides have one
		if (selectedBeanUrlPath && t.beanUrlPath) {
			return t.beanUrlPath === selectedBeanUrlPath;
		}

		// Fallback: name match (and roaster match when both are known)
		const tName = (t.beanName || t.sourceBean || "").trim().toLowerCase();
		if (tName !== selectedName) return false;
		const selectedRoaster = currentBeanInfo.roaster?.trim().toLowerCase();
		const tRoaster = (t.roasterName || "").trim().toLowerCase();
		if (!selectedRoaster || !tRoaster) return true;
		return tRoaster === selectedRoaster;
	}

	let partitionedNotes = $derived.by(() => {
		const sameBean: AiCachedSession[] = [];
		const otherBeans: AiCachedSession[] = [];
		if (aiSessionsCache) {
			for (const entry of aiSessionsCache.entries) {
				if (isSameBeanAsSelected(entry.session)) {
					sameBean.push(entry);
				} else {
					otherBeans.push(entry);
				}
			}
		}
		return { sameBean, otherBeans };
	});

	let activeBrewerForPreview = $derived(
		(selectedBrewer === "add-new" && newBrewerName.trim())
			? newBrewerName.trim()
			: selectedBrewer
	);
	let activeGrinderForPreview = $derived(
		(selectedGrinder === "add-new" && newGrinderName.trim())
			? newGrinderName.trim()
			: selectedGrinder
	);

	async function generateRecipe() {
		if (!currentBeanInfo) return;
		isGenerating = true;
		errorMsg = "";
		recipe = null;

		// Stop any ticking timer
		resetBrewTracker();

		try {
			// Phase 1: Retrieve signed JWT Authorization token from SvelteKit query endpoint
			const token = await getBrewToken();

			const activeBrewer = activeBrewerForPreview || "Brewer";
			const activeGrinder = activeGrinderForPreview || "Grinder";

			// Ensure the past-sessions cache is populated so the data sent to the
			// AI matches exactly what the transparency popover previews.
			if (!aiSessionsCache) {
				await loadAiSessions();
			}

			const notesForThisBean = partitionedNotes.sameBean.map(e => e.formatted);
			const notesForOtherBeans = partitionedNotes.otherBeans.map(e => e.formatted);

			// Phase 2: Call secured FastAPI backend recipe generator
			const requestPayload = {
				bean_name: currentBeanInfo.name,
				roaster_name: currentBeanInfo.roaster,
				process: currentBeanInfo.process,
				variety: currentBeanInfo.variety,
				origin: currentBeanInfo.origin || null,
				origin_region: currentBeanInfo.origin_region || null,
				producer: currentBeanInfo.producer || null,
				roast_level: currentBeanInfo.roast_level,
				roast_profile: currentBeanInfo.roast_profile,
				description: currentBeanInfo.description,
				tasting_notes: currentBeanInfo.tasting_notes,
				personal_notes: currentBeanInfo.personal_notes,
				additional_guidance: additionalGuidance,
				bean_url_path: selectedBeanUrlPath && selectedBeanUrlPath !== "custom" ? selectedBeanUrlPath : null,
				previous_brewing_notes: {
					for_this_bean: notesForThisBean,
					for_other_beans: notesForOtherBeans
				},
				// Server-side curation input: the raw sessions are re-filtered,
				// ranked and enriched on the backend (Jev brew-context pipeline).
				// previous_brewing_notes above stays as the graceful fallback.
				raw_sessions: (aiSessionsCache?.entries ?? []).map(e => ({
					date: e.session.date,
					name: e.session.name,
					brewingNotes: e.session.brewingNotes,
					selectedNotes: e.session.selectedNotes,
					sourceBean: e.session.sourceBean,
					beanUrlPath: e.session.beanUrlPath,
					beanName: e.session.beanName,
					roasterName: e.session.roasterName,
					intensity: e.session.intensity,
					mouthfeel: e.session.mouthfeel,
					basics: e.session.basics
				})),
				parameters: {
					dose_g: doseG,
					brewer: activeBrewer || "Brewer",
					grinder: activeGrinder || "Grinder"
				}
			};

			const response = await fetch("/api/v1/brew-assistant/recipe", {
				method: "POST",
				headers: {
					"Content-Type": "application/json",
					"Authorization": `Bearer ${token}`
				},
				body: JSON.stringify(requestPayload)
			});

			if (!response.ok) {
				let errDetail = "";
				try {
					const rawText = await response.text();
					if (rawText) {
						try {
							const errBody = JSON.parse(rawText);
							errDetail = errBody.detail || errBody.message || "";
						} catch {
							// Non-JSON error body (e.g. nginx 504 Gateway Timeout HTML)
						}
					}
				} catch {
					// Ignore body read errors
				}
				if (!errDetail) {
					errDetail = response.status === 504
						? "The server timed out while generating your recipe. Please try again."
						: `Server error (${response.status}) while analyzing coffee data.`;
				}
				throw new Error(errDetail);
			}

			recipe = await response.json();

			// Hydrate the visual tracking status for the new recipe
			if (recipe) {
				currentStepId = recipe.steps.length > 0 ? recipe.steps[0].id : null;

				// Save locally (initial save is not synced until thumbs up)
				currentLocalRecipeId = await saveBrewRecipe({
					beanUrlPath: selectedBeanUrlPath || "custom",
					recipeData: recipe,
					parameters: {
						doseG: doseG,
						brewer: activeBrewer || "Brewer",
						grinder: activeGrinder || "Grinder"
					},
					feedback: null,
					isSaved: false,
					lastUsedAt: Date.now()
				});

				// Refresh past recipes so the feedback UI can find this new record
				if (selectedBeanUrlPath) {
					pastRecipes = await getRecipesForBean(selectedBeanUrlPath);
				}

				// Scroll down to the freshly generated recipe
				scrollToRecipeOnNext = true;
			}
		} catch (e: any) {
			console.error("Failed to generate custom brew recipe:", e);
			errorMsg = e.message || "Network request failed. Please check internet connection.";
		} finally {
			isGenerating = false;
		}
	}

	async function handleFeedback(vote: 'up' | 'down') {
		if (currentLocalRecipeId === null) return;

		const currentFeedback = recipe ? pastRecipes.find(r => r.id === currentLocalRecipeId)?.feedback : null;

		// If clicking the same button, toggle off (null)
		const newFeedback = currentFeedback === vote ? null : vote;

		await updateRecipeFeedback(currentLocalRecipeId, newFeedback);

		// If thumbs up, trigger a global sync in background
		if (newFeedback === 'up') {
			runGlobalSync({ silent: true });
		}

		// Refresh past recipes to update UI state if needed
		if (selectedBeanUrlPath) {
			pastRecipes = await getRecipesForBean(selectedBeanUrlPath);
		}
	}

	// Live Brewing Timer Engine
	function toggleTimer() {
		if (isTimerRunning) {
			clearInterval(timerInterval);
			isTimerRunning = false;
		} else {
			if (elapsedTime === 0) {
				playSound('start');
			}
			isTimerRunning = true;
			analyzeCurrentActiveStep();
			timerInterval = setInterval(() => {
				elapsedTime += 1;
				analyzeCurrentActiveStep();
			}, 1000);
		}
	}

	function resetBrewTracker() {
		clearInterval(timerInterval);
		isTimerRunning = false;
		elapsedTime = 0;
		stepProgress = 0;
		currentStepId = recipe ? (recipe.steps.length > 0 ? recipe.steps[0].id : null) : null;
	}

	function formatClock(totalSeconds: number): string {
		const mins = Math.floor(totalSeconds / 60);
		const secs = totalSeconds % 60;
		return `${mins}:${secs.toString().padStart(2, "0")}`;
	}

	// Evaluates the active step based on time ranges returned from Gemini
	// Example time_range string formats: "0:00 - 0:30", "0:30 - 1:15", "1:15 - 2:00", "2:00 to 2:15"
	function analyzeCurrentActiveStep() {
		if (!recipe) return;

		let foundActive = false;

		for (const step of recipe.steps) {
			const timeRange = step.time_range.replace(/\s+/g, "").toLowerCase();
			if (!timeRange) continue;

			// Extract digits, translating words like "to" or "-" to start/end delimiters
			// Handles "0:00-0:30", "0:30to1:15" or singular "2:00"
			const delim = timeRange.includes("to") ? "to" : (timeRange.includes("-") ? "-" : null);

			let startSec = 0;
			let endSec: number | null = null;

			if (delim) {
				const parts = timeRange.split(delim);
				startSec = timeToSeconds(parts[0]);
				endSec = timeToSeconds(parts[1]);
			} else {
				// Single exact or trailing step representation
				startSec = timeToSeconds(timeRange);
			}

			// A step anchored at 0:00 with no positive duration (e.g. time_range "0:00")
			// is a "prep before beginning" step. It must never become the running
			// active step, otherwise the timer would start there instead of the
			// first real timed step (e.g. "0:00 - 0:45").
			if (startSec === 0 && (endSec === null || endSec === startSec)) {
				continue;
			}

			if (endSec !== null) {
				if (elapsedTime >= startSec && elapsedTime < endSec) {
					if (currentStepId !== step.id) {
						currentStepId = step.id;
						playSound('next');
					}

					// Calculate progress within current step
					const duration = endSec - startSec;
					const elapsedInStep = elapsedTime - startSec;
					stepProgress = duration > 0 ? (elapsedInStep / duration) * 100 : 0;

					foundActive = true;
					break;
				}
			} else {
				if (elapsedTime >= startSec) {
					if (currentStepId !== step.id) {
						currentStepId = step.id;
						playSound('next');
					}

					// For single time steps, we can't easily calculate progress unless we look at the next step
					// So we'll just set it to 0 or 100
					stepProgress = 0;

					foundActive = true;
					break;
				}
			}
		}

		if (!foundActive) {
			stepProgress = 0;
		}

		// Check if timer exceeds the cumulative drawdown time range
		if (recipe.steps.length > 0) {
			const lastStep = recipe.steps[recipe.steps.length - 1];
			const lastTimeParts = lastStep.time_range.replace(/\s+/g, "").toLowerCase().split(/[-to]/);
			const endCap = lastTimeParts.length > 1 ? timeToSeconds(lastTimeParts[1]) : timeToSeconds(lastTimeParts[0]) + 30;

			if (elapsedTime >= endCap) {
				if (currentStepId !== null) {
					playSound('complete');
					// Mark all checked
					currentStepId = null;
				}
			}
		}
	}

	function timeToSeconds(timeStr: string): number {
		const parts = timeStr.trim().split(":");
		if (parts.length === 2) {
			return parseInt(parts[0]) * 60 + parseInt(parts[1]);
		}
		const parsed = parseInt(timeStr);
		return isNaN(parsed) ? 0 : parsed;
	}

</script>

<svelte:head>
	<title>Interactive Coffee Brewing Assistant — Kissaten</title>
	<meta name="description" content="A beta hand-brewing assistant that offers tailored recipe directions, grind recommendation ticks, and step-by-step scaling stopwatch." />
</svelte:head>

<div class="mx-auto px-4 py-8 max-w-7xl container">
	<!-- Mini app layout header -->
	<div class="flex md:flex-row flex-col justify-between items-start md:items-center gap-4 mb-8 pb-6 border-b">
		<div>
			<h1 class="flex items-center gap-3 font-bold dark:text-cyan-100 text-3xl md:text-4xl tracking-tight">
				<FlaskConical class="w-8 h-8 text-amber-500 animate-pulse" />
				Brewing Assistant
			</h1>
			<p class="mt-1 text-muted-foreground text-sm">
				Generate custom brew recipes tailored to your saved coffee beans and historical tasting notes. Follow step-by-step brewing instructions with an integrated timer and grind recommendations.
			</p>
		</div>
		<div class="flex items-center gap-2">
			<Button variant="outline" href="/search" class="text-sm">
				<ChevronLeft class="mr-1.5 w-4 h-4" />
				Back to search
			</Button>
			<button class="bg-muted hover:opacity-80 p-2 rounded-lg transition-all" onclick={() => soundEnabled = !soundEnabled} title={soundEnabled ? "Mute sounds" : "Unmute sounds"}>
				{#if soundEnabled}
					<Volume2 class="w-5 h-5 text-muted-foreground" />
				{:else}
					<VolumeX class="w-5 h-5 text-red-400" />
				{/if}
			</button>
		</div>
	</div>

	<!-- Beta Access Gate -->
	{#if !userSettings.betaEnabled}
		<Card class="bg-amber-500/5 shadow-lg mx-auto mt-12 border-amber-500/30 max-w-xl">
			<CardHeader class="flex flex-col items-center text-center">
				<div class="bg-amber-500/10 mb-2 p-3 rounded-full">
					<Zap class="w-8 h-8 text-amber-500 animate-bounce" />
				</div>
				<CardTitle class="font-bold dark:text-amber-300 text-2xl">Beta Access Required</CardTitle>
				<CardDescription class="md:px-6 text-muted-foreground">
					The Brewing Assistant feature is for Kissaten Beta testers only. Contact me if you're interested in becoming one!
				</CardDescription>
			</CardHeader>
			<CardContent class="flex flex-col items-center">
				<p class="mb-6 text-muted-foreground text-sm text-center leading-relaxed">
					To start brewing with custom recipes, go to your Profile Settings, activate your developer beta privilege role, and toggle "Beta Features" on.
				</p>
				<div class="flex gap-4">
					<Button href="/profile">Configure Profile</Button>
					<Button variant="outline" href="/search">Explore Catalog</Button>
				</div>
			</CardContent>
		</Card>
	{:else}
		<!-- Main Interactive Interface -->
		{#if showIntro}
			<Card class="relative bg-cyan-500/5 mb-8 border-cyan-500/20 dark:bg-cyan-500/5">
				<CardHeader>
					<div class="flex justify-between items-start gap-4">
						<div>
							<CardTitle class="flex items-center gap-2 text-lg">
								<FlaskConical class="w-5 h-5 text-cyan-500" />
								How the Brewing Assistant works
							</CardTitle>
							<CardDescription class="mt-1 text-muted-foreground">
								A simple feedback loop that makes every brew smarter.
							</CardDescription>
						</div>
						<button
							class="bg-muted hover:bg-muted/70 p-1.5 rounded-lg transition-colors text-muted-foreground hover:text-foreground"
							onclick={dismissIntro}
							title="Dismiss"
							aria-label="Dismiss intro"
						>
							<X class="w-4 h-4" />
						</button>
					</div>
				</CardHeader>
				<CardContent class="flex flex-col md:flex-row items-stretch gap-4 md:gap-6">
					<div class="flex md:flex-col gap-3 items-center flex-1 text-left md:text-center" in:fade={{ duration: 350, delay: 0 }}>
						<div class="bg-cyan-500/10 p-3 rounded-full shrink-0">
							<FlaskConical class="w-12 h-12 text-cyan-500" />
						</div>
						<div>
							<h4 class="font-bold text-sm">1. Brew</h4>
							<p class="mt-1 text-muted-foreground text-xs leading-relaxed max-w-[32ch]">Generate a recipe, then brew with it using the step-by-step timer.</p>
						</div>
					</div>
					<span class="self-center mx-auto md:mx-0 shrink-0" in:fade={{ duration: 350, delay: 200 }}>
						<ArrowRight class="text-cyan-500/40 rotate-90 md:rotate-0" />
					</span>
					<div class="flex md:flex-col gap-3 items-center flex-1 text-left md:text-center" in:fade={{ duration: 350, delay: 200 }}>
						<div class="bg-cyan-500/10 p-3 rounded-full shrink-0">
							<Coffee class="w-12 h-12 text-cyan-500" />
						</div>
						<div>
							<h4 class="font-bold text-sm">2. Taste &amp; log</h4>
							<p class="mt-1 text-muted-foreground text-xs leading-relaxed max-w-[32ch]">Record your tasting notes and brewing experience in the Guided Tasting.</p>
						</div>
					</div>
					<span class="self-center mx-auto md:mx-0 shrink-0" in:fade={{ duration: 350, delay: 400 }}>
						<ArrowRight class="text-cyan-500/40 rotate-90 md:rotate-0" />
					</span>
					<div class="flex md:flex-col gap-3 items-center flex-1 text-left md:text-center" in:fade={{ duration: 350, delay: 400 }}>
						<div class="bg-cyan-500/10 p-3 rounded-full shrink-0">
							<FlaskConical class="w-12 h-12 text-cyan-500" />
						</div>
						<div>
							<h4 class="font-bold text-sm">3. Brew again</h4>
							<p class="mt-1 text-muted-foreground text-xs leading-relaxed max-w-[32ch]">Next time, the assistant uses your notes to tailor the recipe even better.</p>
						</div>
					</div>
				</CardContent>
				<div class="flex items-center gap-2 mx-6 pb-5 border-t border-cyan-500/10 pt-3 text-cyan-600/80 dark:text-cyan-300/80">
					<Info class="w-4 h-4 shrink-0" />
					<p class="text-xs leading-relaxed">
						Pro tip: use your own recipes or adjust them to your taste — the assistant learns your brew style from what you log and mirrors it in future suggestions.
					</p>
				</div>
			</Card>
		{/if}

		<div class="gap-8 grid grid-cols-1 lg:grid-cols-3">
			<!-- Configuration Column -->
			<div class="space-y-6 lg:col-span-1">

				<Card class="dark:border-cyan-500/20">
					<CardHeader>
						<CardTitle class="flex items-center gap-2 text-base">
							<Settings class="w-4 h-4 text-cyan-500" />
							Brew Parameters
						</CardTitle>
						<CardDescription>Specify your brewer, grinder, and coffee dose weight.</CardDescription>
					</CardHeader>
					<CardContent class="space-y-4">
						<!-- Select Coffee Bean -->
						<div class="space-y-1.5">
							<span class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Select Coffee Bean</span>
							{#if isLoadingBeans}
								<div class="flex items-center gap-2 bg-muted/20 px-3 py-2 border rounded-lg text-muted-foreground text-sm">
									<LoadingIcon width="16" height="16" /> Loading saved coffees...
								</div>
							{:else}
								<BeanSearchCombobox
									bind:value={selectedBeanUrlPath}
									bind:selectedBean={selectedBeanDetails}
									savedBeanPaths={savedBeanPaths}
									originOptions={data?.originOptions || []}
									groupSuggestionsByActivity={true}
								/>
								{#if selectedBeanUrlPath && selectedBeanUrlPath !== "custom"}
									<a
										href={`/tasting?bean=${encodeURIComponent(selectedBeanUrlPath)}`}
										class="inline-flex items-center gap-1 mt-1.5 text-muted-foreground hover:text-primary text-xs transition-colors"
									>
										<Coffee class="w-3 h-3" /> Taste this bean
									</a>
								{/if}
							{/if}
						</div>

						<!-- Dose Selector -->
						<div class="space-y-1.5 pt-1">
							<div class="flex justify-between items-center">
								<span class="font-medium text-muted-foreground text-xs uppercase tracking-wider">Coffee Dose (grams)</span>
								<div class="flex items-center gap-1">
									<button class="bg-muted px-1.5 py-0.5 rounded-sm text-primary text-xs hover:underline" onclick={() => { doseG = 12.0; isCustomDose = true; }}>12g</button>
									<button class="bg-muted px-1.5 py-0.5 rounded-sm text-primary text-xs hover:underline" onclick={() => { doseG = 15.0; isCustomDose = false; }}>15g</button>
									<button class="bg-muted px-1.5 py-0.5 rounded-sm text-primary text-xs hover:underline" onclick={() => { doseG = 18.0; isCustomDose = true; }}>18g</button>
                                    <button class="bg-muted px-1.5 py-0.5 rounded-sm text-primary text-xs hover:underline" onclick={() => { doseG = 24.0; isCustomDose = true; }}>24g</button>
								</div>
							</div>
							<div class="flex items-center gap-2">
								<Input type="number" step="0.1" min="4" max="50" bind:value={doseG} oninput={() => isCustomDose = true} class="w-24 font-mono text-sm text-center" />
								<span class="text-muted-foreground text-xs">Dry grounds weight.</span>
							</div>
						</div>

						<!-- Brewer Model -->
						<div class="space-y-1.5 pt-1">
							<div class="flex justify-between items-center">
								<label for="brewer-select" class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Brewer Device</label>
								{#if userBrewers.includes(selectedBrewer)}
									<button class="text-muted-foreground hover:text-red-500 transition-colors" onclick={() => deleteBrewer(selectedBrewer)} title="Delete custom brewer">
										<Trash2 class="w-3 h-3" />
									</button>
								{/if}
							</div>
							<select id="brewer-select" class="bg-background px-3 py-2 border rounded-lg focus-visible:outline-none w-full text-sm select-reset" bind:value={selectedBrewer} onchange={() => { if(selectedBrewer === "add-new") isAddingBrewer = true; else isAddingBrewer = false; }}>
								<optgroup label="Standard Brewers">
									<option value="V60">Hario V60</option>
									<option value="Baby Orea">Baby Orea</option>
									<option value="Orea V3/V4">Orea V3 / V4 Flat-Bottom</option>
									<option value="Aeropress">Aeropress (Immersion)</option>
									<option value="Origami">Origami Dripper (Kalita paper)</option>
									<option value="Cafelat Robot">Cafelat Robot</option>
									<option value="Gaggia Classic Pro">Gaggia Classic Pro</option>
								</optgroup>
								{#if userBrewers.length > 0}
									<optgroup label="Custom Brewers">
										{#each userBrewers as brewer}
											<option value={brewer}>{brewer}</option>
										{/each}
									</optgroup>
								{/if}
								<option value="add-new">✏️ Add New Brewer...</option>
							</select>
							{#if isAddingBrewer || selectedBrewer === "add-new"}
								<div class="flex gap-2 mt-2">
									<Input type="text" placeholder="e.g. Hario Switch" bind:value={newBrewerName} class="text-sm" onkeydown={(e: KeyboardEvent) => e.key === 'Enter' && addBrewer()} />
									<Button size="icon" variant="outline" class="shrink-0" onclick={addBrewer}>
										<Plus class="w-4 h-4" />
									</Button>
								</div>
							{/if}
						</div>

						<!-- Grinder Model -->
						<div class="space-y-1.5 pt-1">
							<div class="flex justify-between items-center">
								<label for="grinder-select" class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Grinder Model</label>
								{#if userGrinders.includes(selectedGrinder)}
									<button class="text-muted-foreground hover:text-red-500 transition-colors" onclick={() => deleteGrinder(selectedGrinder)} title="Delete custom grinder">
										<Trash2 class="w-3 h-3" />
									</button>
								{/if}
							</div>
							<select id="grinder-select" class="bg-background px-3 py-2 border rounded-lg focus-visible:outline-none w-full text-sm select-reset" bind:value={selectedGrinder} onchange={() => { if(selectedGrinder === "add-new") isAddingGrinder = true; else isAddingGrinder = false; }}>
								<optgroup label="Standard Grinders">
									<option value="Comandante C40">Comandante C40 (Clicks)</option>
									<option value="Fellow Ode Gen 2">Fellow Ode Gen 2 (Dial setting)</option>
									<option value="Fellow Ode Gen 1">Fellow Ode Gen 1</option>
									<option value="Baratza Encore">Baratza Encore (Stepped Dial)</option>
									<option value="Wilfa Svart">Wilfa Svart</option>
									<option value="Timemore C3">Timemore C3</option>
									<option value="Kingrinder K6">Kingrinder K6</option>
								</optgroup>
								{#if userGrinders.length > 0}
									<optgroup label="Custom Grinders">
										{#each userGrinders as grinder}
											<option value={grinder}>{grinder}</option>
										{/each}
									</optgroup>
								{/if}
								<option value="add-new">✏️ Add New Grinder...</option>
							</select>
							{#if isAddingGrinder || selectedGrinder === "add-new"}
								<div class="flex gap-2 mt-2">
									<Input type="text" placeholder="e.g. Izpresso K-Ultra" bind:value={newGrinderName} class="text-sm" onkeydown={(e: KeyboardEvent) => e.key === 'Enter' && addGrinder()} />
									<Button size="icon" variant="outline" class="shrink-0" onclick={addGrinder}>
										<Plus class="w-4 h-4" />
									</Button>
								</div>
							{/if}
						</div>

						<!-- Additional Guidance Field -->
						<div class="space-y-1.5 pt-1">
							<label for="additional-guidance" class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Additional Guidance</label>
							<Input id="additional-guidance" type="text" placeholder="e.g. well rested, fresh roasts, lots of fines" bind:value={additionalGuidance} class="text-sm" />
						</div>

						<!-- Generate Trigger -->
						<div class="flex gap-2 mt-2">
							<Button class="relative flex-1 overflow-hidden font-semibold" onclick={generateRecipe} disabled={isGenerating || !currentBeanInfo}>
								{#if isGenerating}
									<LoadingIcon width="16" height="16" class="mr-2" />
									Dialing in...
								{:else}
									<Zap class="mr-2 w-4 h-4" />
									Formulate Recipe
								{/if}
							</Button>
							<Popover.Root bind:open={popoverOpen}>
								<Popover.Trigger>
									{#snippet child({ props })}
										<Button
											{...props}
											variant="outline"
											size="icon"
											class="shrink-0"
											aria-label="Preview data sent to AI"
											title="Preview data sent to AI"
											disabled={!currentBeanInfo}
										>
											<Eye class="w-4 h-4" />
										</Button>
									{/snippet}
								</Popover.Trigger>
								<Popover.Content
									class="w-[min(420px,calc(100vw-2rem))] p-0"
									align="end"
									sideOffset={8}
								>
									<div class="max-h-[min(560px,calc(100vh-8rem))] overflow-y-auto space-y-4 p-4">
										<div>
											<h4 class="flex items-center gap-2 font-semibold text-sm">
												<Eye class="w-4 h-4 text-cyan-500" />
												What gets sent to the AI
											</h4>
											<p class="mt-1 text-muted-foreground text-xs leading-relaxed">
												The recipe engine receives only the data listed below. Nothing else from your account is shared.											</p>
										</div>

										<!-- Selected bean -->
										{#if currentBeanInfo}
											<div class="space-y-1.5">
												<span class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Selected bean</span>
												<div class="flex flex-wrap gap-1.5">
													<Badge variant="outline" title={currentBeanInfo.name}>{truncate(currentBeanInfo.name, 60)}</Badge>
													<Badge variant="outline" title={currentBeanInfo.roaster}>{truncate(currentBeanInfo.roaster, 60)}</Badge>
													{#if currentBeanInfo.process}
														<Badge variant="outline">{truncate(currentBeanInfo.process, 60)}</Badge>
													{/if}
													{#if currentBeanInfo.variety}
														<Badge variant="outline">{truncate(currentBeanInfo.variety, 60)}</Badge>
													{/if}
													{#if currentBeanInfo.origin}
														<Badge variant="outline" title={currentBeanInfo.origin_region ? `${currentBeanInfo.origin} · ${currentBeanInfo.origin_region}` : currentBeanInfo.origin}>
															{truncate(currentBeanInfo.origin, 60)}
														</Badge>
													{/if}
													{#if currentBeanInfo.roast_level}
														<Badge variant="outline">{currentBeanInfo.roast_level}</Badge>
													{/if}
													{#if currentBeanInfo.roast_profile}
														<Badge variant="outline">{currentBeanInfo.roast_profile}</Badge>
													{/if}
													{#if currentBeanInfo.tasting_notes && currentBeanInfo.tasting_notes.length > 0}
														<Badge variant="secondary">
															{currentBeanInfo.tasting_notes.length} catalog tasting note{currentBeanInfo.tasting_notes.length === 1 ? "" : "s"}
														</Badge>
													{/if}
												</div>
												{#if currentBeanInfo.description}
													<p class="text-muted-foreground/80 text-xs italic leading-relaxed" title={currentBeanInfo.description}>
														"{truncate(currentBeanInfo.description, 120)}"
													</p>
												{/if}
											</div>
										{/if}

										<!-- User-authored notes -->
										{#if currentBeanInfo?.personal_notes || additionalGuidance}
											<div class="space-y-1.5">
												<span class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Your notes</span>
												<div class="flex flex-wrap gap-1.5">
													{#if currentBeanInfo?.personal_notes}
														<Badge variant="secondary" title={currentBeanInfo.personal_notes}>
															<Shield class="mr-1 w-3 h-3" />
															Personal note: "{truncate(currentBeanInfo.personal_notes, 60)}"
														</Badge>
													{/if}
													{#if additionalGuidance}
														<Badge variant="secondary" title={additionalGuidance}>
															<Shield class="mr-1 w-3 h-3" />
															Guidance: "{truncate(additionalGuidance, 60)}"
														</Badge>
													{/if}
												</div>
											</div>
										{/if}

										<!-- Past brewing notes -->
										<div class="space-y-2">
											<div class="flex items-center justify-between gap-2">
												<span class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Past brewing notes</span>
												{#if aiSessionsCache}
													<Badge variant="outline">
														<History class="mr-1 w-3 h-3" />
														{partitionedNotes.sameBean.length + partitionedNotes.otherBeans.length} from past tastings
													</Badge>
												{/if}
											</div>
											<p class="text-muted-foreground/70 text-xs leading-relaxed">
												All of your logged tastings are sent to our server, where an AI curator filters out notes without brewing parameters, drops unrelated sessions, ranks the rest for relevance and enriches them with catalog data. Only the most useful notes reach the recipe model.
											</p>

											{#if isLoadingAiSessions && !aiSessionsCache}
												<div class="flex items-center gap-2 text-muted-foreground text-xs">
													<LoadingIcon width="14" height="14" /> Loading your past brewing notes…
												</div>
											{:else if !aiSessionsCache || partitionedNotes.sameBean.length + partitionedNotes.otherBeans.length === 0}
												<p class="text-muted-foreground text-xs italic">No past brewing notes will be sent — your first one!</p>
											{:else}
												<!-- Same-bean notes -->
												{@const sameBeanLabel = currentBeanInfo ? `${currentBeanInfo.name}${currentBeanInfo.roaster ? ` · ${currentBeanInfo.roaster}` : ""}` : "This bean"}
												<div class="space-y-1">
													<div class="flex items-center justify-between gap-2">
														<span class="font-medium text-foreground/80 text-xs">
															<Coffee class="inline mr-1 w-3 h-3 text-cyan-500" />
															Same bean <span class="text-muted-foreground/70 font-normal">— {sameBeanLabel}</span>
														</span>
														<Badge variant="default" class="text-[10px] px-1.5 py-0">
															{partitionedNotes.sameBean.length}
														</Badge>
													</div>
													{#if partitionedNotes.sameBean.length === 0}
														<p class="text-muted-foreground/80 text-xs italic pl-4">No past notes for this bean.</p>
													{:else}
														<div class="max-h-28 overflow-y-auto flex flex-wrap gap-1.5 pr-1 pl-4">
															{#each partitionedNotes.sameBean as entry}
																{@const s = entry.session}
																{@const label = `${s.date ? new Date(s.date).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }) : "Unknown date"} · "${truncate(s.brewingNotes || "", 60)}"`}
																<Badge variant="default" title={entry.formatted}>
																	{label}
																</Badge>
															{/each}
														</div>
													{/if}
												</div>

												<!-- Other-bean notes -->
												<div class="space-y-1 pt-1">
													<div class="flex items-center justify-between gap-2">
														<span class="font-medium text-foreground/80 text-xs">
															<History class="inline mr-1 w-3 h-3 text-muted-foreground" />
															Other beans <span class="text-muted-foreground/70 font-normal">— general style only</span>
														</span>
														<Badge variant="secondary" class="text-[10px] px-1.5 py-0">
															{partitionedNotes.otherBeans.length}
														</Badge>
													</div>
													{#if partitionedNotes.otherBeans.length === 0}
														<p class="text-muted-foreground/80 text-xs italic pl-4">No notes from other beans.</p>
													{:else}
														<div class="max-h-28 overflow-y-auto flex flex-wrap gap-1.5 pr-1 pl-4">
															{#each partitionedNotes.otherBeans as entry}
																{@const s = entry.session}
																{@const label = `${s.beanName || s.sourceBean || "Unknown Bean"} · ${s.date ? new Date(s.date).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" }) : "Unknown date"} · "${truncate(s.brewingNotes || "", 60)}"`}
																<Badge variant="secondary" title={entry.formatted}>
																	{label}
																</Badge>
															{/each}
														</div>
													{/if}
												</div>
											{/if}
										</div>

										<!-- Brew parameters -->
										<div class="space-y-1.5">
											<span class="block font-medium text-muted-foreground text-xs uppercase tracking-wider">Brew parameters</span>
											<div class="flex flex-wrap gap-1.5">
												<Badge variant="default">{doseG}g dose</Badge>
												<Badge variant="default">{activeBrewerForPreview || "Brewer"}</Badge>
												<Badge variant="default">{activeGrinderForPreview || "Grinder"}</Badge>
											</div>
										</div>
									</div>
								</Popover.Content>
							</Popover.Root>
						</div>
						{#if errorMsg}
							<div class="flex items-center gap-1.5 bg-red-50 dark:bg-red-950/20 p-2.5 border border-red-200 dark:border-red-800/30 rounded-lg font-medium text-red-500 text-xs">
								<AlertCircle class="w-3.5 h-3.5 shrink-0" />
								<span>{errorMsg}</span>
							</div>
						{/if}
					</CardContent>
				</Card>

			</div>

			<!-- Recipe Outcomes Column -->
			<div class="space-y-6 lg:col-span-2">
				{#if showSuggestions && pastRecipes.length > 0}
					<Card class="bg-primary/5 dark:bg-cyan-500/5 border-primary/20 dark:border-cyan-500/30">
						<CardHeader class="pb-3">
							<CardTitle class="flex items-center gap-2 text-sm">
								<RotateCcw class="w-4 h-4 text-primary dark:text-cyan-400" />
								Reuse a past recipe?
							</CardTitle>
						</CardHeader>
						<CardContent class="space-y-2">
							{#each pastRecipes.slice(0, 3) as past}
								<button
									class="flex flex-col items-start bg-background hover:bg-muted/50 p-3 border rounded-lg w-full text-left transition-colors"
									onclick={() => loadPastRecipe(past)}
								>
									<div class="flex justify-between items-center w-full">
										<span class="font-bold text-xs">{past.recipeData.concise_brewing_summary}</span>
										{#if past.feedback === 'up'}
											<ThumbsUp class="w-3 h-3 text-emerald-500" />
										{/if}
									</div>
									<span class="mt-1.5 text-muted-foreground/70 text-xs">
										{new Date(past.createdAt).toLocaleDateString(
											undefined,
											{ month: "short", day: "numeric", year: "numeric" }
										)}
									</span>
								</button>
							{/each}
							{#if pastRecipes.length > 3}
								<p class="text-muted-foreground text-xs text-center italic">Showing 3 of {pastRecipes.length} recipes</p>
							{/if}
						</CardContent>
					</Card>
				{/if}
				{#if !recipe && !isGenerating}
					<div class="flex flex-col justify-center items-center bg-muted/10 p-12 border border-dashed rounded-lg min-h-96 text-center">
						<div class="bg-primary/5 mb-3 p-4 rounded-full">
							<Coffee class="w-12 h-12 text-muted-foreground/50" />
						</div>
						<h3 class="font-bold text-muted-foreground text-lg">Ready to Brew</h3>
						<p class="mt-1 max-w-sm text-muted-foreground text-sm">
							Fill out your coffee dose, brewer, and click "Formulate Recipe" to generate a tailored extraction routine based on <a href="/tasting/history" class="text-primary underline">your past brewing data</a>.
						</p>
					</div>
				{:else if isGenerating}
					<!-- Beautiful animated loading skeleton -->
					<div class="space-y-6 bg-muted/5 p-8 border rounded-lg animate-pulse">
						<div class="space-y-2">
							<div class="bg-muted rounded w-1/4 h-4"></div>
							<div class="bg-muted rounded w-3/4 h-8"></div>
							<div class="bg-muted rounded w-full h-4"></div>
						</div>
						<div class="gap-4 grid grid-cols-2 md:grid-cols-4">
							{#each Array(4) as _}
								<div class="bg-muted rounded-lg h-16"></div>
							{/each}
						</div>
						<div class="space-y-3 pt-4">
							<div class="bg-muted rounded w-1/2 h-4"></div>
							<div class="bg-muted rounded-lg h-20"></div>
							<div class="bg-muted rounded-lg h-20"></div>
						</div>
					</div>
				{:else if recipe}
					<!-- Custom Generated Recipe Panel -->
					<div class="space-y-6 scroll-mt-16" bind:this={recipeSection} transition:fade={{ duration: 250 }}>
						<!-- Introduction card -->
						<div class="relative bg-linear-to-r from-emerald-500/5 to-cyan-500/5 shadow-sm p-6 border dark:border-cyan-500/20 rounded-lg overflow-hidden">
							<div class="top-0 right-0 absolute opacity-10 p-4">
								<FlaskConical class="w-24 h-24 rotate-12" />
							</div>
							<div class="flex justify-between items-center gap-2 mb-2">
								<h2 class="flex items-center gap-2 font-bold dark:text-cyan-200 text-xl">
									<span class="inline-block bg-emerald-500/10 p-1.5 rounded-lg">👨‍🔬</span>
									Your Custom Brew Recipe
								</h2>
							</div>
							<p class="z-10 relative text-muted-foreground text-sm leading-relaxed">
								{recipe.introduction}
							</p>
						</div>

						<!-- Parameters summary -->
						<div class="gap-4 grid grid-cols-2 md:grid-cols-3">
							<div class="bg-background/50 shadow-xs p-3 border rounded-lg">
								<span class="block font-mono text-muted-foreground text-xs uppercase tracking-wider">Target Dose / Ratio</span>
								<div class="flex items-baseline gap-1 mt-1">
									<span class="font-mono font-bold text-lg">{recipe.parameters.coffee_dose_g}g</span>
									<span class="text-muted-foreground text-xs">({recipe.parameters.water_ratio})</span>
								</div>
							</div>
							<div class="bg-background/50 shadow-xs p-3 border rounded-lg">
								<span class="block font-mono text-muted-foreground text-xs uppercase tracking-wider">Total Water Weight</span>
								<div class="mt-1 font-mono font-bold text-cyan-600 dark:text-cyan-400 text-lg">
									{recipe.parameters.total_water_g}g
								</div>
							</div>
							<div class="bg-background/50 shadow-xs p-3 border rounded-lg">
								<span class="block font-mono text-muted-foreground text-xs uppercase tracking-wider">Water Temperature</span>
								<div class="inline-flex items-center gap-1 mt-1 font-bold text-lg">
									<Thermometer class="w-4 h-4 text-red-400" />
									{recipe.parameters.water_temp_c}
								</div>
							</div>
							<div class="col-span-2 md:col-span-1 bg-background/50 shadow-xs p-3 border rounded-lg">
								<span class="block font-mono text-muted-foreground text-xs uppercase tracking-wider">Grind Click/Setting</span>
								<div class="mt-1 font-bold dark:text-amber-300 text-sm truncate" title={recipe.parameters.grind_size_recommendation}>
									🔑 {recipe.parameters.grind_size_recommendation}
								</div>
							</div>
							<div class="col-span-2 bg-background/50 shadow-xs p-3 border rounded-lg">
								<span class="block font-mono text-muted-foreground text-xs uppercase tracking-wider">Filter Paper recommendation</span>
								<div class="mt-1 font-medium text-sm truncate" title={recipe.parameters.filter_paper}>
									📄 {recipe.parameters.filter_paper}
								</div>
							</div>
						</div>

						<!-- Interactive Live Brewer & Timer HUD -->
						<div class="relative bg-linear-to-b from-slate-950/80 to-slate-900/90 shadow-md p-6 border dark:border-cyan-500/30 rounded-lg overflow-hidden text-white">
							<!-- Step Progress Line (Top border tick) -->
							{#if (isTimerRunning || elapsedTime > 0) && currentStepId !== null}
								<div
									class="bottom-0 left-0 absolute h-0.5 overflow-hidden transition-all duration-1000 ease-linear"
									style="width: {stepProgress}%"
								>
									<div class="right-0 bottom-0 absolute bg-linear-to-r from-transparent to-cyan-400 w-24 h-full"></div>
								</div>
								<div
									class="bottom-0 left-0 absolute bg-cyan-400/10 w-full h-0.5"
								></div>
							{/if}

							<!-- Radial lighting glow -->
							<div class="-top-12 -left-12 absolute bg-cyan-500/10 blur-2xl rounded-full w-32 h-32"></div>

							<div class="z-10 relative flex md:flex-row flex-col justify-between items-center gap-6">
								<!-- Clock display -->
								<div class="text-center">
									<div class="mt-1 font-mono font-bold tabular-nums text-5xl tracking-tighter">
										{formatClock(elapsedTime)}
									</div>
									{#if nextStepInfo}
										<div class="slide-in-from-top-1 mt-1.5 font-mono text-sm uppercase tracking-widest animate-in fade-in">
											Next step at <span class="text-cyan-300">{nextStepInfo.startTime}</span>
										</div>
									{/if}
								</div>

								<!-- Dynamic Step Status -->
								{#if currentStepId !== null}
									{@const activeStep = recipe.steps.find(s => s.id === currentStepId)}
									{#if activeStep}
										<div class="flex-1 bg-white/5 px-4 py-2.5 border border-white/10 rounded-lg max-w-xs md:text-left text-center">
											<span class="bg-cyan-400/20 px-1.5 py-0.5 rounded font-mono font-bold text-cyan-300 text-xs uppercase tracking-wider">Step {activeStep.id}: {activeStep.title}</span>
											<div class="mt-0.5 text-gray-300 text-xl">
												{#if activeStep.water_pour_g}
													Pour <span class="font-mono font-bold text-cyan-300">{activeStep.water_pour_g}g</span>
													<div class="font-mono text-sm">Total: {activeStep.accumulated_water_g}g</div>
												{:else}
													No pour required (Total: <span class="font-mono font-bold text-cyan-300">{activeStep.accumulated_water_g}g</span>)
												{/if}
											</div>
										</div>
									{/if}
								{:else if elapsedTime > 0}
									<div class="flex flex-1 justify-center items-center gap-2 {isTimerRunning ? 'bg-cyan-500/10 border-cyan-500/30 text-cyan-300' : 'bg-emerald-500/10 border-emerald-500/30 text-emerald-300'} px-4 py-3 border rounded-lg max-w-xs font-bold text-sm text-center">
										{#if isTimerRunning}
											<LoadingIcon width="16" height="16" class="text-cyan-400" /> Final Drawdown...
										{:else}
											<CheckCircle class="w-5 h-5" /> Extraction Finished!
										{/if}
									</div>
								{:else}
									<div class="flex-1 py-2 max-w-sm text-muted-foreground text-xs md:text-left text-center">
										Click "Start Brew Session" below to guide your timer flow automatically. Correct step ranges will be marked visually.
									</div>
								{/if}

								<!-- Stopwatch Actions -->
								<div class="flex items-center gap-2 shrink-0">
									<Button class="bg-cyan-500 hover:bg-cyan-400 font-bold text-black" onclick={toggleTimer}>
										{#if isTimerRunning}
											<Pause class="mr-1.5 w-4 h-4" /> Pause
										{:else}
											<Play class="mr-1.5 w-4 h-4" /> Start Brew
										{/if}
									</Button>
									<Button variant="outline" class="hover:bg-white/10 border-white/10 text-black hover:dark:text-white dark:text-white" onclick={resetBrewTracker}>
										<RotateCcw class="w-4 h-4" />
									</Button>
								</div>
							</div>
						</div>

						<!-- Step by step checklists -->
						<div class="space-y-4">
							<h3 class="flex justify-between items-center font-bold dark:text-cyan-100 text-lg">
								<span>Brewing Progression Steps</span>
							</h3>

							<div class="space-y-3">
								{#each recipe.steps as step (step.id)}
									{@const isActive = currentStepId === step.id}
									<div class="border rounded-lg transition-all duration-300 relative overflow-hidden bg-background/50 flex items-start gap-4 p-4
										{isActive ? 'border-primary dark:border-cyan-400 bg-cyan-400/5 shadow-sm scale-100' : 'border-gray-200 dark:border-gray-800'}
										">

										<!-- Highlight strip for active step -->
										{#if isActive}
											<div class="top-0 bottom-0 left-0 absolute bg-primary dark:bg-cyan-400 w-1"></div>
										{/if}

										<div class="flex-1 space-y-1">
											<div class="flex flex-wrap justify-between items-baseline gap-2">
												<h4 class="flex items-center gap-2 font-bold text-sm">
													<span class="font-mono text-muted-foreground text-xs">Step {step.id}:</span>
													<span class={isActive ? 'text-primary dark:text-cyan-400' : ''}>{step.title}</span>
												</h4>
												<span class="bg-muted px-2 py-0.5 rounded font-mono text-muted-foreground text-xs">⏱️ {step.time_range}</span>
											</div>
											<p class="text-muted-foreground text-xs leading-relaxed">
												{step.description}
											</p>

											<!-- Scale Helper metrics -->
											{#if step.water_pour_g || step.accumulated_water_g}
												<div class="flex items-center gap-4 pt-1 font-mono text-muted-foreground text-xs">
													{#if step.water_pour_g}
														<span class="flex items-center gap-1">
															<Scale class="w-3 h-3" /> Pour: <strong>+{step.water_pour_g}g</strong>
														</span>
													{/if}
													<span class="flex items-center gap-1">
														🎯 Target Scale: <strong>{step.accumulated_water_g}g</strong>
													</span>
												</div>
											{/if}
										</div>
									</div>
								{/each}
							</div>
						</div>

						<!-- Diagnostic/Troubleshooting adjustments -->
						{#if recipe.adjustments && recipe.adjustments.length > 0}
							<Card class="bg-muted/10 border-dashed">
								<CardHeader class="pb-2">
									<CardTitle class="flex items-center gap-2 font-bold text-sm">
										<Info class="w-4 h-4 text-emerald-500" />
										Interactive Extraction Tuning
									</CardTitle>
									<CardDescription class="text-xs">Adjust your grinder ticks or pacing depending on the outcome of your extraction.</CardDescription>
								</CardHeader>
								<CardContent class="gap-4 grid grid-cols-1 md:grid-cols-2 pb-4">
									{#each recipe.adjustments as adjustment}
										<div class="space-y-1.5 bg-background shadow-2xs p-3 border rounded-lg">
											<span class="inline-block bg-red-100 dark:bg-red-950/40 px-2 py-0.5 rounded-full font-medium text-red-700 dark:text-red-300 text-xs uppercase tracking-wider scale-90 -translate-x-1">Anomaly</span>
											<h5 class="font-bold text-xs leading-snug">{adjustment.condition}</h5>
											<p class="mt-1 pt-1.5 border-t border-dashed text-muted-foreground text-xs leading-relaxed">
												👉 {adjustment.action}
											</p>
										</div>
									{/each}
								</CardContent>
							</Card>
						{/if}

						<!-- Prominent Guided Tasting CTA -->
						<Card class="bg-primary/5 dark:bg-cyan-500/5 shadow-lg border-primary/20 dark:border-cyan-500/20">
							<CardHeader>
								<div class="flex justify-between items-start gap-3">
									<div class="flex items-center gap-3">
										<div class="bg-primary/10 p-2 rounded-lg">
											<ClipboardList class="w-5 h-5 text-primary dark:text-cyan-400" />
										</div>
										<div>
											<CardTitle class="text-lg">Record your results</CardTitle>
											<CardDescription>Finished brewing? Log your tasting notes to improve future recipes.</CardDescription>
										</div>
									</div>

									{#if currentLocalRecipeId !== null}
										{@const currentRecipe = pastRecipes.find(r => r.id === currentLocalRecipeId)}
										<div class="flex items-center gap-1 bg-muted/30 p-1 rounded-lg">
											<button
												class="hover:bg-background p-1.5 rounded-md transition-all {currentRecipe?.feedback === 'up' ? 'text-emerald-500 bg-background shadow-xs' : 'text-muted-foreground opacity-50'}"
												onclick={() => handleFeedback('up')}
												title="Great recipe - Save to cloud"
											>
												<ThumbsUp class="w-4 h-4" />
											</button>
											<button
												class="hover:bg-background p-1.5 rounded-md transition-all {currentRecipe?.feedback === 'down' ? 'text-red-400 bg-background shadow-xs' : 'text-muted-foreground opacity-50'}"
												onclick={() => handleFeedback('down')}
												title="Needs improvement"
											>
												<ThumbsDown class="w-4 h-4" />
											</button>
										</div>
									{/if}
								</div>
							</CardHeader>
							<CardContent>
								<Button
									class="w-full font-bold"
									size="lg"
									href="/tasting?bean={encodeURIComponent(selectedBeanUrlPath || '')}&brewing_notes={encodeURIComponent(recipe.concise_brewing_summary)}"
								>
									<CheckCircle2 class="mr-2 w-5 h-5" />
									Start Guided Tasting
								</Button>
							</CardContent>
						</Card>
					</div>
				{/if}
			</div>
		</div>
	{/if}
</div>

<style>
	/* Select standard reset styles for Tailwind border-inputs */
	.select-reset {
		appearance: none;
		background-image: url("data:image/svg+xml;charset=UTF-8,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2024%2024'%20fill='none'%20stroke='%23888'%20stroke-width='2'%20stroke-linecap='round'%20stroke-linejoin='round'%3E%3Cpolyline%20points='6%209%2012%2015%2018%209'%3E%3C/polyline%3E%3C/svg%3E");
		background-repeat: no-repeat;
		background-position: right 0.75rem center;
		background-size: 1rem;
		padding-right: 2.25rem;
	}
</style>
