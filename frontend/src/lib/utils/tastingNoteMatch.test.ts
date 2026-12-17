import { describe, expect, it } from "vitest";
import { makeTastingNoteMatcher as makeTermMatcher, positiveTastingNoteTerms } from "./tastingNoteMatch";

// Boolean view of the matcher for the cases below.
function makeTastingNoteMatcher(query: string | null | undefined) {
	const matcher = makeTermMatcher(query);
	return matcher && ((note: string, category?: string | null) => matcher(note, category).length > 0);
}

describe("makeTastingNoteMatcher", () => {
	it("returns null without a positive term", () => {
		expect(makeTastingNoteMatcher("")).toBeNull();
		expect(makeTastingNoteMatcher(undefined)).toBeNull();
		expect(makeTastingNoteMatcher("!bitter")).toBeNull();
	});

	it("matches quoted notes exactly, case-insensitively", () => {
		const match = makeTastingNoteMatcher('"Smooth"')!;
		expect(match("smooth")).toBe(true);
		expect(match("Smooth Body")).toBe(false);
		expect(match("Smooth", "Mouthfeel")).toBe(true);
	});

	it("does not expand quoted notes to categories", () => {
		const match = makeTastingNoteMatcher('"Fruity"')!;
		expect(match("Orange", "Fruity")).toBe(false);
		expect(match("Fruity", "Fruity")).toBe(true);
	});

	it("matches plain terms as substrings of the note or its primary category", () => {
		const match = makeTastingNoteMatcher("lychee")!;
		expect(match("Lychee")).toBe(true);
		expect(match("Lychee Candy")).toBe(true);
		expect(match("Mango")).toBe(false);
		const fruity = makeTastingNoteMatcher("fruity")!;
		expect(fruity("Orange", "Fruity")).toBe(true);
		expect(fruity("Cocoa", "Cocoa")).toBe(false);
	});

	it("ignores placeholder categories", () => {
		expect(makeTastingNoteMatcher("other")!("Mystery", "Other")).toBe(false);
	});

	it("matches wildcards against the whole note", () => {
		const match = makeTastingNoteMatcher("choc*")!;
		expect(match("Chocolate")).toBe(true);
		expect(match("Dark Chocolate")).toBe(false);
		expect(makeTastingNoteMatcher("ge?sha")!("Geisha")).toBe(true);
	});

	it("ignores accents", () => {
		expect(makeTastingNoteMatcher("creme brulee")).not.toBeNull();
		expect(makeTastingNoteMatcher('"Crème Brûlée"')!("creme brulee")).toBe(true);
	});

	it("uses only positive terms of boolean queries", () => {
		const match = makeTastingNoteMatcher('berry&(lemon|lime)&!"dark chocolate"')!;
		expect(match("Blueberry")).toBe(true);
		expect(match("Lime")).toBe(true);
		expect(match("Dark Chocolate")).toBe(false);
		const grouped = makeTastingNoteMatcher("fruit*&!(bitter|sour)")!;
		expect(grouped("Fruit Punch")).toBe(true);
		expect(grouped("Sour")).toBe(false);
		expect(makeTastingNoteMatcher("cherry NOT sour")!("Sour Cherry")).toBe(true);
	});

	it("reports which terms a note matches", () => {
		const matcher = makeTermMatcher('"Smooth"&"Lychee"|fruity')!;
		expect(matcher("Smooth", "Mouthfeel")).toEqual([0]);
		expect(matcher("Lychee", "Fruity")).toEqual([1, 2]);
		expect(matcher("Cocoa", "Cocoa")).toEqual([]);
	});

	it("escapes regex characters in terms", () => {
		expect(makeTastingNoteMatcher('"Baker\'s (Dark) Chocolate"')!("baker's (dark) chocolate")).toBe(true);
		expect(positiveTastingNoteTerms("a.b")[0].pattern.test("axb")).toBe(false);
	});
});
