"""SSH deploy keys: key handling, host-key pinning and a real git-over-SSH
round trip against a throwaway local sshd (skipped when OpenSSH is missing)."""

import getpass
import os
import runpy
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from thinknxg_deploy.stack.gitrepo import (
	Credentials,
	GitClient,
	GitOperationError,
	RepoValidationError,
	parse_repo_url,
)
from thinknxg_deploy.stack.sshbuild import SSHBundle
from thinknxg_deploy.stack.sshkeys import (
	SSHKeyError,
	generate_deploy_key,
	host_key_fingerprints,
	known_hosts_pattern,
	load_private_key,
	public_key_fingerprint,
	scan_host_keys,
	validate_known_hosts,
)

FILES = Path(__file__).resolve().parents[1] / "thinknxg_deploy" / "utils" / "ansible" / "files"
ED25519_HOST_LINE = (
	"github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


class TestDeployKeys(unittest.TestCase):
	def test_generate_ed25519(self):
		private, public = generate_deploy_key("thinknxg acme app")
		self.assertTrue(private.startswith("-----BEGIN OPENSSH PRIVATE KEY-----"))
		self.assertTrue(public.startswith("ssh-ed25519 "))
		self.assertTrue(public.endswith("thinknxg-acme-app"))
		self.assertTrue(public_key_fingerprint(public).startswith("SHA256:"))

	def test_load_round_trip(self):
		private, public = generate_deploy_key()
		normalised, derived = load_private_key(private + "\n\n")
		self.assertEqual(derived.split()[:2], public.split()[:2])
		self.assertEqual(load_private_key(normalised)[1].split()[:2], public.split()[:2])

	def test_rejects_bad_keys(self):
		_private, public = generate_deploy_key()
		for bad in (
			"",
			public,
			"-----BEGIN OPENSSH PRIVATE KEY-----\nnot a key\n-----END OPENSSH PRIVATE KEY-----",
		):
			with self.subTest(bad=bad[:30]), self.assertRaises(SSHKeyError):
				load_private_key(bad)

	@unittest.skipUnless(shutil.which("ssh-keygen"), "ssh-keygen is required")
	def test_rejects_passphrase_protected_key(self):
		with tempfile.TemporaryDirectory() as tmp:
			key = os.path.join(tmp, "k")
			subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "secret", "-f", key], check=True)
			with self.assertRaisesRegex(SSHKeyError, "passphrase"):
				load_private_key(Path(key).read_text())

	def test_known_hosts_validation(self):
		self.assertEqual(
			validate_known_hosts(ED25519_HOST_LINE + "\n# comment\n", "github.com"), ED25519_HOST_LINE + "\n"
		)
		port_line = ED25519_HOST_LINE.replace("github.com", "[git.example.com]:2222", 1)
		validate_known_hosts(port_line, "git.example.com", 2222)
		self.assertEqual(known_hosts_pattern("git.example.com", 2222), "[git.example.com]:2222")
		for bad in (
			"",
			"@cert-authority * ssh-ed25519 AAAA",
			"github.com ssh-dss AAAAB3NzaC1kc3M=",
			"github.com ssh-ed25519 not*base64",
			'command="x" github.com ssh-ed25519 AAAA',
		):
			with self.subTest(bad=bad), self.assertRaises(SSHKeyError):
				validate_known_hosts(bad)
		with self.assertRaises(SSHKeyError):
			validate_known_hosts(ED25519_HOST_LINE, "gitlab.com")

	def test_fingerprint_matches_ssh_keygen_format(self):
		# Published GitHub ed25519 host key fingerprint.
		self.assertEqual(
			host_key_fingerprints(ED25519_HOST_LINE),
			["ssh-ed25519 SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"],
		)


def _free_port() -> int:
	with socket.socket() as sock:
		sock.bind(("127.0.0.1", 0))
		return sock.getsockname()[1]


def _sshd_path():
	return shutil.which("sshd") or ("/usr/sbin/sshd" if os.path.exists("/usr/sbin/sshd") else None)


