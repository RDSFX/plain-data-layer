import unittest, tempfile
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import run_batch


class TestRunBatch(unittest.TestCase):
    def test_run_batch(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            res = run_batch(pkg, {"base_url_override": srv.base_url, "reset_mock_server": True}, f"{tmp}/out")
            self.assertEqual(res["exit_code"], 0)
