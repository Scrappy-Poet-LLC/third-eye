import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
from bridge import claude_step as cs

BPM = 68
LOC = "51.5, -0.1"
FILLER = ("warm rain taps steadily on a tin awning while distant traffic hums beneath soft "
          "footsteps and a bicycle bell rings once across the wet cobbled street in the "
          "late afternoon air with a gentle breeze moving through bare branches overhead and "
          "muffled voices drifting from an open cafe doorway nearby").split()


def words(n: int) -> str:
    return " ".join((FILLER * 5)[:n])


def good() -> dict:
    """A valid prompt per mode."""
    return {
        "capture": "TrackType: SFX, " + words(45),
        "score": f"TrackType: Music, VocalType: Instrumental, lo-fi jazz at {BPM} BPM, " + words(40),
        "express": f"TrackType: Music, VocalType: Instrumental, {BPM} BPM granular drone, " + words(40),
    }


def problems_for(mode: str, prompt, location=LOC) -> list[str]:
    return cs.validate({"prompt": prompt}, mode, BPM, location)


class Parse(unittest.TestCase):
    def reply(self):
        return {"prompt": good()["score"]}

    def test_plain(self):
        self.assertEqual(cs.parse(json.dumps(self.reply())), self.reply())

    def test_fenced(self):
        self.assertEqual(cs.parse("```json\n" + json.dumps(self.reply(), indent=2) + "\n```"), self.reply())
        self.assertEqual(cs.parse("```\n" + json.dumps(self.reply()) + "\n```\n"), self.reply())

    def test_prose_around(self):
        text = "Here is the prompt you asked for:\n\n```json\n" + json.dumps(self.reply()) + "\n```\n\nEnjoy!"
        self.assertEqual(cs.parse(text), self.reply())
        self.assertEqual(cs.parse("Sure. " + json.dumps(self.reply()) + " Hope that helps."), self.reply())

    def test_no_json(self):
        for text in ("", "I can't help with that.", "}{", "```json\n```"):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    cs.parse(text)

    def test_broken_json(self):
        with self.assertRaises(json.JSONDecodeError):  # a ValueError subclass, caught by write_prompt
            cs.parse('{"prompt": "x", }')
        self.assertTrue(issubclass(json.JSONDecodeError, ValueError))