@unittest.skipUnless(
	_sshd_path() and shutil.which("ssh") and shutil.which("ssh-keyscan") and shutil.which("git"),
	"OpenSSH server/client and git are required",
)
class TestGitOverSSH(unittest.TestCase):
	"""Starts sshd on 127.0.0.1 with a bare repository and talks to it through GitClient."""

	@classmethod
	def setUpClass(cls):
		cls.tmp = Path(tempfile.mkdtemp(prefix="thinknxg-sshd-"))
		os.chmod(cls.tmp, 0o755)
		cls.port = _free_port()
		host_key = cls.tmp / "host_ed25519"
		subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(host_key)], check=True)
		cls.private_key, public_key = generate_deploy_key("ci")
		(cls.tmp / "authorized_keys").write_text(public_key + "\n")
		os.chmod(cls.tmp / "authorized_keys", 0o600)
		config = cls.tmp / "sshd_config"
		config.write_text(
			"\n".join(
				[
					f"Port {cls.port}",
					"ListenAddress 127.0.0.1",
					f"HostKey {host_key}",
					f"AuthorizedKeysFile {cls.tmp / 'authorized_keys'}",
					f"PidFile {cls.tmp / 'sshd.pid'}",
					"PasswordAuthentication no",
					"KbdInteractiveAuthentication no",
					"PubkeyAuthentication yes",
					"PermitRootLogin prohibit-password",
					"StrictModes no",
					"UsePAM no",
					"",
				]
			)
		)
		os.makedirs("/run/sshd", exist_ok=True)
		cls.sshd = subprocess.Popen(
			[_sshd_path(), "-D", "-e", "-f", str(config)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
		)
		for _ in range(50):
			try:
				socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
				break
			except OSError:
				time.sleep(0.1)
		else:
			cls.tearDownClass()
			raise unittest.SkipTest("sshd did not start")

		# Bare repository containing a minimal Frappe app.
		work = cls.tmp / "work"
		(work / "acme_app").mkdir(parents=True)
		(work / "acme_app" / "__init__.py").write_text('__version__ = "2.1.0"\n')
		(work / "acme_app" / "modules.txt").write_text("Acme App\n")
		(work / "acme_app" / "hooks.py").write_text('app_title = "Acme App"\nrequired_apps = ["erpnext"]\n')
		(work / "pyproject.toml").write_text(
			'[project]\nname = "acme_app"\n[tool.bench.frappe-dependencies]\nfrappe = ">=16.0.0,<17.0.0"\n'
		)
		env = {
			**os.environ,
			"GIT_AUTHOR_NAME": "t",
			"GIT_AUTHOR_EMAIL": "t@e",
			"GIT_COMMITTER_NAME": "t",
			"GIT_COMMITTER_EMAIL": "t@e",
		}
		subprocess.run(["git", "init", "-q", "-b", "version-16", str(work)], check=True)
		subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
		subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "init"], check=True, env=env)
		subprocess.run(["git", "-C", str(work), "tag", "v2.1.0"], check=True)
		cls.bare = cls.tmp / "srv" / "acme" / "acme_app.git"
		subprocess.run(["git", "clone", "-q", "--bare", str(work), str(cls.bare)], check=True)
		cls.repo = parse_repo_url(
			f"ssh://{getpass.getuser()}@127.0.0.1:{cls.port}{cls.bare}", allow_private_hosts=True
		)
		cls.known_hosts = scan_host_keys("127.0.0.1", cls.port)

	@classmethod
	def tearDownClass(cls):
		if getattr(cls, "sshd", None):
			cls.sshd.terminate()
			cls.sshd.wait(timeout=5)
		shutil.rmtree(cls.tmp, ignore_errors=True)

	def creds(self, **overrides):
		values = {"ssh_private_key": self.private_key, "known_hosts": self.known_hosts}
		values.update(overrides)
		return Credentials(**values)

	def test_keyscan_pins_port_specific_host(self):
		self.assertTrue(self.known_hosts.startswith(f"[127.0.0.1]:{self.port} "))

	def test_ls_remote_and_metadata_with_deploy_key(self):
		client = GitClient(timeout=30)
		refs = client.ls_remote(self.repo, self.creds())
		self.assertIn("version-16", refs.branches)
		self.assertIn("v2.1.0", refs.tags)
		meta = client.fetch_metadata(self.repo, "version-16", self.creds())
		self.assertTrue(meta.is_frappe_app)
		self.assertEqual((meta.package, meta.version, meta.required_apps), ("acme_app", "2.1.0", ["erpnext"]))
		self.assertEqual(meta.frappe_spec, ">=16.0.0,<17.0.0")

	def test_wrong_key_is_rejected(self):
		other_key, _ = generate_deploy_key()
		with self.assertRaisesRegex(GitOperationError, "deploy key was rejected") as ctx:
			GitClient(timeout=30).ls_remote(self.repo, self.creds(ssh_private_key=other_key))
		self.assertNotIn("PRIVATE KEY", str(ctx.exception))

	def test_changed_host_key_is_rejected(self):
		fake = f"[127.0.0.1]:{self.port} " + " ".join(
			"x ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl".split()[1:]
		)
		with self.assertRaisesRegex(GitOperationError, "does not match the pinned key"):
			GitClient(timeout=30).ls_remote(self.repo, self.creds(known_hosts=fake + "\n"))

	def test_missing_host_key_or_key_refused_before_connecting(self):
		with self.assertRaisesRegex(GitOperationError, "host key"):
			GitClient().ls_remote(self.repo, self.creds(known_hosts=None))
		with self.assertRaisesRegex(GitOperationError, "deploy key is required"):
			GitClient().ls_remote(self.repo, None)

	def test_image_build_ssh_setup_clones_through_per_source_aliases(self):
		"""Mirrors the Containerfile: ssh_setup.py writes the aliases, git clones
		with GIT_SSH_COMMAND="ssh -F <config>", and the manifest maps the alias
		back to the real repository URL."""
		bundle = SSHBundle()
		good_url = bundle.add("Acme App", self.repo, self.creds())
		other_key, _ = generate_deploy_key()
		bad_url = bundle.add("Acme App", self.repo, self.creds(ssh_private_key=other_key))
		self.assertEqual(good_url, f"ssh://{getpass.getuser()}@thinknxg-acme-app/{self.repo.path}.git")
		self.assertIn("thinknxg-acme-app-2", bad_url)
		self.assertEqual(len(bundle.secrets()), 2)

		work = Path(tempfile.mkdtemp(prefix="thinknxg-build-", dir=self.tmp))
		bundle_file = work / "ssh_bundle.json"
		bundle_file.write_text(bundle.dumps())
		ssh_dir = work / "ssh"
		config = subprocess.run(
			["python3", str(FILES / "ssh_setup.py"), str(bundle_file), str(ssh_dir)],
			check=True,
			capture_output=True,
			text=True,
		).stdout.strip()
		self.assertEqual(config, str(ssh_dir / "config"))
		self.assertEqual(os.stat(ssh_dir / "thinknxg-acme-app.key").st_mode & 0o777, 0o600)
		self.assertEqual(os.stat(ssh_dir).st_mode & 0o777, 0o700)

		env = {**os.environ, "GIT_SSH_COMMAND": f"ssh -F {config}", "GIT_TERMINAL_PROMPT": "0"}
		subprocess.run(
			["git", "clone", "-q", "-b", "version-16", good_url, str(work / "app")], check=True, env=env
		)
		self.assertTrue((work / "app" / "acme_app" / "hooks.py").exists())

		# Each alias uses only its own key: the second one must be refused.
		failed = subprocess.run(["git", "ls-remote", bad_url], env=env, capture_output=True, text=True)
		self.assertNotEqual(failed.returncode, 0)
		self.assertIn("Permission denied", failed.stderr)

		manifest = runpy.run_path(str(FILES / "stack_manifest.py"))
		aliases = manifest["alias_map"](str(bundle_file))
		self.assertEqual(manifest["display_url"](good_url, aliases), self.repo.url)
		self.assertEqual(manifest["alias_map"](str(work / "missing.json")), {})

	def test_ssh_setup_without_bundle_is_a_no_op(self):
		work = Path(tempfile.mkdtemp(prefix="thinknxg-build-", dir=self.tmp))
		(work / "empty.json").write_text("{}")
		out = subprocess.run(
			["python3", str(FILES / "ssh_setup.py"), str(work / "empty.json"), str(work / "ssh")],
			check=True,
			capture_output=True,
			text=True,
		).stdout
		self.assertEqual(out.strip(), "")
		self.assertFalse((work / "ssh").exists())

	def test_bundle_rejects_incomplete_ssh_sources(self):
		with self.assertRaises(RepoValidationError):
			SSHBundle().add("x", self.repo, self.creds(known_hosts=None))
		with self.assertRaises(RepoValidationError):
			SSHBundle().add("x", parse_repo_url("https://github.com/a/b", resolve=False), self.creds())


if __name__ == "__main__":
	unittest.main()
