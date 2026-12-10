import unittest

from thinknxg_deploy.stack.gitrepo import (
	Credentials,
	RepoValidationError,
	authenticated_url,
	default_username,
	detect_metadata,
	parse_hooks,
	parse_ls_remote,
	parse_pyproject,
	parse_repo_url,
	validate_app_name,
	validate_ref,
)

PUBLIC = lambda host: ["140.82.112.3"]  # noqa: E731 - fake public resolver
PRIVATE = lambda host: ["10.0.0.7"]  # noqa: E731


class TestRepoUrl(unittest.TestCase):
	def test_official_frappe_repo_accepted(self):
		repo = parse_repo_url("https://github.com/frappe/frappe", resolver=PUBLIC)
		self.assertEqual(repo.url, "https://github.com/frappe/frappe")
		self.assertEqual((repo.owner, repo.name), ("frappe", "frappe"))

	def test_thinknxg_web_url_with_branch(self):
		repo = parse_repo_url("https://github.com/thinknxg/thinkNXG/tree/version-16", resolver=PUBLIC)
		self.assertEqual(repo.url, "https://github.com/thinknxg/thinkNXG")
		self.assertEqual(repo.owner, "thinknxg")
		self.assertEqual(repo.ref_hint, "version-16")

	def test_third_party_hosts_and_groups(self):
		for url, expected in [
			("https://gitlab.com/acme/erp/custom_app.git", "https://gitlab.com/acme/erp/custom_app"),
			("https://bitbucket.org/team/app/src/main/", "https://bitbucket.org/team/app"),
			("https://git.example.com:8443/org/app", "https://git.example.com:8443/org/app"),
			("https://gitlab.com/acme/app/-/tree/release/v2", "https://gitlab.com/acme/app"),
		]:
			with self.subTest(url=url):
				self.assertEqual(parse_repo_url(url, resolver=PUBLIC).url, expected)

	def test_rejects_unsafe_urls(self):
		bad = [
			"",
			"file:///etc/passwd",
			"git://github.com/frappe/frappe",
			"ext::sh -c touch% /tmp/pwned",
			"http://github.com/frappe/frappe",
			"https://user:token@github.com/frappe/frappe",
			"https://github.com/frappe",
			"https://github.com/frappe/frappe?x=1",
			"https://github.com/frappe/frappe;rm -rf /",
			"https://github.com/frappe/fr appe",
			"https://github.com/-oProxyCommand/x",
			"https://localhost/a/b",
		]
		for url in bad:
			with self.subTest(url=url), self.assertRaises(RepoValidationError):
				parse_repo_url(url, resolver=PUBLIC)

	def test_ssh_urls(self):
		for url, expected, port in [
			("git@github.com:acme/private_app.git", "ssh://git@github.com/acme/private_app", None),
			("ssh://git@github.com/acme/private_app", "ssh://git@github.com/acme/private_app", None),
			(
				"ssh://git@gitlab.example.com:2222/grp/sub/app.git",
				"ssh://git@gitlab.example.com:2222/grp/sub/app",
				2222,
			),
			("ssh://git@github.com:22/acme/app", "ssh://git@github.com/acme/app", None),
		]:
			with self.subTest(url=url):
				repo = parse_repo_url(url, resolver=PUBLIC)
				self.assertTrue(repo.is_ssh)
				self.assertEqual(repo.url, expected)
				self.assertEqual(repo.port, port)
				self.assertEqual(repo.ssh_user, "git")
				self.assertEqual(repo.clone_url, expected + ".git")

	def test_rejects_unsafe_ssh_urls(self):
		bad = [
			"git@-oProxyCommand=touch:a/b",
			"-oProxyCommand=x@github.com:a/b",
			"git@github.com:-upload-pack/b",
			"git@github.com:acme",
			"ssh://git:pw@github.com/a/b",
			"ssh://git@github.com:99999/a/b",
			"git@localhost:a/b",
			"git@github.com:a/b;id",
		]
		for url in bad:
			with self.subTest(url=url), self.assertRaises(RepoValidationError):
				parse_repo_url(url, resolver=PUBLIC)
		with self.assertRaises(RepoValidationError):
			parse_repo_url("git@github.com:acme/app.git", resolver=PRIVATE)
		with self.assertRaises(RepoValidationError):
			parse_repo_url("git@github.com:acme/app.git", resolver=PUBLIC, allow_ssh=False)

	def test_ssh_url_never_carries_credentials(self):
		repo = parse_repo_url("git@github.com:acme/app.git", resolver=PUBLIC)
		creds = Credentials(ssh_private_key="-----BEGIN OPENSSH PRIVATE KEY-----x", known_hosts="h k v")
		self.assertEqual(authenticated_url(repo, creds), "ssh://git@github.com/acme/app")
		self.assertNotIn("PRIVATE", repr(creds))

	def test_private_network_hosts_blocked_unless_allowed(self):
		with self.assertRaises(RepoValidationError):
			parse_repo_url("https://git.internal-corp.net/a/b", resolver=PRIVATE)
		with self.assertRaises(RepoValidationError):
			parse_repo_url("https://192.168.1.10/a/b")
		repo = parse_repo_url("https://192.168.1.10/a/b", allow_private_hosts=True)
		self.assertEqual(repo.host, "192.168.1.10")

	def test_authenticated_url_uses_provider_username(self):
		repo = parse_repo_url("https://github.com/acme/private_app", resolver=PUBLIC)
		url = authenticated_url(repo, Credentials(token="ghp_abc/def"))
		self.assertEqual(url, "https://x-access-token:ghp_abc%2Fdef@github.com/acme/private_app")
		self.assertEqual(authenticated_url(repo, None), "https://github.com/acme/private_app")
		self.assertEqual(default_username("gitlab.com"), "oauth2")
		self.assertNotIn("ghp", repr(Credentials(token="ghp_secret")))