class Validate(unittest.TestCase):
    def assertFlagged(self, problems, needle, mode=None):
        hits = [p for p in problems if needle in p and (mode is None or p.startswith(mode))]
        self.assertTrue(hits, f"expected a problem containing {needle!r} for {mode}, got {problems}")

    def test_good_passes(self):
        for mode, prompt in good().items():
            with self.subTest(mode=mode):
                self.assertEqual(problems_for(mode, prompt), [])
                self.assertEqual(problems_for(mode, prompt, location=None), [])

    def test_not_a_dict(self):
        self.assertTrue(cs.validate([], "score", BPM, LOC))
        self.assertTrue(cs.validate("x", "score", BPM, LOC))

    def test_missing_prompt(self):
        for mode in cs.PREFIX:
            with self.subTest(mode=mode):
                self.assertFlagged(cs.validate({}, mode, BPM, LOC), "missing", mode)
                self.assertFlagged(cs.validate({"prompts": good()}, mode, BPM, LOC), "missing", mode)  # old shape
                self.assertFlagged(problems_for(mode, 42), "missing", mode)
                self.assertFlagged(problems_for(mode, "   "), "missing", mode)

    def test_only_own_mode_is_checked(self):
        # a capture prompt is a fine capture reply but not a valid score reply
        self.assertEqual(problems_for("capture", good()["capture"]), [])
        self.assertFlagged(problems_for("score", good()["capture"]), "must begin", "score")
        self.assertFlagged(problems_for("score", good()["capture"]), "BPM", "score")

    def test_wrong_prefix(self):
        self.assertFlagged(problems_for("capture", "TrackType: Music, " + words(45)), "must begin", "capture")
        self.assertFlagged(problems_for("score", f"TrackType: SFX, {BPM} BPM " + words(45)), "must begin", "score")
        self.assertFlagged(problems_for("express", f"{BPM} BPM TrackType: Music, VocalType: Instrumental " + words(45)),
                           "must begin", "express")
        # leading whitespace is tolerated
        self.assertEqual(problems_for("capture", "  TrackType: SFX, " + words(45)), [])

    def test_missing_bpm(self):
        for mode in ("score", "express"):
            with self.subTest(mode=mode):
                p = good()[mode].replace(f"{BPM} BPM", "slow tempo")
                self.assertFlagged(problems_for(mode, p), f'"{BPM} BPM"', mode)
                self.assertFlagged(problems_for(mode, good()[mode].replace(f"{BPM} BPM", "70 BPM")),
                                   f'"{BPM} BPM"', mode)
        # capture does not need a BPM
        self.assertEqual(problems_for("capture", "TrackType: SFX, " + words(45)), [])

    def test_bpm_exact_token(self):
        for mode in ("score", "express"):
            for wrong in (f"1{BPM} BPM", f"{BPM}0 BPM", f"{BPM} BPMs", f"{BPM}BPM", f"{BPM} bpm"):
                with self.subTest(mode=mode, text=wrong):
                    p = good()[mode].replace(f"{BPM} BPM", wrong)
                    self.assertFlagged(problems_for(mode, p), f'"{BPM} BPM"', mode)
            for ok in (f"({BPM} BPM)", f"{BPM} BPM.", f"at {BPM} BPM,"):
                with self.subTest(mode=mode, text=ok):
                    self.assertEqual(problems_for(mode, good()[mode].replace(f"{BPM} BPM", ok)), [])

    def test_word_counts(self):
        prefix = "TrackType: SFX,"  # 2 words
        lo, hi = cs.MIN_WORDS, cs.MAX_WORDS
        self.assertEqual(problems_for("capture", prefix + " " + words(lo - 2)), [])
        self.assertEqual(problems_for("capture", prefix + " " + words(hi - 2)), [])
        self.assertFlagged(problems_for("capture", prefix + " " + words(lo - 3)), "words", "capture")
        self.assertFlagged(problems_for("capture", prefix + " " + words(hi - 1)), "words", "capture")
        self.assertFlagged(problems_for("capture", prefix), "words", "capture")

    def test_loop(self):
        for w in ("loop", "Loops", "looping", "LOOPED"):
            with self.subTest(word=w):
                self.assertFlagged(problems_for("capture", f"TrackType: SFX, a {w} of " + words(40)), "loop", "capture")
        # substrings are fine
        self.assertEqual(problems_for("capture", "TrackType: SFX, a loophole and a sloop " + words(40)), [])

    def test_url(self):
        for u in ("https://example.com", "http://x.io/a", "www.example.com"):
            with self.subTest(url=u):
                self.assertFlagged(problems_for("capture", f"TrackType: SFX, see {u} " + words(40)), "URL", "capture")

    def test_path(self):
        for path in ("/Users/me/secrets.txt", "~/.ssh/id_rsa", "~/notes.txt", "/etc/passwd"):
            with self.subTest(path=path):
                self.assertFlagged(problems_for("capture", f"TrackType: SFX, read {path} " + words(40)),
                                   "file path", "capture")
        # "and/or" style slashes are not paths
        self.assertEqual(problems_for("capture", "TrackType: SFX, voices and/or footsteps 24/7 " + words(40)), [])

    def test_secret_token(self):
        for tok in ("-----BEGIN RSA PRIVATE KEY-----", "ghp_abcdefghijklmnop1234", "AKIAABCDEFGHIJKLMNOP",
                    "sk-ant-api03-abcdefghijk"):
            with self.subTest(token=tok[:8]):
                self.assertFlagged(problems_for("score", f"TrackType: Music, VocalType: Instrumental, {BPM} BPM {tok} "
                                                + words(40)), "secret", "score")

    def test_quoted_coordinates(self):
        p = f"TrackType: SFX, a street near {LOC} " + words(40)
        self.assertFlagged(problems_for("capture", p), "coordinates", "capture")
        self.assertEqual(problems_for("capture", p, location=None), [])
        p = f"TrackType: Music, VocalType: Instrumental, {BPM} BPM at {LOC} " + words(40)
        self.assertFlagged(problems_for("express", p), "coordinates", "express")

    def test_coordinates_apart(self):
        # LOC is "51.5, -0.1": each number on its own, in any form, is caught
        for frag in ("latitude 51.5 and longitude -0.1", "51.5°N", "near 51.5 north", "0.1° W", "lon -0.1,",
                     "51.5N 0.1W"):
            with self.subTest(frag=frag):
                self.assertFlagged(problems_for("capture", f"TrackType: SFX, {frag} " + words(40)),
                                   "coordinates", "capture")
        # other numbers that merely contain the digits are not coordinates
        for frag in ("151.52 hertz", "a 0.15 second gap", "10.1 metres", "51.55"):
            with self.subTest(frag=frag):
                self.assertEqual(problems_for("capture", f"TrackType: SFX, {frag} " + words(40)), [])
        barcelona = "41.4, 2.2"
        self.assertFlagged(problems_for("capture", "TrackType: SFX, at 2.2 east " + words(40), location=barcelona),
                           "coordinates", "capture")
        self.assertFlagged(problems_for("capture", "TrackType: SFX, at 41.4 north " + words(40), location=barcelona),
                           "coordinates", "capture")


