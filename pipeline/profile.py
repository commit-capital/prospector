"""The ONE repository-policy profile — repository-specific vocabulary as data.

A profile carries the policy knowledge that differs per triaged repository;
this version owns the subsystem taxonomy, the path→risk-tier glob map, the
CODEOWNERS gating policy, trusted/automation authors, dependency manifests,
the test/artifact path rules, the VERIFY sandbox policy (test runner,
pnpm pin, full-suite contract), and the contributor docs every code-authoring
agent is handed. TRIAGE_PROFILE selects a JSON file;
unset selects the built-in generic default, whose empty taxonomy classifies
every PR as "other". Validation is strict: a missing file, unknown key, wrong
type, or invalid pattern is a hard error, never a silent default.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path

from pipeline import settings

PROFILE_VERSION = 1
# Bumped when `stamp` changes how it fingerprints, so a machine whose stamp is
# older reads as out of date rather than as holding another profile.
STAMP_VERSION = 2
_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\Z")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


@dataclass(frozen=True)
class Subsystem:
    name: str
    match_terms: tuple[str, ...]


@dataclass(frozen=True)
class RiskTiers:
    tier0_globs: tuple[str, ...] = ()
    tier1_globs: tuple[str, ...] = ()
    instruction_globs: tuple[str, ...] = ()
    tier3_globs: tuple[str, ...] = ()
    default_tier: int = 2


@dataclass(frozen=True)
class CodeownersPolicy:
    gated_globs: tuple[str, ...] = ()
    owners: tuple[str, ...] = ()


# Patterns are matched case-insensitively by consumers (re.IGNORECASE).
@dataclass(frozen=True)
class TestPaths:
    dir_pattern: str = r"(^|/)(tests?|__tests__|spec|e2e)(/)"
    file_pattern: str = r"(\.(test|spec)\.[^/]+|_(test|spec)\.[^/]+|(^|/)test_[^/]+)$"
    # The suffixes of a test file the runner executes, beside a snapshot or
    # data file the file pattern also names.
    runnable_suffixes: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
                                          ".mts", ".cts", ".py", ".go", ".rb", ".rs")


@dataclass(frozen=True)
class HarnessPolicy:
    pr_template_required: tuple[str, ...] = ()
    pr_template_recommended: tuple[str, ...] = ()


# Which failing gates an autofix `fix` action may attempt to clear.
AUTOFIX_GATES: tuple[str, ...] = ("ci", "review", "objection", "design")


# A committed JSON manifest whose `key` object maps every file under `roots`
# to its git blob SHA-1, which the repository's CI checks; the fix and resolve
# lanes rewrite it after authoring (pipeline/blob_pins.py).
@dataclass(frozen=True)
class BlobPins:
    manifest: str
    roots: tuple[str, ...]
    key: str = "inputs"


# Autofix policy: the surfaces the push bot keeps its hands off, and the failing
# gates an agent may author against. deny_globs ranks effort and blast radius,
# not trust — the security boundary is the threat verdict, the security review,
# and CODEOWNERS routing, all of which gate autofix independently of any path
# shape a contributor controls. Empty deny_globs with no fixable gates is the
# generic default: mechanical actions stay available, agent-authored fixes do
# not, so a repository opts into them by naming its own policy.
@dataclass(frozen=True)
class AutofixPolicy:
    deny_globs: tuple[str, ...] = ()
    fixable_gates: tuple[str, ...] = ()
    blob_pins: tuple[BlobPins, ...] = ()


# The files a repository keeps for its contributors, human and AI, that every
# code-authoring agent is handed (pipeline/authoring.py). Repo-relative paths,
# in the order the agent reads them; a file the repository lacks is skipped.
# The default names the agent-instruction files the common coding agents read,
# then CONTRIBUTING.md in each place GitHub looks for it.
DEFAULT_CONTRIBUTOR_DOCS: tuple[str, ...] = (
    "AGENTS.md", "CLAUDE.md", "GEMINI.md", ".github/copilot-instructions.md",
    "CONVENTIONS.md",
    "CONTRIBUTING.md", ".github/CONTRIBUTING.md", "docs/CONTRIBUTING.md",
)


@dataclass(frozen=True)
class AuthoringPolicy:
    contributor_docs: tuple[str, ...] = DEFAULT_CONTRIBUTOR_DOCS


# What belongs in the repository's core, as the maintainers decided it. A PR a
# rule covers is out of scope: ANALYZE and the standalone product-fit screen
# (pipeline/product_fit.py) close it as close-wontfix, citing the rule, and the
# close comment points the author at the rule's `redirect`. No rules means no
# product-fit judgment: the screen is off and close-wontfix keeps its contract
# meaning alone.
@dataclass(frozen=True)
class ScopeRule:
    id: str
    close_when: str
    redirect: str


@dataclass(frozen=True)
class ProductScope:
    core: str = ""
    rules: tuple[ScopeRule, ...] = ()


# An issue that belongs elsewhere (`issue_triage/issue_redirect.py`): an issue
# mentioning one of `match_terms` is read by agents, closed when they find it
# is what `close_when` describes and not what `keep_when` does, and its author
# pointed to `redirect`, which the close comment quotes as written.
@dataclass(frozen=True)
class IssueRedirect:
    id: str
    match_terms: tuple[str, ...]
    close_when: str
    redirect: str
    keep_when: str = ""


# The issue-fix lane's full-suite repository contract: the stabilized-wrapper
# script the plan derives from, the vitest project its serialized/general-server
# suites run under, an optional preflight npm script, and the names of the
# per-invocation fixture env vars (a fresh home dir and an instance id) the
# repository's tests expect. A profile without this section has no full-suite
# check.
@dataclass(frozen=True)
class SuiteConfig:
    wrapper: str
    server_project: str
    preflight: str | None = None
    home_env: str | None = None
    instance_env: str | None = None


# The in-app lane's repository contract: the Playwright config the sandbox runs
# against the booted app, the whole-phase timeout for one suite run, spec files
# that never run, and the env var the repository's config reads for a Playwright
# browser channel. A profile without this section has no in-app lane.
@dataclass(frozen=True)
class E2eConfig:
    config: str
    boot_timeout_s: int = 600
    exclude: tuple[str, ...] = ()
    channel_env: str | None = None


# The VERIFY sandbox's repository policy: the fixed red/green test runner and
# flags derive_test_command builds commands from, the pnpm version the sandbox
# image caches (the target repository's packageManager pin), the optional
# whole-repo compile command the merge-time compile preflight runs (None means
# the deployment requires no compile preflight), the optional whole-repo build
# command (the second merge-gate lane; None means the deployment requires no
# build lane), the optional lint command — the repository's mechanical
# convention checks, which every agent-authored change must pass and the
# authoring agent may run itself (None means no lint), the optional test setup
# command — what the repository's own test scripts run before its runner, run
# ahead of every sandbox test run (None means none), the optional full-suite
# contract and the optional e2e (in-app) suite contract. A repository with a compile_cmd must install offline at
# tier 1 — the command runs against baked-in node_modules with no network.
@dataclass(frozen=True)
class VerifyPolicy:
    test_runner: tuple[str, ...] = ("npx", "vitest", "run")
    test_flags: tuple[str, ...] = ("--testTimeout=120000", "--hookTimeout=120000")
    pnpm_version: str = "9.15.4"
    compile_cmd: str | None = None
    build_cmd: str | None = None
    lint_cmd: str | None = None
    test_setup: str | None = None
    suite: SuiteConfig | None = None
    e2e: E2eConfig | None = None


ARTIFACT_CATEGORIES: tuple[str, ...] = ("lockfile", "migrations", "locale", "vendored", "generated")


# Patterns are matched case-insensitively by consumers (re.IGNORECASE).
@dataclass(frozen=True)
class ArtifactRule:
    category: str
    pattern: str


# Dependency-manifest names every ecosystem shares. Entries without a "/" match
# a path's basename (fnmatch); entries with one match the whole path in the
# diffpaths glob dialect.
GENERIC_DEPENDENCY_MANIFESTS: tuple[str, ...] = (
    "package.json", "package-lock.json", "npm-shrinkwrap.json",
    "pnpm-lock.yaml", "pnpm-workspace.yaml",
    "yarn.lock", "bun.lock", "bun.lockb", "deno.lock",
    "pyproject.toml", "poetry.lock", "uv.lock", "requirements*.txt",
    "Pipfile", "Pipfile.lock",
    "Cargo.toml", "Cargo.lock", "go.mod", "go.sum",
    "pom.xml", "build.gradle", "build.gradle.kts", "gradle.lockfile",
    "Gemfile", "Gemfile.lock", "composer.json", "composer.lock",
    "packages.config", "packages.lock.json",
    "mix.exs", "mix.lock", "pubspec.yaml", "pubspec.lock",
)

# Artifact classification every ecosystem shares: lockfiles, i18n bundles,
# vendored/build output, generated code. Migration-snapshot conventions are
# repository policy and come only from a profile.
GENERIC_ARTIFACT_RULES: tuple[ArtifactRule, ...] = (
    ArtifactRule("lockfile", (
        r"(^|/)(pnpm-lock\.yaml|package-lock\.json|npm-shrinkwrap\.json|yarn\.lock"
        r"|bun\.lockb?|Cargo\.lock|poetry\.lock|composer\.lock|Gemfile\.lock|go\.sum"
        r"|uv\.lock|Pipfile\.lock)$")),
    ArtifactRule("locale", (
        r"(^|/)(i18n|locales?|lang|translations?)/.*\.(json|po|pot|xliff|xlf|ftl|arb|strings)$")),
    ArtifactRule("vendored", (
        r"(^|/)(node_modules|dist|build|out|vendor|\.next|\.nuxt|\.vite|coverage|storybook-static)/")),
    ArtifactRule("generated", (
        r"\.min\.(js|css)$|\.map$|\.tsbuildinfo$|\.d\.ts$|\.generated\.[^/]+$"
        r"|(^|/)__generated__/|_pb2\.pyi?$|\.pb\.go$")),
)


# The generic default's only risk knowledge: the supply-chain surface every
# ecosystem shares (CI config, manifests, lockfiles) ranks tier 0; everything
# else sits at the default tier.
_GENERIC_SUPPLY_CHAIN: tuple[str, ...] = (
    ".github/**",
    "package.json", "**/package.json",
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "pyproject.toml", "poetry.lock", "uv.lock", "requirements.txt",
    "Gemfile", "Gemfile.lock",
    "Cargo.toml", "Cargo.lock",
    "go.mod", "go.sum",
    "composer.json", "composer.lock",
)
GENERIC_RISK_TIERS = RiskTiers(tier0_globs=_GENERIC_SUPPLY_CHAIN)


@dataclass(frozen=True)
class RepoProfile:
    subsystems: tuple[Subsystem, ...] = ()
    risk_tiers: RiskTiers = GENERIC_RISK_TIERS
    codeowners: CodeownersPolicy = CodeownersPolicy()
    trusted_authors: tuple[str, ...] = ()
    feature_labels: tuple[str, ...] = ("enhancement",)
    priority_authors: tuple[str, ...] = ()
    automation_bots: tuple[str, ...] = ("dependabot[bot]",)
    dependency_manifests: tuple[str, ...] = GENERIC_DEPENDENCY_MANIFESTS
    test_paths: TestPaths = TestPaths()
    artifact_rules: tuple[ArtifactRule, ...] = GENERIC_ARTIFACT_RULES
    harness: HarnessPolicy = HarnessPolicy()
    verify: VerifyPolicy = VerifyPolicy()
    autofix: AutofixPolicy = AutofixPolicy()
    authoring: AuthoringPolicy = AuthoringPolicy()
    product_scope: ProductScope = ProductScope()
    issue_redirects: tuple[IssueRedirect, ...] = ()

    def subsystem_names(self) -> list[str]:
        """Accepted subsystem values, ending with the catch-all "other"."""
        return [s.name for s in self.subsystems] + ["other"]


GENERIC = RepoProfile()


def _fail(source: str, where: str, problem: str) -> SystemExit:
    return SystemExit(f"TRIAGE_PROFILE {source}: {where}: {problem}")


def _require_object(raw: object, source: str, where: str, allowed: set[str]) -> dict[str, object]:
    """`raw` as a dict whose every key is in `allowed`; anything else is a
    hard error naming the location."""
    if not isinstance(raw, dict):
        raise _fail(source, where, "must be an object")
    unknown = set(raw) - allowed
    if unknown:
        raise _fail(source, where, f"unknown key(s) {sorted(unknown)}")
    return raw


def _parse_str_list(raw: object, source: str, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise _fail(source, where, "must be a list of strings")
    if any(not x.strip() for x in raw):
        raise _fail(source, where, "entries must be non-empty strings")
    if any(x != x.strip() for x in raw):
        raise _fail(source, where, "entries must not have leading/trailing whitespace")
    return tuple(raw)


def _valid_regex(pattern: str, source: str, where: str) -> None:
    """`pattern` is non-blank and compiles as a regex; anything else is a
    hard error."""
    if not pattern.strip():
        raise _fail(source, where, "pattern must be a non-empty regex")
    try:
        re.compile(pattern)
    except re.error as exc:
        raise _fail(source, where, f"{pattern!r} is not a valid regex: {exc}")


def _parse_subsystems(raw: object, source: str) -> tuple[Subsystem, ...]:
    if not isinstance(raw, list):
        raise _fail(source, "subsystems", "must be a list")
    subs: list[Subsystem] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        where = f"subsystems[{i}]"
        entry = _require_object(item, source, where, {"name", "match_terms"})
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            raise _fail(source, where, "name must be a non-empty string")
        if not _NAME_RE.match(name):
            raise _fail(source, where, f"name {name!r} must be a lowercase slug ([a-z0-9-])")
        if name == "other":
            raise _fail(source, where, "name 'other' is reserved for the catch-all")
        if name in seen:
            raise _fail(source, where, f"duplicate name {name!r}")
        seen.add(name)
        terms = _parse_str_list(entry.get("match_terms"), source, f"{where}.match_terms")
        for t in terms:
            _valid_regex(t, source, f"{where}.match_terms")
        subs.append(Subsystem(name=name, match_terms=terms))
    return tuple(subs)


def _parse_risk_tiers(raw: object, source: str) -> RiskTiers:
    section = _require_object(raw, source, "risk_tiers", {
        "tier0_globs", "tier1_globs", "instruction_globs", "tier3_globs", "default_tier"})
    tier = section.get("default_tier", RiskTiers.default_tier)
    if isinstance(tier, bool) or not isinstance(tier, int) or not 0 <= tier <= 3:
        raise _fail(source, "risk_tiers", "default_tier must be an integer 0-3")
    return RiskTiers(
        tier0_globs=_parse_str_list(section.get("tier0_globs", []), source, "risk_tiers.tier0_globs"),
        tier1_globs=_parse_str_list(section.get("tier1_globs", []), source, "risk_tiers.tier1_globs"),
        instruction_globs=_parse_str_list(
            section.get("instruction_globs", []), source, "risk_tiers.instruction_globs"),
        tier3_globs=_parse_str_list(section.get("tier3_globs", []), source, "risk_tiers.tier3_globs"),
        default_tier=tier,
    )


def _parse_codeowners(raw: object, source: str) -> CodeownersPolicy:
    section = _require_object(raw, source, "codeowners", {"gated_globs", "owners"})
    return CodeownersPolicy(
        gated_globs=_parse_str_list(section.get("gated_globs", []), source, "codeowners.gated_globs"),
        owners=_parse_str_list(section.get("owners", []), source, "codeowners.owners"),
    )


def _parse_autofix(raw: object, source: str) -> AutofixPolicy:
    section = _require_object(raw, source, "autofix",
                              {"deny_globs", "fixable_gates", "blob_pins"})
    gates = _parse_str_list(section.get("fixable_gates", []), source, "autofix.fixable_gates")
    unknown = sorted(set(gates) - set(AUTOFIX_GATES))
    if unknown:
        raise _fail(source, "autofix.fixable_gates",
                    f"unknown gate(s) {unknown}; valid gates are {list(AUTOFIX_GATES)}")
    return AutofixPolicy(
        deny_globs=_parse_str_list(section.get("deny_globs", []), source, "autofix.deny_globs"),
        fixable_gates=gates,
        blob_pins=_parse_blob_pins(section.get("blob_pins", []), source),
    )


def _parse_blob_pins(raw: object, source: str) -> tuple[BlobPins, ...]:
    if not isinstance(raw, list):
        raise _fail(source, "autofix.blob_pins", "must be a list")
    out: list[BlobPins] = []
    for i, item in enumerate(raw):
        where = f"autofix.blob_pins[{i}]"
        entry = _require_object(item, source, where, {"manifest", "roots", "key"})
        roots = _parse_str_list(entry.get("roots"), source, f"{where}.roots")
        if not roots:
            raise _fail(source, f"{where}.roots", "must name at least one path")
        key = entry.get("key", BlobPins.key)
        if not isinstance(key, str) or not key:
            raise _fail(source, f"{where}.key", "must be a non-empty string")
        out.append(BlobPins(
            manifest=_parse_repo_path(entry.get("manifest"), source, f"{where}.manifest"),
            roots=tuple(_parse_repo_path(r, source, f"{where}.roots") for r in roots),
            key=key))
    return tuple(out)


def _parse_authoring(raw: object, source: str) -> AuthoringPolicy:
    section = _require_object(raw, source, "authoring", {"contributor_docs"})
    if "contributor_docs" not in section:
        return AuthoringPolicy()
    where = "authoring.contributor_docs"
    docs = _parse_str_list(section["contributor_docs"], source, where)
    for doc in docs:
        if doc.startswith("/") or "\\" in doc or ".." in doc.split("/"):
            raise _fail(source, where, f"{doc!r} must be a repo-relative path inside the repository")
    return AuthoringPolicy(contributor_docs=docs)


def _parse_product_scope(raw: object, source: str) -> ProductScope:
    section = _require_object(raw, source, "product_scope", {"core", "rules"})
    core = section.get("core", "")
    if not isinstance(core, str):
        raise _fail(source, "product_scope.core", "must be a string")
    rules_raw = section.get("rules", [])
    if not isinstance(rules_raw, list):
        raise _fail(source, "product_scope.rules", "must be a list")
    rules: list[ScopeRule] = []
    seen: set[str] = set()
    for i, item in enumerate(rules_raw):
        where = f"product_scope.rules[{i}]"
        entry = _require_object(item, source, where, {"id", "close_when", "redirect"})
        values = {k: entry.get(k) for k in ("id", "close_when", "redirect")}
        for k, v in values.items():
            if not isinstance(v, str) or not v.strip():
                raise _fail(source, where, f"{k} must be a non-empty string")
        rid = str(values["id"])
        if not _NAME_RE.match(rid):
            raise _fail(source, where, f"id {rid!r} must be a lowercase slug ([a-z0-9-])")
        if rid in seen:
            raise _fail(source, where, f"duplicate id {rid!r}")
        seen.add(rid)
        rules.append(ScopeRule(id=rid, close_when=str(values["close_when"]).strip(),
                               redirect=str(values["redirect"]).strip()))
    return ProductScope(core=core.strip(), rules=tuple(rules))


def _parse_issue_redirects(raw: object, source: str) -> tuple[IssueRedirect, ...]:
    if not isinstance(raw, list):
        raise _fail(source, "issue_redirects", "must be a list")
    out: list[IssueRedirect] = []
    for i, item in enumerate(raw):
        where = f"issue_redirects[{i}]"
        entry = _require_object(item, source, where,
                                {"id", "match_terms", "close_when", "keep_when", "redirect"})
        text = {k: entry.get(k, "" if k == "keep_when" else None)
                for k in ("id", "close_when", "keep_when", "redirect")}
        for k, v in text.items():
            if not isinstance(v, str) or (k != "keep_when" and not v.strip()):
                raise _fail(source, where, f"{k} must be a non-empty string")
        rid = str(text["id"])
        if not _NAME_RE.match(rid):
            raise _fail(source, where, f"id {rid!r} must be a lowercase slug ([a-z0-9-])")
        if rid in {r.id for r in out}:
            raise _fail(source, where, f"duplicate id {rid!r}")
        terms = _parse_str_list(entry.get("match_terms"), source, f"{where}.match_terms")
        if not terms or not all(t.strip() for t in terms):
            raise _fail(source, where, "match_terms must name at least one non-empty term")
        out.append(IssueRedirect(id=rid, match_terms=terms,
                                 close_when=str(text["close_when"]).strip(),
                                 keep_when=str(text["keep_when"]).strip(),
                                 redirect=str(text["redirect"]).strip()))
    return tuple(out)


def _parse_test_paths(raw: object, source: str) -> TestPaths:
    """Parse the test_paths section. An omitted field keeps the generic pattern
    (the TestPaths dataclass default) — an empty test-path regex is never
    useful, so this section defaults field-by-field, not to a neutral empty."""
    section = _require_object(raw, source, "test_paths",
                              {"dir_pattern", "file_pattern", "runnable_suffixes"})
    tp = TestPaths()
    for key in ("dir_pattern", "file_pattern"):
        if key not in section:
            continue
        value = section[key]
        if not isinstance(value, str):
            raise _fail(source, f"test_paths.{key}", "must be a string")
        _valid_regex(value, source, f"test_paths.{key}")
        tp = replace(tp, **{key: value})
    if "runnable_suffixes" in section:
        suffixes = _parse_str_list(section["runnable_suffixes"], source,
                                   "test_paths.runnable_suffixes")
        if not suffixes:
            raise _fail(source, "test_paths.runnable_suffixes", "must name a suffix")
        tp = replace(tp, runnable_suffixes=suffixes)
    return tp


def _parse_harness(raw: object, source: str) -> HarnessPolicy:
    section = _require_object(raw, source, "harness", {"pr_template"})
    tmpl = _require_object(
        section.get("pr_template", {}), source, "harness.pr_template",
        {"required_sections", "recommended_sections"})
    return HarnessPolicy(
        pr_template_required=_parse_str_list(
            tmpl.get("required_sections", []), source, "harness.pr_template.required_sections"),
        pr_template_recommended=_parse_str_list(
            tmpl.get("recommended_sections", []), source, "harness.pr_template.recommended_sections"),
    )


_PNPM_VERSION_RE = re.compile(r"\d+\.\d+\.\d+\Z")


def _parse_opt_str(section: dict[str, object], key: str, source: str,
                   where: str) -> str | None:
    """`section[key]` as a non-empty string, or None when the key is absent or
    explicitly null."""
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _fail(source, f"{where}.{key}", "must be a non-empty string or null")
    return value


def _parse_suite(raw: object, source: str) -> SuiteConfig:
    section = _require_object(raw, source, "verify.suite", {
        "wrapper", "server_project", "preflight", "home_env", "instance_env"})
    wrapper = section.get("wrapper")
    server_project = section.get("server_project")
    if not isinstance(wrapper, str) or not wrapper.strip():
        raise _fail(source, "verify.suite.wrapper", "must be a non-empty string")
    if not isinstance(server_project, str) or not server_project.strip():
        raise _fail(source, "verify.suite.server_project", "must be a non-empty string")
    home_env = _parse_opt_str(section, "home_env", source, "verify.suite")
    instance_env = _parse_opt_str(section, "instance_env", source, "verify.suite")
    for key, value in (("home_env", home_env), ("instance_env", instance_env)):
        if value is not None and not _ENV_NAME_RE.fullmatch(value):
            raise _fail(source, f"verify.suite.{key}",
                        "must be an environment variable name")
    return SuiteConfig(
        wrapper=wrapper,
        server_project=server_project,
        preflight=_parse_opt_str(section, "preflight", source, "verify.suite"),
        home_env=home_env,
        instance_env=instance_env,
    )


def _parse_repo_path(raw: object, source: str, where: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise _fail(source, where, "must be a non-empty string")
    if raw.startswith(("/", "-")) or ".." in raw.split("/"):
        raise _fail(source, where, "must be a repo-relative path not starting with '-'")
    return raw


def _parse_e2e(raw: object, source: str) -> E2eConfig:
    section = _require_object(raw, source, "verify.e2e", {
        "config", "boot_timeout_s", "exclude", "channel_env"})
    config = _parse_repo_path(section.get("config"), source, "verify.e2e.config")
    timeout = section.get("boot_timeout_s", E2eConfig.boot_timeout_s)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise _fail(source, "verify.e2e.boot_timeout_s", "must be a positive integer")
    exclude = _parse_str_list(section.get("exclude", []), source, "verify.e2e.exclude")
    for entry in exclude:
        _parse_repo_path(entry, source, "verify.e2e.exclude")
    channel_env = _parse_opt_str(section, "channel_env", source, "verify.e2e")
    if channel_env is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", channel_env):
        raise _fail(source, "verify.e2e.channel_env",
                    "must be an upper-case environment variable name")
    return E2eConfig(config=config, boot_timeout_s=timeout, exclude=exclude,
                     channel_env=channel_env)


def _parse_verify(raw: object, source: str) -> VerifyPolicy:
    section = _require_object(raw, source, "verify", {
        "test_runner", "test_flags", "pnpm_version", "compile_cmd", "build_cmd",
        "lint_cmd", "test_setup", "suite", "e2e"})
    runner = (_parse_str_list(section["test_runner"], source, "verify.test_runner")
              if "test_runner" in section else VerifyPolicy.test_runner)
    if not runner:
        raise _fail(source, "verify.test_runner", "must name at least the runner executable")
    flags = (_parse_str_list(section["test_flags"], source, "verify.test_flags")
             if "test_flags" in section else VerifyPolicy.test_flags)
    pnpm = section.get("pnpm_version", VerifyPolicy.pnpm_version)
    if not isinstance(pnpm, str) or not _PNPM_VERSION_RE.fullmatch(pnpm):
        raise _fail(source, "verify.pnpm_version",
                    "must be an exact semver string (e.g. 9.15.4)")
    suite = (_parse_suite(section["suite"], source)
             if section.get("suite") is not None else None)
    e2e = (_parse_e2e(section["e2e"], source)
           if section.get("e2e") is not None else None)
    return VerifyPolicy(test_runner=runner, test_flags=flags,
                        pnpm_version=pnpm,
                        compile_cmd=_parse_opt_str(section, "compile_cmd", source, "verify"),
                        build_cmd=_parse_opt_str(section, "build_cmd", source, "verify"),
                        lint_cmd=_parse_opt_str(section, "lint_cmd", source, "verify"),
                        test_setup=_parse_opt_str(section, "test_setup", source, "verify"),
                        suite=suite, e2e=e2e)


def _parse_artifact_rules(raw: object, source: str) -> tuple[ArtifactRule, ...]:
    if not isinstance(raw, list):
        raise _fail(source, "artifact_rules", "must be a list")
    rules: list[ArtifactRule] = []
    for i, item in enumerate(raw):
        where = f"artifact_rules[{i}]"
        entry = _require_object(item, source, where, {"category", "pattern"})
        category = entry.get("category")
        if not isinstance(category, str) or category not in ARTIFACT_CATEGORIES:
            raise _fail(source, where, f"category must be one of {ARTIFACT_CATEGORIES}")
        pattern = entry.get("pattern")
        if not isinstance(pattern, str):
            raise _fail(source, where, "pattern must be a string")
        _valid_regex(pattern, source, where)
        rules.append(ArtifactRule(category=category, pattern=pattern))
    return tuple(rules)


# The profile's sections, one per RepoProfile field — a test pins the
# correspondence, so a key cannot pass validation without being built.
_SECTIONS: tuple[str, ...] = (
    "subsystems", "risk_tiers", "codeowners", "trusted_authors",
    "feature_labels",
    "priority_authors", "automation_bots", "dependency_manifests", "test_paths", "artifact_rules",
    "harness", "verify", "autofix", "authoring", "product_scope",
    "issue_redirects")


def parse_profile(payload: object, source: str) -> RepoProfile:
    """Validate a decoded profile document into a RepoProfile. Every problem is
    a SystemExit naming the offending location, so a malformed profile can
    never degrade to defaults silently. An omitted section means the generic
    default for that section."""
    doc = _require_object(payload, source, "top level", {"version", *_SECTIONS})
    if doc.get("version") != PROFILE_VERSION:
        raise _fail(source, "version", f"must be the integer {PROFILE_VERSION}")
    return RepoProfile(
        subsystems=_parse_subsystems(doc["subsystems"], source)
        if "subsystems" in doc else (),
        risk_tiers=_parse_risk_tiers(doc["risk_tiers"], source)
        if "risk_tiers" in doc else GENERIC_RISK_TIERS,
        codeowners=_parse_codeowners(doc["codeowners"], source)
        if "codeowners" in doc else CodeownersPolicy(),
        trusted_authors=_parse_str_list(doc["trusted_authors"], source, "trusted_authors")
        if "trusted_authors" in doc else (),
        feature_labels=_parse_str_list(doc["feature_labels"], source, "feature_labels")
        if "feature_labels" in doc else ("enhancement",),
        priority_authors=_parse_str_list(doc["priority_authors"], source, "priority_authors")
        if "priority_authors" in doc else (),
        automation_bots=_parse_str_list(doc["automation_bots"], source, "automation_bots")
        if "automation_bots" in doc else ("dependabot[bot]",),
        dependency_manifests=_parse_str_list(
            doc["dependency_manifests"], source, "dependency_manifests")
        if "dependency_manifests" in doc else GENERIC_DEPENDENCY_MANIFESTS,
        test_paths=_parse_test_paths(doc["test_paths"], source)
        if "test_paths" in doc else TestPaths(),
        artifact_rules=_parse_artifact_rules(doc["artifact_rules"], source)
        if "artifact_rules" in doc else GENERIC_ARTIFACT_RULES,
        harness=_parse_harness(doc["harness"], source)
        if "harness" in doc else HarnessPolicy(),
        verify=_parse_verify(doc["verify"], source)
        if "verify" in doc else VerifyPolicy(),
        autofix=_parse_autofix(doc["autofix"], source)
        if "autofix" in doc else AutofixPolicy(),
        authoring=_parse_authoring(doc["authoring"], source)
        if "authoring" in doc else AuthoringPolicy(),
        product_scope=_parse_product_scope(doc["product_scope"], source)
        if "product_scope" in doc else ProductScope(),
        issue_redirects=_parse_issue_redirects(doc["issue_redirects"], source)
        if "issue_redirects" in doc else (),
    )


@cache
def _load(path_str: str) -> RepoProfile:
    path = Path(path_str)
    if not path.is_absolute():
        path = settings.REPO_ROOT / path
    try:
        text = path.read_text()
    except FileNotFoundError:
        raise SystemExit(f"TRIAGE_PROFILE {path}: file not found")
    except (OSError, UnicodeDecodeError) as exc:
        raise SystemExit(f"TRIAGE_PROFILE {path}: unreadable: {exc}")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"TRIAGE_PROFILE {path}: invalid JSON: {exc}")
    return parse_profile(payload, str(path))


def reset_cache() -> None:
    """Drop the parsed-profile cache so a rewritten file at the same path is read
    again. `_load` is keyed by path, so a same-path rewrite is otherwise
    invisible."""
    _load.cache_clear()


def active() -> RepoProfile:
    """The configured repository profile. Reads settings on each call (cheap;
    the parsed file is cached per path) so tests can monkeypatch
    settings.profile_path() without cache invalidation. Profiles do not change
    mid-run."""
    if not settings.profile_path():
        return GENERIC
    return _load(settings.profile_path())


def _set_fields(value: object) -> object:
    """`value` as plain data, keeping only the fields that differ from their
    defaults, so code that adds a defaulted field fingerprints the same file
    the same way."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _set_fields(v) for f in dataclasses.fields(value)
                if (v := getattr(value, f.name)) != f.default}
    if isinstance(value, tuple):
        return [_set_fields(v) for v in value]
    return value


def stamp(p: RepoProfile) -> dict[str, object]:
    """What a worker heartbeat records of `p`: a fingerprint of the whole
    profile, plus the fields that most often change a safety verdict, for the
    health strip to show when machines disagree."""
    blob = json.dumps(_set_fields(p), sort_keys=True)
    t = p.risk_tiers
    return {"version": STAMP_VERSION,
            "fingerprint": hashlib.sha256(blob.encode()).hexdigest()[:12],
            "fixable_gates": list(p.autofix.fixable_gates),
            "tier_globs": [len(t.tier0_globs), len(t.tier1_globs), len(t.tier3_globs)]}
