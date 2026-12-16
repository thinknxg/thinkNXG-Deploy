import re
from pathlib import Path

import jinja2
import pytest
import yaml

from thinknxg_deploy.stack import resources

ROOT = Path(__file__).parents[1] / "thinknxg_deploy/utils/ansible"
TEMPLATE = ROOT / "templates/stack-compose.yml.j2"
BASE = {
	"docker_image": "img:1",
	"frappe_version_label": "v16",
	"mariadb_image": "mariadb:11.8",
	"mariadb_args": [],
	"mariadb_healthcheck": "x",
	"redis_image": "redis:8",
	"ssl_enabled": 1,
}


def render(**extra):
	env = jinja2.Environment(loader=jinja2.FileSystemLoader("/"), keep_trailing_newline=True)
	return env.from_string(TEMPLATE.read_text()).render(**BASE, **extra)


def test_standard_profile_changes_nothing():
	text = render(**resources.profile_vars("Standard"))
	assert resources.MARK not in text
	assert text == render()  # same as a render with no profile at all
	env = yaml.safe_load(text)["services"]["backend"]["environment"]
	assert env["GUNICORN_WORKERS"] == "${GUNICORN_WORKERS:-2}"
	assert env["GUNICORN_THREADS"] == "${GUNICORN_THREADS:-4}"


@pytest.mark.parametrize("name", ["Light", "Minimal"])
def test_template_and_profile_agree_for_every_service(name):
	"""The template (used on upgrade) and the in-place edit use the same lines, so they cannot drift."""
	vars_ = resources.profile_vars(name)
	text = render(**vars_)
	services = yaml.safe_load(text)["services"]
	for service, lines in vars_["resource_lines"].items():
		for line in lines:
			key, value = line.split(": ", 1)
			assert str(services[service][key]) == value.strip('"'), (service, line)
		marked = [ln for ln in text.split(f"\n  {service}:\n", 1)[1].splitlines()[: len(lines)]]
		assert all(resources.MARK in ln for ln in marked), service
	untouched = set(services) - set(vars_["resource_lines"]) - {"configurator", "create-site"}
	for service in untouched:
		assert not {"cpus", "cpu_shares", "mem_limit"} & set(services[service]), service
	env = services["backend"]["environment"]
	assert env["GUNICORN_WORKERS"] == f"${{GUNICORN_WORKERS:-{vars_['gunicorn_workers']}}}"


def test_profiles_only_name_real_services_and_valid_values():
	template_services = set(yaml.safe_load(render())["services"])
	assert set(resources.SERVICES) <= template_services
	pattern = re.compile(
		r'^(cpu_shares: [0-9]{1,5}|cpus: "[0-9]{1,2}(\.[0-9]{1,2})?"|mem_limit: [0-9]{1,5}[mg])$'
	)
	for name in resources.profile_names():
		for service, lines in resources.profile_vars(name)["resource_lines"].items():
			assert service in resources.SERVICES
			assert all(pattern.match(ln) for ln in lines), (name, service)


def test_the_playbook_accepts_the_same_services_and_lines():
	pb = yaml.safe_load((ROOT / "playbooks/apply_resource_profile.yml").read_text())[0]
	assert pb["vars"]["allowed_services"] == list(resources.SERVICES)
	text = (ROOT / "playbooks/apply_resource_profile.yml").read_text()
	# lineinfile skips a line that exists elsewhere in the file, which broke shared settings before
	assert "lineinfile" in text and text.count("ansible.builtin.lineinfile") == 1  # only used to remove
	assert "ansible.builtin.replace" in text


def test_a_profile_is_stricter_as_it_gets_smaller():
	std, light, minimal = (resources.PROFILES[n] for n in ("Standard", "Light", "Minimal"))
	assert std["gunicorn_workers"] >= light["gunicorn_workers"] >= minimal["gunicorn_workers"]
	assert not std["services"]
	assert all(
		"cpus" not in v and "mem_limit" not in v for v in light["services"].values()
	)  # Light never caps
	assert all("cpus" in v for v in minimal["services"].values())


@pytest.mark.parametrize(
	"text,expect",
	[
		("1.5GiB", 1610612736),
		("300MB", 300_000_000),
		("2.1kB", 2100),
		("0B", 0),
		("", 0),
		("n/a", 0),
		("12.5MiB / 7GiB", 13107200),
	],
)
def test_parse_size(text, expect):
	assert resources.parse_size(text) == expect


def test_parse_percent():
	assert resources.parse_percent("231.40%") == 231.4
	assert resources.parse_percent("--") == 0.0


