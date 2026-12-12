"""Exercise the installed protocol via stdin/stdout without accessing personal logs."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


class BatonHandoff(unittest.TestCase):
    def test_missing_conversation_and_unavailable_transcript(self):
        with tempfile.TemporaryDirectory() as home:
            def read_error():
                request = dict(protocolVersion=1, operation="read_messages", params=dict(id="chat-1"))
                out = subprocess.check_output(json.loads(Path(__file__).with_name("manifest.json").read_text())["command"],
                                              cwd=Path(__file__).parent, env=dict(os.environ, HOME=home),
                                              input=json.dumps(request), text=True)
                return json.loads(out)["error"]

            self.assertEqual(read_error(), "not_found")
            folder = Path(home) / ".local/state/fhs/freehand/sessions/chat-1"
            folder.mkdir(parents=True)
            (folder / "session.json").write_text(json.dumps(dict(id="chat-1", cwd=home)))
            self.assertEqual(read_error(), "unavailable")

    def test_history_exposes_authored_turns_and_marks_loss(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / ".local/state/fhs/freehand/sessions/chat-1"
            folder.mkdir(parents=True)
            (folder / "session.json").write_text(json.dumps(dict(id="chat-1", cwd=home)))

            def read(items):
                (folder / "transcript.json").write_text(json.dumps(dict(items=items)))
                request = dict(protocolVersion=1, operation="read_messages", params=dict(id="chat-1"))
                out = subprocess.check_output(json.loads(Path(__file__).with_name("manifest.json").read_text())["command"],
                                              cwd=Path(__file__).parent, env=dict(os.environ, HOME=home),
                                              input=json.dumps(request), text=True)
                response = json.loads(out)
                return response.get("result", response.get("error"))

            def turn(role, text):
                kind = "output_text" if role == "assistant" else "input_text"
                return dict(type="message", role=role, content=[dict(type=kind, text=text)])

            rows = [turn("user", "<context>\n<environment>\nprivate\n</environment>\n</context>\n\nrequest"),
                    turn("developer", "internal"), turn("assistant", "progress"),
                    dict(type="function_call"), dict(type="function_call_output"), turn("assistant", "answer")]
            first = read(rows)
            self.assertEqual(first["messages"], [dict(role="user", text="request"),
                                                 dict(role="assistant", text="answer")])
            self.assertEqual(first["completeness"], "full")
            self.assertEqual(read(rows)["revision"], first["revision"])
            compact = turn("user", "The conversation history before this point was compacted into the following summary: hidden")
            snapshot = read([compact, *rows])
            self.assertEqual(snapshot["completeness"], "partial")
            self.assertEqual(snapshot["messages"], first["messages"])
            self.assertEqual(read(rows + [turn("developer", "instruction"), dict(type="function_call")])["messages"],
                             first["messages"])
            rows[0]["content"].append(dict(type="input_image", image_url="hidden"))
            changed = read(rows)
            self.assertNotEqual(changed["revision"], first["revision"])
            self.assertEqual(changed["completeness"], "partial")
            self.assertEqual(read([dict(role="user", content="chat")]), "unsupported")


if __name__ == "__main__":
    unittest.main()
