/**
 * Client-side mirror of the backend's tasting-notes filter
 * (`parse_boolean_search_query_for_field` with `expand_flavour_categories`),
 * used to show which of a bean's notes matched the active filter.
 *
 * Only the positive terms matter here: a negated term (`!x`, `NOT x`,
 * `!(x|y)`) never makes a note "match". Per term:
 * - `"Quoted"`: the whole note, case-insensitive.
 * - With `*` or `?` wildcards: the whole note matches the pattern.
 * - Plain: the note contains the term, or the note's primary flavour
 *   category does (so `fruity` matches notes in the Fruity family).
 *
 * The backend also expands terms to secondary/tertiary categories (e.g.
 * `citrus` → Orange), which the search results don't carry, so those notes
 * aren't recognised here.
 */

type Term = { exact: boolean; pattern: RegExp };

/** Indices of the query's positive terms that the note matches; empty when it matches none. */
export type TastingNoteMatcher = (note: string, primaryCategory?: string | null) => number[];

const IGNORED_CATEGORIES = new Set(["none", "null", "no match", "other", "uncategorized", ""]);

function normalize(text: string): string {
	return text.normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase();
}

function tokenize(query: string): string[] {
	const text = query.replace(/\bNOT\b/gi, "!");
	const tokens: string[] = [];
	let current = "";
	const flush = () => {
		if (current.trim()) tokens.push(current.trim());
		current = "";
	};
	for (let i = 0; i < text.length; i++) {
		const char = text[i];
		if (char === '"') {
			flush();
			const end = text.indexOf('"', i + 1);
			const quoted = text.slice(i + 1, end === -1 ? text.length : end).trim();
			if (quoted) tokens.push(`EXACT:${quoted}`);
			i = end === -1 ? text.length : end;
		} else if ("|&!()".includes(char)) {
			flush();
			tokens.push(char);
		} else if (/\s/.test(char)) {
			flush();
		} else {
			current += char;
		}
	}
	flush();
	return tokens;
}

function escapeRegExp(text: string): string {
	return text.replace(/[.+^${}()|[\]\\]/g, "\\$&");
}

function toTerm(token: string): Term {
	if (token.startsWith("EXACT:")) {
		return { exact: true, pattern: new RegExp(`^${escapeRegExp(normalize(token.slice(6)))}$`) };
	}
	const term = normalize(token);
	if (/[*?]/.test(term)) {
		const body = escapeRegExp(term).replace(/\*/g, ".*").replace(/\?/g, ".");
		return { exact: false, pattern: new RegExp(`^${body}$`) };
	}
	return { exact: false, pattern: new RegExp(escapeRegExp(term)) };
}

/** The positive (non-negated) terms of a tasting-notes query. */
export function positiveTastingNoteTerms(query: string): Term[] {
	const terms: Term[] = [];
	// Paren depths at which a `!(` group was opened; terms inside are negated.
	const negatedGroups: number[] = [];
	let depth = 0;
	let negateNext = false;
	for (const token of tokenize(query)) {
		if (token === "!") {
			negateNext = true;
		} else if (token === "(") {
			depth++;
			if (negateNext) negatedGroups.push(depth);
			negateNext = false;
		} else if (token === ")") {
			if (negatedGroups.at(-1) === depth) negatedGroups.pop();
			depth = Math.max(0, depth - 1);
		} else if (token === "|" || token === "&") {
			negateNext = false;
		} else {
			if (!negateNext && negatedGroups.length === 0) terms.push(toTerm(token));
			negateNext = false;
		}
	}
	return terms;
}

/** A matcher for the given query, or null when there is no positive term. */
export function makeTastingNoteMatcher(query: string | null | undefined): TastingNoteMatcher | null {
	if (!query?.trim()) return null;
	const terms = positiveTastingNoteTerms(query);
	if (terms.length === 0) return null;
	return (note, primaryCategory) => {
		const name = normalize(note);
		const category = primaryCategory ? normalize(primaryCategory) : "";
		const useCategory = !IGNORED_CATEGORIES.has(category);
		const matched: number[] = [];
		terms.forEach((term, i) => {
			if (term.pattern.test(name) || (!term.exact && useCategory && term.pattern.test(category))) matched.push(i);
		});
		return matched;
	};
}