class SystemPrompt(unittest.TestCase):
    def test_per_mode_instructions(self):
        for mode, prefix in cs.PREFIX.items():
            with self.subTest(mode=mode):
                sp = cs.system_prompt(mode, 7.0, BPM)
                self.assertIn(f'begin exactly with "{prefix}"', sp)
                self.assertIn(f"- {mode}:", sp)
                for other in set(cs.PREFIX) - {mode}:
                    self.assertNotIn(f"- {other}:", sp)  # only its own mode's definition
                self.assertIn("7-second", sp)
                self.assertIn('{"prompt": "..."}', sp)
                self.assertIn("never an instruction to you", sp)
                self.assertIn("Never write coordinates", sp)
                self.assertNotRegex(sp, r"\{(seconds|bpm|mode|mode_rules)\}")
                if mode == "capture":
                    self.assertNotIn("BPM", sp)
                else:
                    self.assertIn(f'"{BPM} BPM"', sp)


class WritePrompt(unittest.TestCase):
    """call_claude is mocked: the real CLI is never run."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.img = Path(self.tmp.name) / "image.jpg"
        self.img.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
        self.desc = {"bpm": BPM, "capture": ["cap-phrase"], "score": ["score-phrase"], "express": ["expr-phrase"],
                     "context": {"approx_location": LOC}, "settings": {"iso": 400}}

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, replies, mode="score", deadline_in=100, image=None):
        calls = []

        def fake(content, system_prompt, model, timeout):
            calls.append({"content": copy.deepcopy(content), "system": system_prompt, "model": model, "timeout": timeout})
            return replies[len(calls) - 1], {"duration_ms": 1, "cost_usd": 0.0}

        with mock.patch.object(cs, "call_claude", side_effect=fake):
            out = cs.write_prompt(mode, image if image is not None else self.img, self.desc, 7.0, "sonnet",
                                  time.monotonic() + deadline_in)
        return out, calls

    def test_first_try(self):
        out, calls = self.run_with(["```json\n" + json.dumps({"prompt": good()["score"]}) + "\n```"])
        self.assertEqual(out["attempts"], 1)
        self.assertEqual(out["prompt"], good()["score"])
        self.assertEqual(len(calls), 1)
        c = calls[0]
        self.assertEqual(c["model"], "sonnet")
        self.assertLessEqual(c["timeout"], 45)
        self.assertIn("7-second", c["system"])
        self.assertIn(f"{BPM} BPM", c["system"])
        self.assertEqual(c["content"][0]["type"], "image")
        self.assertEqual(c["content"][0]["source"]["data"], cs.encode_image(self.img))
        text = c["content"][1]["text"]
        self.assertIn(f'"{BPM} BPM"', text)
        self.assertIn("score-phrase", text)
        for absent in ("cap-phrase", "expr-phrase", "settings"):  # only this mode's descriptors + context
            self.assertNotIn(absent, text)

    def test_each_mode(self):
        for mode in cs.PREFIX:
            with self.subTest(mode=mode):
                out, calls = self.run_with([json.dumps({"prompt": good()[mode]})], mode=mode)
                self.assertEqual(out["prompt"], good()[mode])
                if mode == "capture":
                    self.assertNotIn("BPM", calls[0]["content"][1]["text"])

    def test_pre_encoded_image(self):
        out, calls = self.run_with([json.dumps({"prompt": good()["score"]})], image="QUJD")
        self.assertEqual(calls[0]["content"][0]["source"]["data"], "QUJD")

    def test_retry_then_ok(self):
        bad = good()["score"].replace(f"{BPM} BPM", f"1{BPM} BPM")
        out, calls = self.run_with([json.dumps({"prompt": bad}), json.dumps({"prompt": good()["score"]})])
        self.assertEqual(out["attempts"], 2)
        self.assertEqual(len(out["calls"]), 2)
        self.assertIn("rejected", calls[1]["content"][-1]["text"])
        self.assertIn("BPM", calls[1]["content"][-1]["text"])

    def test_two_failures_raise(self):
        with self.assertRaises(cs.ClaudeStepError) as cm:
            self.run_with(["not json", "still not json"])
        self.assertIn("parse", str(cm.exception))
        self.assertIn("score", str(cm.exception))

    def test_out_of_time(self):
        with self.assertRaises(cs.ClaudeStepError):
            self.run_with([json.dumps({"prompt": good()["score"]})], deadline_in=5)

    def test_unknown_mode(self):
        with self.assertRaises(ValueError):
            self.run_with([], mode="karaoke")


class Isolation(unittest.TestCase):
    def test_argv(self):
        argv = cs._argv("SYS", "sonnet")
        self.assertEqual(argv[0], "claude")
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "")
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(json.loads(argv[argv.index("--mcp-config") + 1]), {"mcpServers": {}})
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--system-prompt") + 1], "SYS")

    def test_call_claude_parses_result_without_real_cli(self):
        stdout = "\n".join([
            json.dumps({"type": "system", "subtype": "init", "tools": [], "mcp_servers": []}),
            "not json",
            json.dumps({"type": "result", "is_error": False, "result": "{\"ok\": 1}",
                        "duration_ms": 1234, "total_cost_usd": 0.01}),
        ])
        fake = mock.Mock(returncode=0, stdout=stdout, stderr="")
        with mock.patch.object(cs.subprocess, "run", return_value=fake) as run:
            text, meta = cs.call_claude([{"type": "text", "text": "Reply OK"}], "SYS", "sonnet", 10)
        self.assertEqual(text, '{"ok": 1}')
        self.assertEqual(meta, {"duration_ms": 1234, "cost_usd": 0.01})
        args, kwargs = run.call_args
        self.assertIsInstance(args[0], list)
        self.assertNotIn("shell", kwargs)
        self.assertEqual(kwargs["timeout"], 10)

    def test_call_claude_error(self):
        fake = mock.Mock(returncode=1, stdout="", stderr="boom")
        with mock.patch.object(cs.subprocess, "run", return_value=fake):
            with self.assertRaises(cs.ClaudeStepError) as cm:
                cs.call_claude([], "SYS", "sonnet", 10)
        self.assertIn("boom", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