def container(name, project, service, cpu, mem="100MiB / 7GiB", state="running", restarts=0, log=0, **extra):
	return {
		"name": name,
		"project": project,
		"service": service,
		"cpu": cpu,
		"mem": mem,
		"state": state,
		"restarts": restarts,
		"log_bytes": log,
		**extra,
	}


def test_summary_groups_containers_by_site_and_sorts_busiest_first():
	usage = {
		"containers": [
			container("a-backend-1", "a", "backend", "150%"),
			container("a-db-1", "a", "db", "90%", mem="1GiB / 7GiB"),
			container("b-backend-1", "b", "backend", "10%"),
		]
	}
	s = resources.summarise(usage)
	assert [x["project"] for x in s["sites"]] == ["a", "b"]
	assert s["sites"][0]["cpu_cores"] == 2.4 and s["sites"][0]["containers"] == 2
	assert s["containers"][0]["name"] == "a-backend-1"


def titles(recs):
	return [r["title"] for r in recs]


def run_recs(containers, metrics, **usage_extra):
	usage = {"containers": containers, **usage_extra}
	return resources.recommend(resources.summarise(usage), usage, metrics)


def test_crash_looping_container_is_reported_first():
	recs = run_recs(
		[
			container("a-queue-1", "a", "queue-short", "40%", state="restarting", restarts=12),
			container("a-db-1", "a", "db", "10%"),
		],
		{"cores": 4, "load": [1, 1, 1]},
	)
	assert recs[0]["level"] == "bad" and "keeps restarting" in recs[0]["title"]


def test_recent_spike_is_not_treated_as_a_permanent_problem():
	recs = run_recs([container("a-db-1", "a", "db", "20%")], {"cores": 4, "load": [3.67, 1.71, 1.17]})
	assert any("recent spike" in t for t in titles(recs))


def test_one_greedy_site_is_named_with_its_share():
	recs = run_recs(
		[container("a-backend-1", "a", "backend", "300%"), container("b-backend-1", "b", "backend", "40%")],
		{"cores": 4, "load": [3.4, 3.2, 3.0]},
	)
	greedy = next(r for r in recs if "uses" in r["title"] and "container CPU" in r["title"])
	assert greedy["action"] == "profile:a"


def test_full_disk_points_to_cleanup_with_numbers():
	recs = run_recs(
		[container("a-db-1", "a", "db", "5%", log=2 * 1024**3)],
		{"cores": 4, "load": [0.2, 0.2, 0.2], "disk_total": 142 * 1024**3, "disk_used": 129 * 1024**3},
		docker_df=[
			{"type": "Images", "reclaimable": "10GB (60%)"},
			{"type": "Build Cache", "reclaimable": "3GB"},
		],
	)
	disk = next(r for r in recs if "disk is" in r["title"])
	assert disk["level"] == "bad" and "90%" in disk["title"] and disk["action"] == "cleanup"
	assert "13.0 GB" in disk["detail"] or "12.1 GB" in disk["detail"]


def test_healthy_server_gets_a_clear_all_ok():
	recs = run_recs(
		[container("a-db-1", "a", "db", "5%")],
		{
			"cores": 4,
			"load": [0.2, 0.2, 0.2],
			"disk_total": 100 * 1024**3,
			"disk_used": 30 * 1024**3,
			"mem_total": 8 * 1024**3,
			"mem_used": 2 * 1024**3,
		},
	)
	assert titles(recs) == ["No problems found"]


def test_project_name_matches_the_playbooks():
	assert resources.project_of("BENCH-0032") == "bench-0032"
	assert resources.project_of("My Site.1") == "my_site_1"


def test_containers_without_a_compose_label_are_not_grouped_under_no_value():
	s = resources.summarise({"containers": [container("lonely-bench", "<no value>", "<no value>", "1%")]})
	assert s["sites"][0]["project"] == "lonely-bench"  # falls back to the container name
	assert s["containers"][0]["project"] == "" and s["containers"][0]["service"] == ""


def test_a_busy_host_process_is_reported_but_our_own_tools_are_not():
	busy = {"containers": [], "host_top": [{"pid": "9", "comm": "unattended-upgr", "cpu": "180", "mem": ""}]}
	recs = resources.recommend(resources.summarise(busy), busy, {"cores": 4, "load": [1, 1, 1]})
	assert any("unattended-upgr" in r["title"] for r in recs)
	ours = {
		"containers": [],
		"host_top": [
			{"pid": "9", "comm": "ps", "cpu": "99", "mem": ""},
			{"pid": "8", "comm": "python3", "cpu": "99", "mem": ""},
		],
	}
	recs = resources.recommend(resources.summarise(ours), ours, {"cores": 4, "load": [1, 1, 1]})
	assert [r["title"] for r in recs] == ["No problems found"]
