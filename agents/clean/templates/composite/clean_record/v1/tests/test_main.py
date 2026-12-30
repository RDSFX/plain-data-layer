import unittest, tempfile
from plain_data_layer.runner import run
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import clean_batch


class TestCleanRecord(unittest.TestCase):
    def test_clean_batch(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            r = run(pkg, {"base_url_override": srv.base_url, "reset_mock_server": True}, f"{tmp}/out")
            c = clean_batch(pkg, r["batch_dir"])
            self.assertEqual(c["clean_count"], 3)
