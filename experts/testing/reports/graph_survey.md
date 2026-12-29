# Import map survey (PLAN P4.22)

**Question:** can we work out, quickly and reliably, which test files depend on the files a commit changes?

**Answer:** yes for ordinary imports. Reach at any distance is too broad to be useful on its own; reach within 1 to 3 import steps varies between commits. This survey says nothing yet about predicting failures. That is the job of the P4.25 check, which needs the database.

Run on 2026-12-29 over the last 100 non-merge commits of the default branch that changed JavaScript or TypeScript source, per repo. Each map is built at the commit's first parent, then the commit's own changes are applied. Raw numbers: `graph_survey_vite.json`, `graph_survey_query.json`, `graph_survey_mongoose.json`.

## Results

| | vite | TanStack/query | mongoose |
|---|---|---|---|
| Commits mapped | 100 of 100 | 100 of 100 | 100 of 100 |
| Commits reaching a test they did not edit | 89% | 64% | 98% |
| Changed code files reaching no test | 36% | 73% | 5% |
| Internal imports that could not be followed (median) | 0.6% | 1.9% | 0.3% |
| Seconds per commit, new / import cache filled (median) | 1.9 / 0.5 | 3.4 / 0.9 | 1.5 / 0.2 |

Share of the repo's tests reached by a commit, leaving out tests it edited (25th percentile / median / 75th percentile):

| Import steps | vite | TanStack/query | mongoose |
|---|---|---|---|
| within 1 | 0 / 0.6% / 2.3% | 0 / 0 / 1.5% | 0 / 0 / 1.9% |
| within 2 | 1.3% / 8.0% / 20.9% | 0 / 1.2% / 18.6% | 1.9% / 4.9% / 8.0% |
| within 3 | 15.7% / 29.7% / 75.2% | 0 / 1.7% / 21.7% | 3.8% / 8.2% / 18.8% |
| any (up to 10) | 98.4% / 99.6% / 99.6% | 0 / 3.2% / 20.5% | 63.8% / 67.6% / 68.3% |

The features therefore use separate distance levels, and past failures are read only for tests within 2 steps.

## What the map cannot see

- Files loaded by something other than an import: pages opened in a browser, files read from disk, commands started by a test. `ig_unlinked_share` shows how much of a change this affects. Some of those files may simply have no test.
- Import paths built at run time, bundler aliases and Jest's `moduleNameMapper`.
- Generated files that are not in Git, such as SvelteKit's `./$types`.

A shared setup file is linked to every test below its config file's folder. In vite this includes unit tests that do not use the browser-test setup, so full-distance reach there is too high.

## How it was checked

An independent review compared 12 to 14 files per repo with a plain text search of the same commit and found no false links. It did find missing ones (type-only imports, `/// <reference>` lines, setup files, Vue and Svelte files), which were then fixed. The numbers above are from after those fixes. On 15 commits per repo, applying a commit to its parent's map gave the same map as building it from scratch.
