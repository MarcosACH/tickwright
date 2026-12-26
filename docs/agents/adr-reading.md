# Reading append-corrected ADRs

`docs/adr/` is **append-corrected**. A decision is never rewritten in place; it is followed by a
`**( … **)**` amendment block that narrows, extends or withdraws it. So the closing blocks carry
the current truth and the prose above them is frequently the retired version, which inverts the
usual reading order: **read a section's amendments first, its prose second or not at all.**

```bash
.agents/tools/doc-slice --amendments <file>                    # every block, banner-labelled by section
.agents/tools/doc-slice --amendments <file> <heading-substr>   # one section's blocks
```

Each block prints under a `--- <line>  <heading>` banner, so `| grep '^---'` is a cheap index of
which sections were ever corrected: 986 characters for ADR-0040's 17 blocks, against 45,602 for the
file. `doc-slice <file> <heading>` still prints the whole section when the original reasoning is
what you need. A question about why a decision was made wants the full history.
`/tdd` and `/code-review` want the resolved state.

**The reading order is delivered, not remembered.**
[`.claude/hooks/no-unsliced-doc-reads.py`](../../.claude/hooks/no-unsliced-doc-reads.py) refuses a
whole read of this corpus and answers with the file's table of contents, marking each section `(+N)`
for the amendment blocks it carries. The corrected sections therefore arrive named, before anything
has been read, and that index is the same `grep '^---'` count described above. What is left in this
file is what a *reader* still has to know and what an *author* has to do — both of which a guard
cannot supply. Decided in [#266](https://github.com/MarcosACH/tickwright/issues/266); enforced from
[#309](https://github.com/MarcosACH/tickwright/issues/309).

**`CONTEXT.md` in an ADR now means `GLOSSARY.md`.** The file was renamed in
[#768](https://github.com/MarcosACH/tickwright/issues/768). Old ADR text keeps the old name.

## Why the inversion, and not a stop-reading rule

The rule this replaces was "read the section, stop at the first amendment marker". Measured against
the corpus it is worse than no rule, because the facts a slice needs live *inside* the blocks.
ADR-0040 is the worked case, and both halves of issue #190 shipped from it:

- **§4** states no default for either field it adds. `max_leverage` defaults to `1` (**not** `0`,
  which would make ADR-0044 §9's `1 ≤ leverage ≤ max_leverage` unsatisfiable) and `margin_maint`
  defaults to `0`. Both appear only in the section's closing block.
- **§5** says where the per-symbol leverage block is *not* (`InstrumentSpec`) and never says where
  it is. That it is a venue-agnostic `AppConfig.leverage: dict[str, LeverageSpec]`, #190's central
  design decision, is stated only in the `**(Amended by ADR-0044 §2` block. The superseded
  `PaperExchangeConfig` placement sits in the ADR's *Consequences*.

An agent reading in document order and stopping at the markers gets the retired placement and no
defaults. `tests/test_doc_slice.py` reads both facts back through the tool, so the regression that
motivated this cannot return quietly.

Two alternatives were weighed and dropped. A maintained "current state" block per section has the
highest fidelity and adds a docs-sync obligation to every future amendment, which is a standing cost
paid forever for a reading convenience. Prose guidance alone, with no tooling, has nothing to fail
when an agent skips it. One mechanism ships, per the repo's two-implementations bar.

## Why the delimiter pair, and never the opening words

Blocks are unreliably *opened* and reliably *delimited*. Measured 2026-08-31 across 50 files: 76
openers, 35 of which begin a line and 41 of which are mid-paragraph, with **36 distinct first
words**. Several are not verbs at all (`**(Neither field's *default* …`, `**(Two of those three
reasons …`, `**(Six landed …`, `**(stop() …`). That is arbitrary prose, not an extensible word list,
and any detector keyed on it under-elides in silence.

`**(` … `**)**` holds instead. Regenerate the census rather than trusting these numbers, which drift
with every amendment:

```bash
python3 - <<'PY'
import pathlib
for p in sorted(pathlib.Path("docs/adr").glob("*.md")):
    t = p.read_text()
    print(p.name, t.count("**("), t.count("**)**"))
PY
```

Two details the tool depends on:

- **A closer is only looked for after an opener.** A bold run that ends just before a `)` produces a
  bare `**)` with no block in sight (ADR-0043's `(paper **generates**, live **ingests**)`, and nine
  more across the corpus). Scanning for closers only while inside a block drops all of them.
- **The closer is exactly `**)**`.** Four sites closed with a bare `**)` or a `)**` and were
  normalised in #266 (ADR-0035 *Placement*, ADR-0038 *`AccountSpec`* and *Account exclusivity*,
  ADR-0043 §1). Two of them needed the opener's bold run closed as well — appending the closer
  alone left a dangling `**` in the rendered text, which is why the shape below is stated as a
  pair of rules and not one. All 50 files now balance, and `tests/test_doc_slice.py` asserts that
  per file over `docs/adr/*.md` as it stands, so a new ADR joins the check by existing.

## Writing an amendment

A block is a delimiter pair living **inside** a bold run, so both halves have to hold:

- **Shape.** Open with `**(`, close the opener's own bold run at the end of its header
  (`**(Amended by ADR-0044 §2:**`), leave the body plain, and close with `**)**` and nothing else.
- **The `**` runs in the block come out even.** `**(header**)**` is three runs, not four: the first
  two pair, the third has nothing to close, and the reader gets a literal `**` after the `)`. The
  short inline note is where this bites, having no header colon to invite the close — fold the
  clause the note annotates into the block body rather than closing the opener early. That reads
  better through the flag too, which would otherwise print a block with no content in it. Parity is
  **enforced**, not remembered: `tests/test_doc_slice.py` counts the `**` runs of every emitted block
  across `docs/adr/*.md`. It counts them with code spans and fences **masked** rather than deleted —
  deleting ``*`SQLiteStore`*`` joins its two italic markers into a phantom `**` and condemns a
  well-formed block ([#269](https://github.com/MarcosACH/tickwright/issues/269)).

`doc-slice --amendments` exits **3** naming the opening line when a block is left unclosed, which is
also what the corpus test fails on. Failing loudly is the point: a detector that silently drops a
correction is worse than the raw file. Nothing is elided from *inside* a block either — fenced
samples included, since a fenced measurement is often the evidence the amendment rests on — and
`tests/test_doc_slice.py` holds every emitted body to being a verbatim substring of its source.

**The flag's domain is the files written to this convention** — `docs/adr/`, and the module maps
that adopt it (`trade-economics-accounting-surface.md` carries one). Everywhere else `**(` is
ordinary bold prose closing `)**`: `**(unverified)**` in `docs/research/hyperliquid-perp-fees-funding.md`,
`**(per the 0.24.0 TypedDict)**` in `hyperliquid-account-position-state.md`. Each opens a block that
never closes, so the flag exits 3 on those files. That exit means *out of domain*, not malformed —
read them with `doc-slice <file> <heading>` instead. Widening detection to tolerate the inline form
would soften the delimiter rule this whole mechanism rests on, which is the more expensive trade.

Amendment text is 16.8 % of the corpus (87,768 of 523,871 characters, 76 blocks running 265 to
3,645 characters, median 945), so on a lightly-corrected section the flag is most of the saving and
on a heavily-corrected one it is little. ADR-0040 §4 is 76 % amendment by character. There the flag
buys correctness, not bytes, and that was always the more expensive of the two to get wrong.
