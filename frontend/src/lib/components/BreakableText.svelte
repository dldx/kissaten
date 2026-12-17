<script lang="ts">
	// Renders text with a line-break opportunity after each "/", so names
	// joined without spaces ("Colombia/Ethiopia/Peru", "Gedeb/Kebele/Chelchelle")
	// wrap at the slashes instead of running out of their box.
	let { text }: { text: string } = $props();
	const parts = $derived(text.split("/"));
</script>

{#each parts as part, i}{#if i > 0}/<wbr />{/if}{part}{/each}
