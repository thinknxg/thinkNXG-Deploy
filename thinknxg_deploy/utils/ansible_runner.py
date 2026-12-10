import json

import frappe

from thinknxg_deploy.stack.redact import redact_obj
from thinknxg_deploy.thinknxg_deploy.doctype.ansible_log.ansible_log import log_ansible_result
from thinknxg_deploy.thinknxg_deploy.utils.ansible.src.AnsibleRunner import AnsibleOps


def run_playbook(**kwargs):
	"""
	Run an Ansible playbook on a server and log the result.

	Accepted args (one of host or server_name is required):
	  - host / server_ip:    IP or DNS of the server
	  - server_name:         name of the Server doctype record

	Optional (class can auto-resolve from Server doctype if omitted):
	  - user, port, private_key

	Playbook:
	  - playbook_path: absolute path OR short name like "prepare" / "prepare.yml"
	  - extra_vars: dict (JSON)
	  - become: bool
	  - become_user: str
	  - timeout: int (seconds)
	"""
	try:
		host = kwargs.get("host") or kwargs.get("server_ip")
		server_name = kwargs.get("server_name")
		playbook_arg = kwargs.get("playbook_path")
		if not playbook_arg or not (host or server_name):
			frappe.throw("Missing required fields: playbook_path and one of host or server_name")

		extra_vars = kwargs.get("extra_vars", {}) or {}
		become = bool(kwargs.get("become", False))
		become_user = kwargs.get("become_user")
		timeout = kwargs.get("timeout")
		# Values that must never reach logs / UI (tokens, passwords).
		secrets = [s for s in (kwargs.get("secrets") or []) if s]

		runner = AnsibleOps()
		result = runner.run_playbook(
			server_ip=host,
			server_name=server_name,
			playbook_path=playbook_arg,
			extra_vars=extra_vars,
			become=become,
			become_user=become_user,
			timeout=int(timeout) if timeout else None,
		)

		result = redact_obj(result, secrets)

		stats = result.get("stats", {})
		host_stats = next(iter(stats.values())) if stats else {}
		failures = host_stats.get("failures", 0)
		ok = bool(result.get("ok")) and failures == 0

		if server_name:
			server_docname = server_name
		else:
			server_docname = frappe.db.get_value("Server", {"server_ip": host}, "name")
			if not server_docname:
				frappe.throw(f"No Server document found with server_ip={host}")

		log_id = log_ansible_result(
			result_json=result,
			operation="Playbook",
			server=server_docname,
			bench=extra_vars.get("bench_name"),
			site=None,
		)

		return {
			"status": "success" if ok else "error",
			"ok": ok,
			"bench": extra_vars.get("bench_name"),
			"server": server_docname,
			"message": f"Playbook executed on {server_docname}",
			"log_id": log_id,
			"data": result,
		}

	except Exception as e:
		secrets = [s for s in (kwargs.get("secrets") or []) if s]
		frappe.log_error(redact_obj(frappe.get_traceback(), secrets), "run_playbook API error")
		return {"status": "error", "message": redact_obj(str(e), secrets)}


@frappe.whitelist()
def ping_server(**kwargs):
	"""
	Ping a remote server via Ansible and log the result.

	Accepted args (one of host or server_name is required):
	  - host:        server IP / DNS (alias: server_ip)
	  - server_name: name of Server doctype record (primary key)

	Optional (class will auto-resolve from Server doctype if omitted):
	  - user
	  - port
	  - private_key
	"""
	try:
		host = kwargs.get("host") or kwargs.get("server_ip")
		server_name = kwargs.get("server_name")

		if not host and not server_name:
			frappe.throw("Provide either 'host' (server_ip) or 'server_name'")

		target = server_name or frappe.db.get_value("Server", {"server_ip": host}, "name")
		if not target or not frappe.has_permission("Server", "write", target):
			frappe.throw(frappe._("Not permitted to verify this server."), frappe.PermissionError)

		runner = AnsibleOps()
		result = runner.run_ping(
			server_ip=host,
			server_name=server_name,
		)

		ok = bool(result.get("ok"))
		status = "Verified" if ok else "Failed"

		if server_name:
			server_docname = server_name
		else:
			server_docname = frappe.db.get_value("Server", {"server_ip": host}, "name")
			if not server_docname:
				frappe.throw(f"No Server document found with server_ip={host}")

		frappe.db.set_value(
			"Server",
			server_docname,
			{"verify_status": status, "last_verified_at": frappe.utils.now_datetime()},
		)
		frappe.db.commit()

		log_id = log_ansible_result(
			result_json=result,
			operation="Ping",
			server=server_docname,
		)

		return {
			"status": "success" if ok else "error",
			"ok": ok,
			"server": server_docname,
			"message": f"Ping executed on {server_docname}",
			"log_id": log_id,
		}

	except Exception as e:
		frappe.log_error(frappe.get_traceback(), "ping_server API error")
		return {"status": "error", "message": str(e)}


