import unittest

from mediatranscript.subtitles import format_segments, parse_subtitle


class SubtitleTests(unittest.TestCase):
    def test_parse_vtt_and_format_pages(self):
        segments = parse_subtitle("WEBVTT\n\n00:00:01.000 --> 00:00:03.500\n<c.white>Hello</c.white> &amp; world\n\n2\n00:00:04,000 --> 00:00:05,000\nSecond line\n")
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0].text, "Hello & world")
        self.assertEqual(format_segments(segments, "text"), "Hello & world\nSecond line")
        self.assertIn("00:00:01,000 --> 00:00:03,500", format_segments(segments[:1], "srt"))
        self.assertTrue(format_segments(segments[:1], "vtt").startswith("WEBVTT"))

    def test_json_format(self):
        segments = parse_subtitle("00:00:00.000 --> 00:00:01.000\nHi\n")
        self.assertEqual(format_segments(segments, "json")[0]["text"], "Hi")


if __name__ == "__main__":
    unittest.main()
