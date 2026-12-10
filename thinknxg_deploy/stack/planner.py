"""Pre-flight validation of a framework + apps stack for install and upgrade."""

from __future__ import annotations

from dataclasses import dataclass, field

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from .compat import (
	COMPATIBLE,
	CONDITIONAL,
	INCOMPATIBLE,
	AppNode,
	DependencyError,
	check_framework_compat,
	order_apps,
	parse_version,
)
from .gitrepo import AppMetadata


@dataclass
class AppCheck:
	name: str
	package: str | None
	status: str
	message: str
	version: str | None = None
	commit: str | None = None


@dataclass
class StackReport:
	framework_major: int
	framework_version: str | None = None
	ok: bool = True
	errors: list[str] = field(default_factory=list)
	warnings: list[str] = field(default_factory=list)
	apps: list[AppCheck] = field(default_factory=list)
	install_order: list[str] = field(default_factory=list)  # app packages, dependencies first

	def error(self, message: str) -> None:
		self.ok = False
		self.errors.append(message)

	def as_dict(self) -> dict:
		return {
			"ok": self.ok,
			"framework_major": self.framework_major,
			"framework_version": self.framework_version,
			"errors": self.errors,
			"warnings": self.warnings,
			"install_order": self.install_order,
			"apps": [check.__dict__ for check in self.apps],
		}


def _python_ok(requires_python: str | None, python_version: str | None) -> bool | None:
	if not requires_python or not python_version:
		return None
	try:
		spec = SpecifierSet(requires_python)
	except InvalidSpecifier:
		return None
	# "3.14" -> check a patch release of that minor
	return spec.contains(Version(f"{python_version}.0" if python_version.count(".") == 1 else python_version))


def plan_stack(
	*,
	framework_major: int,
	framework: AppMetadata,
	framework_label: str = "framework",
	apps: dict[str, AppMetadata],
	orders: dict[str, int] | None = None,
	python_version: str | None = None,
) -> StackReport:
	"""Validate a stack.

	``apps`` maps a display name (the Apps document name) to its detected
	metadata. The framework is validated separately because it is passed to the
	image build as the bench framework source, not as an installable app.
	"""
	report = StackReport(framework_major=framework_major, framework_version=framework.version)
	orders = orders or {}

	if not framework.is_framework:
		report.error(
			f"'{framework_label}' is not a Frappe Framework repository (expected a 'frappe' package)."
		)
	fw_version = parse_version(framework.version)
	if fw_version is not None and fw_version.major != framework_major:
		report.error(
			f"'{framework_label}' is version {framework.version}, but Frappe Version {framework_major} was selected."
		)
	elif fw_version is None:
		report.warnings.append(f"Could not detect the version of '{framework_label}'.")
	if _python_ok(framework.requires_python, python_version) is False:
		report.error(
			f"'{framework_label}' requires Python {framework.requires_python}, "
			f"but the Version {framework_major} image uses Python {python_version}."
		)

	seen_packages: dict[str, str] = {}
	nodes: list[AppNode] = []
	package_to_name: dict[str, str] = {}

	for name, meta in apps.items():
		check = AppCheck(
			name=name,
			package=meta.package,
			status=COMPATIBLE,
			message="",
			version=meta.version,
			commit=meta.commit,
		)
		report.apps.append(check)

		if meta.is_framework:
			check.status = INCOMPATIBLE
			check.message = (
				"This repository is a Frappe Framework fork; select it as the framework source instead."
			)
			report.error(f"{name}: {check.message}")
			continue
		if not meta.is_frappe_app or not meta.package:
			check.status = INCOMPATIBLE
			check.message = (
				"Repository does not contain a Frappe application (hooks.py / modules.txt not found)."
			)
			report.error(f"{name}: {check.message}")
			continue
		if meta.package in seen_packages:
			check.status = INCOMPATIBLE
			check.message = f"Package '{meta.package}' is also provided by {seen_packages[meta.package]}."
			report.error(f"{name}: {check.message}")
			continue
		seen_packages[meta.package] = name
		package_to_name[meta.package] = name

		status, message = check_framework_compat(
			meta.frappe_spec, framework_major=framework_major, framework_version=framework.version
		)
		check.status, check.message = status, message
		if status == INCOMPATIBLE:
			report.error(f"{name}: {message}")
		elif status != COMPATIBLE:
			report.warnings.append(f"{name}: {message}")

		if _python_ok(meta.requires_python, python_version) is False:
			check.status = INCOMPATIBLE
			check.message = f"Requires Python {meta.requires_python}; image uses Python {python_version}."
			report.error(f"{name}: {check.message}")

		for warning in meta.warnings:
			report.warnings.append(f"{name}: {warning}")

		nodes.append(
			AppNode(name=meta.package, requires=list(meta.required_apps), order=orders.get(name, 999))
		)

	try:
		report.install_order = order_apps(nodes)
	except DependencyError as exc:
		report.error(str(exc))

	for check in report.apps:
		if check.status == CONDITIONAL and report.ok:
			check.message += " Proceed only after confirming the exact versions."
	return report
