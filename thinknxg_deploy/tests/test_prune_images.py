import datetime as dt
import importlib.util
import pathlib
import unittest

SRC = (
	pathlib.Path(__file__).parents[1] / "thinknxg_deploy" / "utils" / "ansible" / "files" / "prune_images.py"
)
spec = importlib.util.spec_from_file_location("prune_images", SRC)
pi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pi)

NOW = dt.datetime(2026, 12, 16)


def img(i, tags, days, size=100):
	return {"id": i, "tags": tags, "created": NOW - dt.timedelta(days=days), "size": size}


class TestSelect(unittest.TestCase):
	def test_rules(self):
		images = [
			img("a", ["x:old"], 30),
			img("b", ["x:used"], 30),
			img("c", ["x:keep"], 30),
			img("d", ["x:new"], 1),
			img("e", [], 30),
			img("f", ["<none>:<none>"], 30),
		]
		remove, skipped = pi.select_removable(images, {"b"}, ["x:keep"], NOW, 7)
		self.assertEqual([r["tags"] for r in remove], [["x:old"]])
		self.assertEqual(skipped, {"in_use": 1, "protected": 1, "recent": 1})

	def test_docker_io_is_normalised(self):
		images = [img("a", ["docker.io/library/redis:7"], 30)]
		remove, skipped = pi.select_removable(images, set(), ["redis:7"], NOW, 7)
		self.assertEqual(remove, [])
		self.assertEqual(skipped["protected"], 1)

	def test_image_with_a_protected_tag_is_kept_whole(self):
		images = [img("a", ["x:keep", "x:other"], 30)]
		remove, _ = pi.select_removable(images, set(), ["x:keep"], NOW, 7)
		self.assertEqual(remove, [])


if __name__ == "__main__":
	unittest.main()