def extract_marker(result: dict, marker: str) -> list:
	"""Collect JSON payloads printed by playbooks as ``debug: msg: "<MARKER> {json}"``."""
	payloads = []
	raw = (result.get("data") or result).get("raw_json") or {}
	for play in raw.get("plays", []):
		for task in play.get("tasks", []):
			for host_result in (task.get("hosts") or {}).values():
				msg = host_result.get("msg")
				if isinstance(msg, str) and msg.startswith(marker + " "):
					try:
						payloads.append(json.loads(msg[len(marker) + 1 :]))
					except ValueError:
						payloads.append(msg[len(marker) + 1 :])
	return payloads


def failure_message(result: dict) -> str:
	"""Best human readable error out of a failed playbook result."""
	raw = (result.get("data") or {}).get("raw_json") or {}
	# The last failure is the one that stopped the play: earlier ones may have
	# been handled by a rescue block, whose final "fail" task carries the summary.
	failures = []
	for play in raw.get("plays", []):
		for task in play.get("tasks", []):
			task_name = (task.get("task") or {}).get("name") or ""
			for host_result in (task.get("hosts") or {}).values():
				if host_result.get("ignore_errors"):
					continue
				if host_result.get("failed") or host_result.get("unreachable"):
					failures.append((task_name, _host_failure_text(host_result)))
	if failures:
		labelled = [f"{name}: {text}" if name else text for name, text in failures]
		# A rescue block turns the real error into a generic final "fail"; show
		# the first error (the cause) together with that final message.
		message = labelled[-1] if len(labelled) == 1 else f"{labelled[0]} | {labelled[-1]}"
		return message[:2000]
	data = result.get("data") or {}
	return str(result.get("message") or data.get("stderr_tail") or "Unknown error")[:2000]


def _host_failure_text(host_result: dict) -> str:
	"""Error text of one host's task result, looking inside loop items.

	For a loop Ansible only reports "One or more items failed"; the real
	messages are on the failed items.
	"""
	items = [i for i in host_result.get("results") or [] if isinstance(i, dict)]
	seen = []
	for item in filter(_item_failed, items):
		text = _result_text(item)
		if text and text not in seen:
			seen.append(text)
	if seen:
		return "; ".join(seen)
	return _result_text(host_result)


def _result_text(result: dict) -> str:
	"""msg of a task result, with the command's own error output when there is one.

	For command/shell tasks Ansible's msg is only "non-zero return code"; the
	reason is in stderr (or stdout).
	"""
	msg = str(result.get("msg") or "").strip()
	output = str(result.get("stderr") or "").strip() or str(result.get("stdout") or "").strip()
	if output and "rc" in result:
		output = "\n".join(output.splitlines()[-15:])
		return f"{msg} ({output})" if msg else output
	return msg or output


def _item_failed(item: dict) -> bool:
	"""Whether one loop item failed.

	Newer ansible-core drops the ``failed`` key from item results, so a module
	exception, a true ``failed_when`` or a non-zero return code also count.
	"""
	if item.get("failed") or item.get("unreachable") or item.get("failed_when_result"):
		return True
	if "exception" in item:
		return True
	rc = item.get("rc")
	return isinstance(rc, int) and rc != 0 and item.get("failed_when_result") is not False


def ping_all_servers():
	"""Scheduled health check of every registered server."""
	for name in frappe.get_all(
		"Server", filters={"verify_status": ("in", ("Verified", "Prepared"))}, pluck="name"
	):
		try:
			runner = AnsibleOps()
			if runner.run_ping(server_name=name).get("ok"):
				frappe.db.set_value("Server", name, "last_verified_at", frappe.utils.now_datetime())
			else:
				# Keep the prepared status; just surface the problem.
				frappe.log_error(f"Server {name} is unreachable", "thinkNXG server health check")
		except Exception:
			frappe.log_error(frappe.get_traceback(), "thinkNXG server health check")
