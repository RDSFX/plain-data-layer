import unittest
from main import extract_job_attrs


class TestExtractJobAttrs(unittest.TestCase):
    def test_rules_and_prefer_guard(self):
        a = extract_job_attrs("本科及以上学历，硕士优先；3-5年后端开发经验", salary_raw="25-35K")
        self.assertEqual(a["edu_bucket"], "本科")
        self.assertEqual(a["exp_bucket"], "3-5年")
        self.assertEqual(a["sal_bucket"], "20-35K")
        b = extract_job_attrs("硕士优先，不限工作经验", category="实习")
        self.assertEqual(b["edu_bucket"], "未注明")
        self.assertEqual(b["exp_bucket"], "在校 / 应届 / 实习")
