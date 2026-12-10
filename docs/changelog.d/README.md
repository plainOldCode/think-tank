# Changelog fragments (TS-21, M9FTYX4K-4EN8)

One file per change, so parallel PRs never edit the same lines:

- Name: `<YYYY-MM-DD>-<card-suffix>[-<n>].md` (e.g. `2026-12-11-4EN8.md`). Sorting by name gives the order.
- Body: the same one-paragraph entry style as the frozen history in `docs/API.md` § Changelog.
- Review fixes to the same card: add `-2`, `-3`… files rather than editing a merged one.

`docs/API.md` § Changelog is frozen; `tt precheck` (and `tt submit --report`) fails when a branch adds lines there.
Read the whole log with `ls docs/changelog.d/*.md | sort -r | xargs cat` plus the frozen section.
