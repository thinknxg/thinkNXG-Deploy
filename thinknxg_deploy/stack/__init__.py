"""Framework-independent core of the thinkNXG Deployment Manager.

Everything in this package is plain Python (no ``frappe`` import) so it can be
unit tested without a bench and reused from doctypes, APIs and background jobs.

Modules:
	catalog   - supported framework versions and the default application sources
	gitrepo   - vendor-neutral Git URL / ref validation, remote ref lookup and
	            Frappe app metadata detection
	compat    - version-spec compatibility checks and dependency ordering
	redact    - helpers that strip credentials from text before it is logged
"""
