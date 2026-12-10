"""Organisation discovery: listing per Git host, filters, refs, and safety."""

import unittest

from thinknxg_deploy.stack import discovery
from thinknxg_deploy.stack.discovery import CatalogSourceSpec, DiscoveryError, choose_refs, list_repositories
from thinknxg_deploy.stack.gitrepo import RemoteRefs


class FakeHost:
	def __init__(self, pages, not_found=()):
		self.pages, self.not_found, self.calls = pages, not_found, []

	def __call__(self, url, headers):
		self.calls.append((url, dict(headers)))
		for prefix in self.not_found:
			if prefix in url:
				raise discovery._NotFound(url)
		for prefix, (data, response_headers) in self.pages.items():
			if prefix in url:
				return data, response_headers
		raise AssertionError(f"unexpected request {url}")


def gh(name, **extra):
	return {"name": name, "full_name": f"thinknxg/{name}", "default_branch": "version-16", **extra}


def spec(**overrides):
	values = {"provider": "GitHub", "namespace": "thinknxg"}
	values.update(overrides)
	return CatalogSourceSpec(**values)


class TestListing(unittest.TestCase):
	def test_github_org_pages_and_filters(self):
		host = FakeHost(
			{
				"page=2": ([gh("thinkNXG-HRMS"), gh("thinkNXG-ERP-M", archived=True, fork=True)], {}),
				"orgs/thinknxg/repos": (
					[
						gh("thinkNXG-ERP"),
						gh("POSNext", fork=True),
						gh("secret", private=True),
						gh("site-demo"),
					],
					{"link": '<https://api.github.com/organizations/1/repos?page=2>; rel="next"'},
				),
			}
		)
		repos = list_repositories(spec(exclude=("*-demo",)), fetch=host, resolve=False)
		self.assertEqual([r.name for r in repos], ["POSNext", "thinkNXG-ERP", "thinkNXG-HRMS"])
		self.assertEqual(repos[1].web_url, "https://github.com/thinknxg/thinkNXG-ERP")
		self.assertEqual(len(host.calls), 2)
		self.assertTrue(all("Authorization" not in h for _u, h in host.calls))

	def test_forks_can_be_excluded_and_archived_included(self):
		host = FakeHost({"orgs/": ([gh("a", fork=True), gh("b", archived=True)], {})})
		repos = list_repositories(spec(include_forks=False, include_archived=True), fetch=host, resolve=False)
		self.assertEqual([r.name for r in repos], ["b"])

	def test_token_only_sent_for_private_sources(self):
		host = FakeHost({"orgs/": ([gh("secret", private=True)], {})})
		self.assertEqual(list_repositories(spec(), token="ghp_x", fetch=host, resolve=False), [])
		self.assertNotIn("Authorization", host.calls[-1][1])
		repos = list_repositories(spec(include_private=True), token="ghp_x", fetch=host, resolve=False)
		self.assertEqual([r.name for r in repos], ["secret"])
		self.assertEqual(host.calls[-1][1]["Authorization"], "Bearer ghp_x")

	def test_github_user_fallback_and_missing(self):
		host = FakeHost({"users/someone/repos": ([gh("x")], {})}, not_found=("orgs/",))
		self.assertEqual(len(list_repositories(spec(namespace="someone"), fetch=host, resolve=False)), 1)
		with self.assertRaisesRegex(DiscoveryError, "No GitHub organisation"):
			list_repositories(spec(), fetch=FakeHost({}, not_found=("orgs/", "users/")), resolve=False)

	def test_next_link_to_another_host_is_ignored(self):
		host = FakeHost(
			{"orgs/": ([gh("a")], {"link": '<https://evil.example.com/repos?page=2>; rel="next"'})}
		)
		self.assertEqual(len(list_repositories(spec(), fetch=host, resolve=False)), 1)
		self.assertEqual(len(host.calls), 1)

	def test_github_enterprise_api(self):
		host = FakeHost({"https://git.acme.com/api/v3/orgs/eng/repos": ([], {})})
		list_repositories(spec(host="git.acme.com", namespace="eng"), fetch=host, resolve=False)

	def test_gitlab_group_with_subgroups(self):
		host = FakeHost(
			{
				"page=2": ([{"path": "b", "path_with_namespace": "acme/sub/b", "visibility": "public"}], {}),
				"groups/acme%2Fsub/projects": (
					[
						{"path": "a", "path_with_namespace": "acme/sub/a", "visibility": "public"},
						{"path": "p", "path_with_namespace": "acme/sub/p", "visibility": "private"},
					],
					{"x-next-page": "2"},
				),
			}
		)
		repos = list_repositories(
			spec(provider="GitLab", host="gitlab.com", namespace="acme/sub"),
			token="glpat",
			fetch=host,
			resolve=False,
		)
		self.assertEqual(
			[r.web_url for r in repos], ["https://gitlab.com/acme/sub/a", "https://gitlab.com/acme/sub/b"]
		)

	def test_gitea_and_bitbucket(self):
		gitea = FakeHost({"api/v1/orgs/acme/repos": ([{"name": "x", "full_name": "acme/x"}], {})})
		repos = list_repositories(
			spec(provider="Gitea", host="git.acme.dev", namespace="acme"), fetch=gitea, resolve=False
		)
		self.assertEqual(repos[0].web_url, "https://git.acme.dev/acme/x")
		bb = FakeHost(
			{
				"repositories/acme": (
					{"values": [{"slug": "y", "full_name": "acme/y", "mainbranch": {"name": "main"}}]},
					{},
				)
			}
		)
		repos = list_repositories(
			spec(provider="Bitbucket", host="bitbucket.org", namespace="acme"), fetch=bb, resolve=False
		)
		self.assertEqual(
			(repos[0].web_url, repos[0].default_branch), ("https://bitbucket.org/acme/y", "main")
		)

	def test_rejects_unsafe_settings(self):
		for bad in (
			spec(namespace="../etc"),
			spec(namespace="a/b"),
			spec(namespace="-x"),
			spec(host="localhost"),
			spec(host="evil.com/path"),
			spec(provider="Bitbucket", host="bb.acme.com"),
			spec(provider="SVN"),
		):
			with self.subTest(bad=bad), self.assertRaises(DiscoveryError):
				list_repositories(bad, fetch=FakeHost({}), resolve=False)

	def test_http_endpoints_refused(self):
		with self.assertRaises(DiscoveryError):
			discovery.http_get_json("http://api.github.com/orgs/x/repos", {})


class TestRefs(unittest.TestCase):
	def test_version_branches_win(self):
		refs = RemoteRefs(branches={"main": "a", "version-16": "b", "version-15": "c"}, head="main")
		default, version_refs = choose_refs(refs, ["version-16", "version-15"], "version-16")
		self.assertEqual(default, "version-16")
		self.assertEqual(version_refs, {"version-16": "version-16", "version-15": "version-15"})

	def test_falls_back_to_repository_default(self):
		refs = RemoteRefs(branches={"develop": "a"}, head="develop")
		self.assertEqual(choose_refs(refs, ["version-16"], "version-16"), ("develop", {}))
		self.assertEqual(choose_refs(RemoteRefs(), ["version-16"], "version-16"), (None, {}))

	def test_display_name(self):
		self.assertEqual(discovery.display_name("thinkNXG-HRMS", None), "thinkNXG HRMS")
		self.assertEqual(discovery.display_name("hrms", "thinkNXG HR"), "thinkNXG HR")


if __name__ == "__main__":
	unittest.main()
