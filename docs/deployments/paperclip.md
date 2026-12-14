# Deployment: paperclipai/paperclip

This is the deployment the tool was built for: triaging the ~3,000 open PRs on
`paperclipai/paperclip`, upstream OSS with a huge, fast-moving backlog. Commit
Capital holds org admin and works the backlog down from the app — merge the
good fixes, send the close-but-not-ready ones back to their authors with
specific asks, and close the duplicates / already-fixed / stale ones. Every
decision executes directly upstream as the `commitperclip` GitHub App; there is
no separate deploy step.

The goal: open the app and triage the backlog as easily as possible — with
clustering that's right, dedup that's right, and a suggested path that never
proposes merging anything with an open flag.

## Deployment configuration

- **Review bar:** detected from the repository — every automated reviewer and
  scanner the repository runs gates at its own bar (Greptile at 5/5; CodeRabbit
  with no open Critical/Major finding; Superagent with no open P1/P2 and a
  passing scan; Socket with no new dependency alerts). A PR any of them blocks
  routes to request-changes, never merge. `pipeline/reviewers.py` is the
  registry; a reviewer that goes quiet for 14 days stops gating on its own.
- **Store:** a shared Supabase Postgres via `TRIAGE_STORE_URL` (transaction
  pooler, port 6543), one store for every operator machine.
- **Repository profile:** the gitignored `profile.json` at the repo root
  (selected by `TRIAGE_PROFILE`) carries the Paperclip subsystem taxonomy,
  risk tiers, CODEOWNERS gating, trusted authors, and verify-suite adapter.
- **Bot identity:** `commitperclip`, a GitHub App installed on `paperclipai`;
  only machines that hold its private key (`TRIAGE_BOT_KEY_FILE`) can execute
  live writes — everywhere else, writes dry-run.

## Operating rules

`AGENTS.md` at the repo root is the authoritative trust model for this
deployment — read it before doing anything that writes upstream. In short:
reads run as the operator's local `gh` login; writes go through the app
executor only, as `commitperclip`, gated per-PR by `pipeline/gates.py`, and
logged. Never hand-run `gh pr merge/close/comment` against `paperclipai/*`.

## Product scope

Paperclip keeps a thin core with rich edges, and maintainers have closed
vendor-built core integrations, niche adapters and skill packs on that ground.
Vendor catalog cards are welcome as data-only entries that land unfeatured
(`featured: false`); maintainers promote the good ones. The
`product_scope` section of `profile.json` writes that policy down so ANALYZE and
the standalone product-fit screen close such PRs as `close-wontfix`:

```json
"product_scope": {
  "core": "Paperclip keeps a thin core with rich edges. Core holds the control plane every deployment needs. Vendors, niche tools, content packs and one deployment's needs ship as plugins, custom MCP connections or templates.",
  "rules": [
    {"id": "i18n-runtime",
     "close_when": "the PR adds its own translation runtime, locale detection or language switcher beside master's keyed i18next setup, or lands a translation as a dump of tens of thousands of lines. Catalog-only translations on the existing keys are in scope.",
     "redirect": "Translations are welcome as catalog-only additions on the existing i18next keys (#16921 and #16902 set up the switcher and extraction)."},
    {"id": "trust-boundary",
     "close_when": "the PR loosens a security or trust boundary for every deployment to suit one: an off switch or fail-open path for a guard, an allowlist or auth bypass, or one deployment's identities hard-coded. An operator-only, off-by-default setting that keeps the protection on is in scope.",
     "redirect": "Please open an issue describing your deployment's case, so we can find a scoped option that keeps the protection on."},
    {"id": "vendor-integration",
     "close_when": "the PR builds a vendor or niche service into core code: an aggregator or a new model-provider or routing kind, a niche secrets provider, or a vendor's skill bundled into the skill catalog; or it is spam or self-promotion with no real product behind it, or leaves the PR template unfilled. A vendor app or MCP catalog card is in scope when it is a catalog entry with no new runtime code, points at a real product's documented MCP server (OAuth or API key, public docs), and passes the gates: such cards land unfeatured (featured: false) and maintainers promote the good ones. Postiz (#22505) and TypeSafe/Jev (#13713) are accepted examples.",
     "redirect": "Vendors and niche services ship as a custom MCP connection, an external plugin, or a data-only catalog card that lands unfeatured."},
    {"id": "niche-adapter",
     "close_when": "the PR adds a built-in agent adapter for a niche coding CLI or a single self-hosted project.",
     "redirect": "New agent CLIs ship as external adapter plugins, as the adapter docs describe."},
    {"id": "bundled-content",
     "close_when": "the PR bundles third-party content or a product-specific plugin into the repository: an imported skill library, a team or org template pack, an example plugin, or a plugin for one product.",
     "redirect": "Publish it as an external plugin or a companies.sh template; that is how Paperclip grows at the edges."},
    {"id": "pet-feature",
     "close_when": "the PR packages one user's own setup or workflow as product, bundles unrelated features together, or makes a roadmap-sized change (a new product model, authorization model or subsystem, or tens of thousands of lines) without maintainer coordination.",
     "redirect": "For a change this size, please start with an issue or a #dev discussion so it can be planned with the maintainers."}
  ]
}
```

## Issue redirects

Paperclip Cloud, the maintainers' hosted service, is supported in its own app,
and its code is not in this repository. The maintainers asked that Cloud
problems filed here be closed and pointed to the in-app support link. The
`issue_redirects` section of `profile.json` says so, and
`issue_triage/issue_redirect.py` closes such issues once two agent reads agree
(`TRIAGE_ISSUE_REDIRECT`, dry-run by default):

```json
"issue_redirects": [
  {"id": "hosted-cloud",
   "match_terms": ["cloud"],
   "close_when": "the problem is in the hosted Paperclip Cloud service, whose code is not in this repository: a Cloud tenant or workspace that is down or misbehaving, signing in to or enrolling with Cloud on the service's side, Cloud billing or accounts, or the Cloud connector broker or another server-side Cloud component.",
   "keep_when": "the reporter runs Paperclip themselves and the problem is in this repository's code or configuration, including this repository's own code that connects a self-hosted install to Cloud (such as an enrollment address built from PAPERCLIP_PUBLIC_URL), or 'cloud' means a cloud provider or a cloud VM.",
   "redirect": "Paperclip Cloud is supported in the app itself: please use the Support link at the top right of the Cloud UI so the Cloud team can help."}
]
```
