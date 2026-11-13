import json
import unittest

from app.core.sse import encode_event


class StreamProtocolTests(unittest.TestCase):
    def test_round_trip_tokens(self):
        for token in [" ", "\n\n", "Hello\n世界", '"quoted"', "data: [DONE]"]:
            event = {"type": "token", "content": token}
            frame = encode_event(event)
            self.assertEqual(frame.count("\n\n"), 1)
            self.assertEqual(json.loads(frame[6:].strip()), event)

    def test_source_metadata(self):
        event = {"type": "sources", "citations": [{"content_preview": "original\npassage", "page_number": 12}]}
        self.assertEqual(json.loads(encode_event(event)[6:]), event)


if __name__ == "__main__":
    unittest.main()