class TestRefsAndNames(unittest.TestCase):
	def test_valid_refs(self):
		for ref in ["version-16", "main", "develop", "v16.9.1", "release/2026.1", "feature_x"]:
			self.assertEqual(validate_ref(ref), ref)

	def test_invalid_refs(self):
		for ref in [
			"",
			"-x",
			"a..b",
			"a b",
			"x;rm",
			"a/",
			"x.lock",
			"$(id)",
			"a@{1}",
			"`id`",
			".hidden",
			"a//b",
		]:
			with self.subTest(ref=ref), self.assertRaises(RepoValidationError):
				validate_ref(ref)

	def test_app_names(self):
		self.assertEqual(validate_app_name("thinknxg_rental"), "thinknxg_rental")
		for name in ["Rental", "1app", "my-app", "a;b", ""]:
			with self.subTest(name=name), self.assertRaises(RepoValidationError):
				validate_app_name(name)

	def test_parse_ls_remote_prefers_peeled_tags(self):
		out = (
			"ref: refs/heads/version-16\tHEAD\n"
			f"{'a' * 40}\tHEAD\n"
			f"{'a' * 40}\trefs/heads/version-16\n"
			f"{'b' * 40}\trefs/tags/v16.1.0\n"
			f"{'c' * 40}\trefs/tags/v16.1.0^{{}}\n"
			"garbage line\n"
		)
		refs = parse_ls_remote(out)
		self.assertEqual(refs.head, "version-16")
		self.assertEqual(refs.branches, {"version-16": "a" * 40})
		self.assertEqual(refs.tags, {"v16.1.0": "c" * 40})


class TestMetadataDetection(unittest.TestCase):
	def test_parse_pyproject(self):
		data = parse_pyproject(
			'[project]\nname = "erpnext"\nrequires-python = ">=3.14"\n'
			'[tool.bench.frappe-dependencies]\nfrappe = ">=16.0.0,<17.0.0"\nhrms = ">=16"\n'
		)
		self.assertEqual(data["name"], "erpnext")
		self.assertEqual(data["frappe_spec"], ">=16.0.0,<17.0.0")
		self.assertEqual(data["app_dependencies"], {"hrms": ">=16"})

	def test_parse_hooks_does_not_execute_code(self):
		hooks = parse_hooks(
			'import os\nos.system("touch /tmp/pwned")\napp_name = "hrms"\napp_title = "Frappe HR"\n'
			'required_apps = ["frappe/erpnext"]\nrequired_apps_dynamic = compute()\n'
		)
		self.assertEqual(hooks, {"app_name": "hrms", "app_title": "Frappe HR", "required_apps": ["erpnext"]})

	def _reader(self, files):
		return lambda path: files.get(path)

	def test_detect_custom_app(self):
		files = {
			"pyproject.toml": '[project]\nname = "kreatao_app"\n[tool.bench.frappe-dependencies]\nfrappe = ">=16.0.0,<17.0.0"\n',
			"kreatao_app/hooks.py": 'app_name = "kreatao_app"\napp_title = "Kreatao App"\nrequired_apps = ["erpnext"]\n',
			"kreatao_app/modules.txt": "Kreatao App",
			"kreatao_app/__init__.py": '__version__ = "1.2.0"\n',
		}
		meta = detect_metadata(self._reader(files), list(files))
		self.assertTrue(meta.is_frappe_app)
		self.assertFalse(meta.is_framework)
		self.assertEqual((meta.package, meta.title, meta.version), ("kreatao_app", "Kreatao App", "1.2.0"))
		self.assertEqual(meta.required_apps, ["erpnext"])

	def test_detect_framework_fork(self):
		files = {
			"pyproject.toml": '[project]\nname = "frappe"\nrequires-python = ">=3.14,<3.15"\n',
			"frappe/hooks.py": 'app_name = "frappe"\napp_title = "thinkNXG Framework"\n',
			"frappe/modules.txt": "Core",
			"frappe/__init__.py": '__version__ = "16.63.2"\n',
			"package.json": '{"engines": {"node": ">=24"}}',
		}
		meta = detect_metadata(self._reader(files), list(files))
		self.assertTrue(meta.is_framework)
		self.assertEqual(meta.version, "16.63.2")
		self.assertEqual(meta.title, "thinkNXG Framework")
		self.assertEqual(meta.node_engine, ">=24")

	def test_detect_non_frappe_repository(self):
		files = {"README.md": "x", "setup.py": "name='requests'"}
		meta = detect_metadata(self._reader(files), list(files))
		self.assertFalse(meta.is_frappe_app)
