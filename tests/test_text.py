"""truncate_middle：超长文本保留头尾并说明省略了多少。"""
import unittest

from app.text import truncate_middle


class TruncateMiddleTest(unittest.TestCase):
    def test_short_text_is_unchanged(self):
        self.assertEqual(truncate_middle("abc", 10), "abc")

    def test_exact_limit_is_unchanged(self):
        text = "a" * 10
        self.assertEqual(truncate_middle(text, 10), text)

    def test_keeps_head_and_tail_and_reports_omitted(self):
        text = "A" * 100 + "B" * 100 + "C" * 100
        out = truncate_middle(text, 60)
        self.assertTrue(out.startswith("A" * 30), out)
        self.assertTrue(out.endswith("C" * 30), out)
        self.assertIn("省略 240 字符 / 共 300 字符", out)
        self.assertNotIn("B", out, "中间那段应该整段被省略")

    def test_limit_one_keeps_the_last_char(self):
        out = truncate_middle("ab", 1)
        self.assertIn("省略 1 字符", out)
        self.assertTrue(out.endswith("b"), out)

    def test_rejects_non_positive_limit(self):
        with self.assertRaises(ValueError):
            truncate_middle("abc", 0)


if __name__ == "__main__":
    unittest.main()
