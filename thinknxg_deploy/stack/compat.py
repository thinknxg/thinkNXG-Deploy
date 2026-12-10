"""Compatibility checks and dependency ordering for Frappe application stacks."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

COMPATIBLE = "compatible"
INCOMPATIBLE = "incompatible"
CONDITIONAL = "conditional"
UNKNOWN = "unknown"

FRAMEWORK_PACKAGE = "frappe"


class DependencyError(ValueError):
	"""Raised when an app stack has missing or circular dependencies."""


def parse_version(value: str | None) -> Version | None:
	if not value:
		return None
	value = value.strip()
	if value[:1] in ("v", "V"):
		value = value[1:]
	try:
		return Version(value)
	except InvalidVersion:
		return None


def check_framework_compat(
	spec: str | None,
	*,
	framework_major: int,
	framework_version: str | None = None,
) -> tuple[str, str]:
	"""Check an app's ``frappe`` requirement against a target framework.

	``spec`` is the PEP 440 specifier an app declares, usually in
	``[tool.bench.frappe-dependencies] frappe = ">=16.0.0,<17.0.0"``.

	Returns ``(status, message)`` where status is one of COMPATIBLE,
	INCOMPATIBLE, CONDITIONAL (only part of the major is accepted and the exact
	framework version is unknown) or UNKNOWN (no requirement declared).
	"""
	if not spec or not spec.strip():
		return UNKNOWN, "App does not declare a framework requirement; compatibility cannot be verified."

	try:
		specifier = SpecifierSet(spec.strip(), prereleases=True)
	except InvalidSpecifier:
		return UNKNOWN, f"Framework requirement '{spec}' is not a valid version specifier."

	exact = parse_version(framework_version)
	if exact is not None:
		if exact.major != framework_major:
			return INCOMPATIBLE, (
				f"Framework version {exact} does not belong to major version {framework_major}."
			)
		if specifier.contains(exact):
			return COMPATIBLE, f"Requires frappe {spec}; framework {exact} satisfies it."
		return INCOMPATIBLE, f"Requires frappe {spec}; framework {exact} does not satisfy it."

	low = Version(f"{framework_major}.0.0")
	high = Version(f"{framework_major}.999.999")
	low_ok, high_ok = specifier.contains(low), specifier.contains(high)
	if low_ok and high_ok:
		return COMPATIBLE, f"Requires frappe {spec}; compatible with version {framework_major}."
	if (
		low_ok
		or high_ok
		or any(
			specifier.contains(Version(f"{framework_major}.{minor}.0")) for minor in (1, 5, 10, 25, 50, 100)
		)
	):
		return CONDITIONAL, (
			f"Requires frappe {spec}; only part of version {framework_major} is supported. "
			"Verify the exact framework release."
		)
	return INCOMPATIBLE, f"Requires frappe {spec}; not compatible with version {framework_major}."


@dataclass
class AppNode:
	name: str
	requires: list[str] = field(default_factory=list)
	order: int = 999


def order_apps(apps: Iterable[AppNode], *, available: Iterable[str] = ()) -> list[str]:
	"""Topologically sort apps so dependencies install first.

	``available`` lists packages that are already provided (e.g. the framework)
	and therefore satisfy a dependency without being part of the list.
	Ties are broken by the configured ``order`` then by name, so the result is
	deterministic.

	Raises DependencyError for missing or circular dependencies.
	"""
	nodes = {app.name: app for app in apps}
	provided = set(available) | {FRAMEWORK_PACKAGE}

	missing = sorted(
		{
			f"{app.name} requires {dep}"
			for app in nodes.values()
			for dep in app.requires
			if dep not in nodes and dep not in provided
		}
	)
	if missing:
		raise DependencyError("Missing required apps: " + "; ".join(missing))

	indegree = {name: 0 for name in nodes}
	dependents: dict[str, list[str]] = {name: [] for name in nodes}
	for app in nodes.values():
		for dep in set(app.requires):
			if dep in nodes:
				indegree[app.name] += 1
				dependents[dep].append(app.name)

	def sort_key(name: str):
		return (nodes[name].order if nodes[name].order is not None else 999, name)

	ready = sorted((n for n, d in indegree.items() if d == 0), key=sort_key)
	ordered: list[str] = []
	while ready:
		current = ready.pop(0)
		ordered.append(current)
		for child in dependents[current]:
			indegree[child] -= 1
			if indegree[child] == 0:
				ready.append(child)
		ready.sort(key=sort_key)

	if len(ordered) != len(nodes):
		cycle = sorted(n for n, d in indegree.items() if d > 0)
		raise DependencyError("Circular dependency between apps: " + ", ".join(cycle))
	return ordered


def newer_tags(current_tag: str, tags: Iterable[str], *, same_major: bool = True) -> list[str]:
	"""Return release tags newer than ``current_tag`` (highest first)."""
	current = parse_version(current_tag)
	if current is None:
		return []
	candidates = []
	for tag in tags:
		version = parse_version(tag)
		if version is None or version.is_prerelease or version <= current:
			continue
		if same_major and version.major != current.major:
			continue
		candidates.append((version, tag))
	return [tag for _, tag in sorted(candidates, reverse=True)]


def sort_tags(tags: Iterable[str]) -> list[str]:
	"""Version tags newest first (pre-releases after releases), then other tags alphabetically."""
	versioned, other = [], []
	for tag in tags:
		version = parse_version(tag)
		if version is None:
			other.append(tag)
		else:
			versioned.append((not version.is_prerelease, version, tag))
	return [t for *_, t in sorted(versioned, reverse=True)] + sorted(other)
