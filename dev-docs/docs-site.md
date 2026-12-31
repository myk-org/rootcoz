# Documentation site

Read before changing anything under `docs/`.

## Documentation Site (`docs/`)

`docs/` is a [pi-docsite](https://pypi.org/project/pi-docsite) site published at <https://myk-org.github.io/rootcoz/>. Only its **sources** live in git: `docs/*.md` and `docs/nav.json`, both hand-authored. The built site is produced by CI, never by a contributor's working tree.

**Authored sources** (edit these, in the PR):

- `docs/*.md` — one page each, exactly one H1 that becomes its sidebar title
- `docs/nav.json` — sidebar layout; array order is display order, a slug with no `.md` is a build error

**Generated output** (`docs/*.html`, `docs/index.html`, `docs/assets/`, `docs/llms.txt`, `docs/llms-full.txt`, `docs/search-index.json`) is **not in git and must not be committed**. It is gitignored, so a local build cannot dirty the tree.

Rules:

- **A PR never runs `pi-docsite` and never commits generated files.** Edit the `.md`, push, done. There is no rebuild step in a contributor's workflow.
- The site is built and deployed by `.github/workflows/docs.yml` after merge — on every push to `main` that touches `docs/**.md` or `docs/nav.json`.
- `.github/workflows/docs-guard.yml` fails any PR whose diff contains a generated path, and tells the author to edit the source instead.

Link between pages with `.html` extensions (`[Quickstart](quickstart.html)`), not `.md` — the built site serves `.html`. Links from outside `docs/` point at the published URL (`https://myk-org.github.io/rootcoz/<page>.html`), never at a `docs/*.html` path.
