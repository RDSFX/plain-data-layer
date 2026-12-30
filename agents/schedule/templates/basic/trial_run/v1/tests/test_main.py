import unittest, tempfile
from plain_data_layer.testkit import FixtureMockServer, build_demo_jobs_package
from main import trial_run


class TestTrialRun(unittest.TestCase):
    def test_serial_trial(self):
        with FixtureMockServer() as srv, tempfile.TemporaryDirectory() as tmp:
            pkg = f"{tmp}/pkg"
            build_demo_jobs_package(pkg, base_url=srv.base_url)
            r = trial_run(pkg, {"base_url_override": srv.base_url, "details_parallelism": 1, "reset_mock_server": True}, f"{tmp}/out")
            self.assertEqual(r["exit_code"], 0)
            self.assertEqual(sorted(r["ids"]), ["J01", "J02", "J03"])
