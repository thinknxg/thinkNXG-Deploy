"""Ansible stdout callback that prints the whole run as one JSON document.

thinkNXG Deploy reads playbook results from this output. ansible-core ships no
JSON stdout callback (the common ``json`` one lives in the ansible.posix
collection), so the app brings its own and works with a plain ``ansible-core``
install. The layout matches what the app parses:

    {"plays": [{"play": {"name": ...}, "tasks": [{"task": {"name": ...},
                "hosts": {"<host>": <task result>}}]}],
     "stats": {"<host>": {"ok": 1, "failures": 0, ...}}}

Results of ``no_log`` tasks are already censored by Ansible before they reach
a callback.
"""

import json

from ansible.module_utils.common.json import AnsibleJSONEncoder
from ansible.plugins.callback import CallbackBase

DOCUMENTATION = """
name: thinknxg_json
type: stdout
short_description: Whole run as one JSON document (thinkNXG Deploy)
description:
  - Prints plays, tasks, per-host results and stats as a single JSON document at the end of the run.
"""


class CallbackModule(CallbackBase):
	CALLBACK_VERSION = 2.0
	CALLBACK_TYPE = "stdout"
	CALLBACK_NAME = "thinknxg_json"

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.plays = []

	# -- structure -------------------------------------------------------

	def _current_play(self):
		if not self.plays:
			self.plays.append({"play": {"name": ""}, "tasks": []})
		return self.plays[-1]

	def _start_task(self, task):
		self._current_play()["tasks"].append(
			{"task": {"name": task.get_name(), "id": str(task._uuid)}, "hosts": {}}
		)

	def _task_entry(self, task):
		tasks = self._current_play()["tasks"]
		task_id = str(task._uuid)
		for entry in reversed(tasks):
			if entry["task"].get("id") == task_id:
				return entry
		# Ad-hoc runs (``ansible -m ping``) report results without a task start.
		self._start_task(task)
		return tasks[-1]

	def _record(self, result, **extra):
		data = dict(result._result)
		data.update(extra)
		self._task_entry(result._task)["hosts"][result._host.get_name()] = data

	# -- events ----------------------------------------------------------

	def v2_playbook_on_play_start(self, play):
		self.plays.append({"play": {"name": play.get_name(), "id": str(play._uuid)}, "tasks": []})

	def v2_playbook_on_task_start(self, task, is_conditional):
		self._start_task(task)

	def v2_playbook_on_handler_task_start(self, task):
		self._start_task(task)

	def v2_runner_on_ok(self, result, **kwargs):
		self._record(result)

	def v2_runner_on_failed(self, result, ignore_errors=False, **kwargs):
		self._record(result, failed=True, ignore_errors=bool(ignore_errors))

	def v2_runner_on_unreachable(self, result, **kwargs):
		self._record(result, unreachable=True)

	def v2_runner_on_skipped(self, result, **kwargs):
		self._record(result, skipped=True)

	def v2_playbook_on_stats(self, stats):
		summary = {host: stats.summarize(host) for host in sorted(stats.processed)}
		output = {"plays": self.plays, "stats": summary}
		self._display.display(json.dumps(output, cls=AnsibleJSONEncoder, indent=2, sort_keys=True))
