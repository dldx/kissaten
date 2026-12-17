# Files

- [Data Model & Data Files](data-model.md) - CoffeeBean Pydantic schema, DuckDB tables, JSON data files, Parquet exports, and the taste lexicon.
- [Name Mappings & Canonical Reference Data](name-mappings.md) - Canonical name mapping files for processing methods, varietals, tasting notes, farms, and regions, including the AI categorizers that produce them and validation gates that enforce integrity.
- [Infusion & Co-Fermentation Flavour Modelling — Experimental Plan](infusion-flavour-modelling-plan.md) - Research-only plan for audited disclosure labels, origin/process-conditional tasting-note probabilities, hierarchical enrichment models, grouped predictive validation, and cautious positive-unlabelled sensitivity analysis. No production integration.
- [Tasting Note Canonicalisation (Plural / Spelling Dedup) — 2026-10](tasting-note-dedup-plan-2026-10.md) - Why Raisin/Raisins, Date/Dates and Wine Gum/Winegum existed, and how they are collapsed via a read-time canonical-note layer instead of rewriting bean JSON (implemented 2026-12).
