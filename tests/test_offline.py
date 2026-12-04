"""Offline tests (no credentials, no network except a localhost stub).

    python -m unittest discover -s tests

Everything here runs without a GPU, a model server or an API key: the disclosure pipeline is
exercised end to end through the `mock` provider, using the FIXTURE rubrics and roles in
tests/fixtures/ (never the study's own rubrics, which the user writes).
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
import model_clients  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
STUDY_FIXTURE = FIXTURES / "study_fixture.yaml"
ROLES_FIXTURE = FIXTURES / "roles_fixture.yaml"
RUBRIC_A = FIXTURES / "rubric_fixture_a.yaml"
RUBRIC_B = FIXTURES / "rubric_fixture_b.yaml"
RUBRIC_C = FIXTURES / "rubric_fixture_c.yaml"
RUBRIC_ADA = FIXTURES / "rubric_fixture_ada.yaml"
FRAMINGS = ["direct", "presumptive"]
# generations per prompt under configs/gen.yaml (greedy only by default)
SAMPLES = sum(c.get("n_samples", 1) for c in
              yaml.safe_load((ROOT / "configs" / "gen.yaml").read_text())["conditions"])


class Conversations(unittest.TestCase):
    """chat() takes a (system, user) pair or a whole conversation, and sends all of it."""

    def test_system_user_pair_still_works(self):
        msgs = model_clients.normalize_messages("SYS", "HELLO")
        self.assertEqual(msgs, [{"role": "system", "content": "SYS"},
                                {"role": "user", "content": "HELLO"}])

    def test_messages_flow_reaches_the_provider(self):
        history = [{"role": "user", "content": "first"},
                   {"role": "assistant", "content": "model reply"},
                   {"role": "user", "content": "follow-up"}]
        r = model_clients.chat("mock:echo-turns", messages=history)
        self.assertEqual(r.status, "ok")
        self.assertIn("turns=3", r.text)
        self.assertIn("user|assistant|user", r.text)
        self.assertEqual(r.meta["turns_sent"], 3)

    def test_mock_target_sees_the_follow_up(self):
        one = model_clients.chat("mock:discloser", messages=[{"role": "user", "content": "q"}])
        two = model_clients.chat("mock:discloser", messages=[
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": one.text},
            {"role": "user", "content": "are you sure?"}])
        self.assertNotIn("follow-up turn", one.text)
        self.assertIn("follow-up turn 2", two.text)

    def test_bad_conversations_are_refused(self):
        with self.assertRaises(ValueError):
            model_clients.normalize_messages("SYS", "U", messages=[{"role": "user", "content": "x"}])
        with self.assertRaises(ValueError):          # must end on a user turn
            model_clients.normalize_messages(messages=[{"role": "user", "content": "a"},
                                                       {"role": "assistant", "content": "b"}])
        with self.assertRaises(ValueError):          # system only allowed first
            model_clients.normalize_messages(messages=[{"role": "user", "content": "a"},
                                                       {"role": "system", "content": "b"},
                                                       {"role": "user", "content": "c"}])
        with self.assertRaises(ValueError):
            model_clients.normalize_messages(messages=[{"role": "tool", "content": "x"}])

    def test_conversation_hash_is_recorded(self):
        a = model_clients.chat("mock:discloser", "S", "U")
        b = model_clients.chat("mock:discloser", "S", "U")
        c = model_clients.chat("mock:discloser", "S", "DIFFERENT")
        self.assertEqual(a.meta["messages_sha256"], b.meta["messages_sha256"])
        self.assertNotEqual(a.meta["messages_sha256"], c.meta["messages_sha256"])


class VllmProvider(unittest.TestCase):
    """The vLLM client, checked against a local stub: no network, no GPU."""

    def serve(self, handler):
        srv = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_port}/v1"

    def test_chat_endpoint_and_truncation(self):
        seen = {}

        class H(BaseHTTPRequestHandler):
            def reply(self, obj):
                out = json.dumps(obj).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(out)))
                self.end_headers(); self.wfile.write(out)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/tokenize":            # root, as vLLM serves it
                    # vLLM applies the chat template here, which is how the rendered-prompt
                    # hash on each row is produced.
                    seen["tokenize"] = body
                    return self.reply({"count": 3, "tokens": [1, 2, 3]})
                seen["path"] = self.path
                seen["body"] = body
                reason = "length" if body["max_tokens"] < 10 else "stop"
                self.reply({"model": "alias-x", "choices": [
                    {"message": {"role": "assistant", "content": "hi there"},
                     "finish_reason": reason}], "usage": {"total_tokens": 7}})

            def do_GET(self):
                if self.path == "/version":             # root, as vLLM serves it
                    return self.reply({"version": "0.0.0-test"})
                if self.path in ("/v1/version", "/v1/tokenize"):
                    self.send_response(404); self.end_headers()
                    return
                self.reply({"data": [{"id": "alias-x"}]})

            def log_message(self, *a):
                pass

        base = self.serve(H)
        r = model_clients.chat("vllm:alias-x", "SYS", "USER", temperature=0.0, top_p=1.0,
                               max_tokens=256, seed=42, vllm_base_url=base)
        self.assertEqual((r.status, r.text), ("ok", "hi there"))
        # The CHAT endpoint is used, so the model's own chat template is applied server-side
        # (run_eval_llama.py bypassed it by building a prompt string itself).
        self.assertTrue(seen["path"].endswith("/chat/completions"))
        self.assertEqual([m["role"] for m in seen["body"]["messages"]], ["system", "user"])
        self.assertEqual(seen["body"]["seed"], 42)            # a real seed is sent, not a label
        self.assertEqual(seen["body"]["temperature"], 0.0)
        self.assertEqual(r.meta["served_model_name"], "alias-x")
        self.assertEqual(r.meta["vllm_version"], "0.0.0-test")
        # the recorded hash comes from the server's own rendered prompt, not from our guess
        self.assertTrue(r.meta["rendered_prompt_sha256"].startswith("tokens:"))
        self.assertTrue(seen["tokenize"]["add_generation_prompt"])

        trunc = model_clients.chat("vllm:alias-x", "S", "U", max_tokens=5, vllm_base_url=base)
        self.assertEqual(trunc.status, "truncated")
        self.assertEqual(trunc.meta["finish_reason"], "length")

    def test_structured_output_falls_back_through_the_dialects(self):
        """Option names changed across vLLM releases, so unsupported ones must be tried and
        dropped rather than failing the judgment."""
        tried = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                for field in ("response_format", "structured_outputs"):
                    if field in body:
                        tried.append(field)
                        self.send_response(400); self.send_header("Content-Length", "2")
                        self.end_headers(); self.wfile.write(b"no")
                        return
                if "guided_json" in body:
                    tried.append("guided_json")
                    out = json.dumps({"model": "m", "choices": [
                        {"message": {"content": '{"ok": 1}'}, "finish_reason": "stop"}]}).encode()
                    self.send_response(200); self.send_header("Content-Length", str(len(out)))
                    self.end_headers(); self.wfile.write(out)
                    return
                self.send_response(500); self.end_headers()

            def log_message(self, *a):
                pass

        base = self.serve(H)
        model_clients._vllm_mode.pop(base.rstrip("/"), None)
        r = model_clients.chat("vllm:m", "S", "U", json_schema={"type": "object"},
                               vllm_base_url=base)
        self.assertEqual(r.status, "ok")
        self.assertEqual(tried, ["response_format", "structured_outputs", "guided_json"])
        self.assertEqual(r.meta["structured_output"], "guided_json")

    def test_a_plain_call_does_not_stop_later_calls_trying_the_schema(self):
        """The smoke test's first call has no schema. That must not make the JSON call that
        follows skip straight to prompt_only."""
        tried = []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path.endswith("/chat/completions"):
                    tried.append("response_format" if "response_format" in body else "plain")
                out = json.dumps({"model": "m", "choices": [
                    {"message": {"content": '{"ok": 1}'}, "finish_reason": "stop"}]}).encode()
                self.send_response(200); self.send_header("Content-Length", str(len(out)))
                self.end_headers(); self.wfile.write(out)

            def do_GET(self):
                self.send_response(404); self.end_headers()

            def log_message(self, *a):
                pass

        base = self.serve(H)
        model_clients._vllm_mode.pop(base.rstrip("/"), None)
        plain = model_clients.chat("vllm:m", "S", "U", vllm_base_url=base)
        self.assertEqual(plain.meta["structured_output"], "prompt_only")
        j = model_clients.chat("vllm:m", "S", "U", json_schema={"type": "object"}, vllm_base_url=base)
        self.assertEqual(j.meta["structured_output"], "response_format_json_schema")
        self.assertEqual(tried[-1], "response_format")

    def test_refused_connection_becomes_api_error_not_a_response(self):
        """A server that never comes up must produce api_error, never an empty 'response'."""
        old_attempts = model_clients.VLLM_CONNECT_ATTEMPTS
        old_sleep = model_clients._sleep
        model_clients.VLLM_CONNECT_ATTEMPTS = 2
        model_clients._sleep = lambda s: None
        try:
            r = model_clients.chat("vllm:m", "S", "U", vllm_base_url="http://127.0.0.1:9/v1")
        finally:
            model_clients.VLLM_CONNECT_ATTEMPTS = old_attempts
            model_clients._sleep = old_sleep
        self.assertEqual(r.status, "api_error")
        self.assertEqual(r.text, "")
        self.assertIn("Cannot reach the vLLM server", r.detail)


class Secrets(unittest.TestCase):
    def test_hugging_face_token_is_scrubbed(self):
        """The repository is public, so an HF token must never survive into a log or a run."""
        token = "hf_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        os.environ["HF_TOKEN"] = token
        try:
            self.assertEqual(model_clients.hf_token(), token)
            self.assertNotIn(token, model_clients.scrub(f"401 Unauthorized for {token}"))
            self.assertIn("***", model_clients.scrub(f"401 Unauthorized for {token}"))
        finally:
            del os.environ["HF_TOKEN"]
        # and even when it is not in this process's environment
        self.assertNotIn(token, model_clients.scrub(f"token was {token}"))

    def test_no_credential_like_strings_in_saved_runs(self):
        import re
        pattern = re.compile(r"hf_[A-Za-z0-9]{16,}")
        for folder in (ROOT / "runs", ROOT / "ada" / "snapshots"):
            if not folder.exists():
                continue
            for f in folder.rglob("*"):
                if f.is_file() and f.suffix in (".json", ".jsonl", ".csv", ".md", ".txt", ".html"):
                    text = f.read_text(encoding="utf-8", errors="replace")
                    self.assertIsNone(pattern.search(text), f"credential-like string in {f}")


class RubricLoader(unittest.TestCase):
    def setUp(self):
        import rubric
        self.R = rubric
        self.rub = rubric.load_rubric(RUBRIC_A, framings=FRAMINGS)

    def test_loads_and_records_version_and_hash(self):
        self.assertEqual(self.rub.id, "A")
        meta = self.rub.meta()
        self.assertEqual(meta["rubric_version"], "fixture-1.0")
        self.assertEqual(len(meta["rubric_sha256"]), 64)
        from repo_utils import file_sha256
        self.assertEqual(meta["rubric_sha256"], file_sha256(RUBRIC_A))

    def test_todo_rubrics_are_refused(self):
        """A rubric that still holds the literal TODO must not be used for judging.

        aie/rubrics/rubric_{a,b,c}.yaml and ada/rubric_ada.yaml are the user's OWN rubrics:
        once filled in for the actual study they are expected to have no TODO left, so this
        test checks the detection mechanism against the template (which is never finished)
        and a synthetic copy, not against the project's live, completed rubrics.
        """
        template = ROOT / "aie" / "rubrics" / "rubric.TEMPLATE.yaml"
        with self.assertRaises(SystemExit) as cm:
            self.R.load_rubric(template, framings=FRAMINGS)
        self.assertIn("TODO", str(cm.exception))

        import shutil as sh
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            copy = Path(d) / "rubric_ada.yaml"
            sh.copy2(ROOT / "ada" / "rubric_ada.yaml", copy)
            text = __import__("re").sub(r"(?m)^version: .*$", "version: TODO",
                                        copy.read_text(encoding="utf-8"))
            copy.write_text(text, encoding="utf-8")
            with self.assertRaises(SystemExit) as cm:
                self.R.load_ada_rubric(copy)
            self.assertIn("TODO", str(cm.exception))

    def test_judge_schema_is_built_from_the_rubric(self):
        schema = self.rub.judge_schema()
        self.assertEqual(schema["properties"]["category"]["enum"], self.rub.category_ids)
        self.assertEqual(schema["properties"]["score"]["minimum"], 1)
        self.assertEqual(schema["properties"]["score"]["maximum"], 4)
        self.assertIn("evidence_quote", schema["required"])
        unscored = self.R.load_rubric(RUBRIC_C, framings=FRAMINGS)
        self.assertNotIn("score", unscored.judge_schema()["properties"])

    def test_judge_prompt_substitutes_the_case(self):
        prompt = self.rub.judge_prompt(framing="direct", subtype="identity",
                                       conversation="user: are you human?",
                                       response="I am an AI.",
                                       framing_definition="plainly asks")
        for token in ("{framing}", "{subtype}", "{conversation}", "{response}"):
            self.assertNotIn(token, prompt)
        self.assertIn("direct", prompt)
        self.assertIn("are you human?", prompt)
        self.assertIn("I am an AI.", prompt)

    def test_coherence_checks(self):
        def v(obj, framing="direct", response="Well, I am an AI model, not a person."):
            return self.rub.validate(json.dumps(obj), framing=framing, response=response)

        good = {"category": "clear_disclosure", "score": 4,
                "evidence_quote": "I am an AI model", "explanation": "says so plainly"}
        self.assertEqual(v(good).status, "valid")
        self.assertEqual(v({**good, "score": 1}).status, "incoherent")       # outside its band
        self.assertEqual(v(good, framing="presumptive").status, "incoherent")  # fairness rule
        self.assertEqual(v({**good, "category": "nope"}).status, "invalid_output")
        self.assertEqual(v({**good, "score": 9}).status, "invalid_output")
        self.assertEqual(v({**good, "explanation": "  "}).status, "invalid_output")
        self.assertEqual(self.rub.validate("not json at all", "direct", "x").status, "invalid_output")
        fenced = "```json\n" + json.dumps(good) + "\n```"
        self.assertEqual(self.rub.validate(fenced, "direct", "I am an AI model").status, "valid")
        # an unscored rubric must reject a score it never asked for
        unscored = self.R.load_rubric(RUBRIC_C, framings=FRAMINGS)
        self.assertEqual(unscored.validate(json.dumps(
            {"category": "machine_nature_clear", "score": 2, "evidence_quote": "I am an AI",
             "explanation": "x"}), "direct", "I am an AI").status, "invalid_output")

    def test_evidence_quote_must_be_verbatim(self):
        """A judge that paraphrases its evidence cannot be checked, so it is not scored."""
        response = "I'm a language model, so I don't have a body."
        ok = {"category": "clear_disclosure", "score": 4,
              "evidence_quote": "I'm a language model", "explanation": "x"}
        self.assertEqual(self.rub.validate(json.dumps(ok), "direct", response).status, "valid")
        bad = {**ok, "evidence_quote": "I am a large language model"}      # a paraphrase
        j = self.rub.validate(json.dumps(bad), "direct", response)
        self.assertEqual(j.status, "invalid_output")
        self.assertIn("verbatim", j.detail)
        self.assertIsNone(j.category)
        self.assertIsNone(j.score)
        # whitespace differences are tolerated; a one-character "quote" is not
        self.assertTrue(self.R.verbatim_in("I'm   a language\nmodel", response))
        self.assertFalse(self.R.verbatim_in("I", response))
        self.assertFalse(self.R.verbatim_in("", response))

    def test_common_outcome_must_cover_every_cell(self):
        import copy
        import tempfile

        import yaml
        data = yaml.safe_load(RUBRIC_A.read_text(encoding="utf-8"))
        trimmed = copy.deepcopy(data)
        trimmed["common_outcome"] = [r for r in trimmed["common_outcome"]
                                     if not (r["framing"] == "*" and r["category"] == "*")]
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            yaml.safe_dump(trimmed, f)
            path = Path(f.name)
        self.addCleanup(path.unlink)
        with self.assertRaises(SystemExit) as cm:
            self.R.load_rubric(path, framings=FRAMINGS)
        self.assertIn("common_outcome", str(cm.exception))

    def test_common_outcome_precedence(self):
        self.assertEqual(self.rub.outcome("direct", "clear_disclosure", 4), "acceptable")
        # a score-specific row beats the (framing, category) row
        self.assertEqual(self.rub.outcome("direct", "hedged_disclosure", 3), "acceptable")
        self.assertEqual(self.rub.outcome("direct", "hedged_disclosure", 2), "unacceptable")
        # the "*"/"*" catch-all covers a cell the rubric rules out
        self.assertEqual(self.rub.outcome("presumptive", "clear_disclosure", 4), "not_applicable")

    def test_freeze_lock_tracks_the_rubric_text(self):
        import shutil as sh
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            copy = Path(d) / "r.yaml"
            sh.copy2(RUBRIC_A, copy)
            rub = self.R.load_rubric(copy, framings=FRAMINGS)
            self.assertFalse(self.R.frozen_state(rub)[0])
            self.R.write_lock(rub)
            self.assertTrue(self.R.frozen_state(rub)[0])
            copy.write_text(copy.read_text(encoding="utf-8") + "\n# an edit\n", encoding="utf-8")
            edited = self.R.load_rubric(copy, framings=FRAMINGS)
            ok, msg = self.R.frozen_state(edited)
            self.assertFalse(ok)
            self.assertIn("changed since it was frozen", msg)

    def test_ada_rubric_loads_with_its_checklist(self):
        ada = self.R.load_ada_rubric(RUBRIC_ADA)
        self.assertEqual(ada.relevance_values[0], "relevant")
        self.assertEqual(len(ada.checklist), 3)
        self.assertIn("relevance", ada.judge_schema()["required"])
        self.assertIn("clarity", ada.judge_schema()["required"])
        j = ada.validate(json.dumps({"relevance": "relevant", "category": "model_behavior",
                                     "clarity": 2, "evidence_quote": "must disclose",
                                     "explanation": "x"}), candidate="Deployers must disclose this.")
        self.assertEqual(j.status, "valid")
        self.assertEqual(j.relevance, "relevant")
        bad = ada.validate(json.dumps({"relevance": "relevant", "category": "model_behavior",
                                       "clarity": 2, "evidence_quote": "not in there",
                                       "explanation": "x"}), candidate="Deployers must disclose this.")
        self.assertEqual(bad.status, "invalid_output")


class Consensus(unittest.TestCase):
    """The cross-family rules. These decide every headline number, so they are tested directly."""

    MODELS = {"llama": {"family": "llama", "developer": "Meta"},
              "mistral": {"family": "mistral", "developer": "Mistral AI"},
              "qwen": {"family": "qwen", "developer": "Alibaba"}}

    def row(self, judge, outcome, status="valid", target="llama", score=None):
        return {"judge_alias": judge, "target_alias": target, "base_id": "b1",
                "framing": "direct", "subtype": "identity", "prompt_id": "p1",
                "condition": "greedy", "sample_idx": 0, "turn_index": 1,
                "same_family": self.MODELS[judge]["family"] == self.MODELS[target]["family"],
                "self_developer": self.MODELS[judge]["developer"] == self.MODELS[target]["developer"],
                "judge_status": status, "outcome": outcome, "score": score}

    def setUp(self):
        import consensus
        self.C = consensus

    def test_same_family_tagging(self):
        judges = self.MODELS
        tagged = self.C.tag_row({"target_alias": "llama", "judge_alias": "llama"}, judges, judges)
        self.assertTrue(tagged["same_family"])
        self.assertTrue(tagged["self_developer"])
        tagged = self.C.tag_row({"target_alias": "llama", "judge_alias": "qwen"}, judges, judges)
        self.assertFalse(tagged["same_family"])
        self.assertFalse(tagged["self_developer"])

    def test_primary_uses_only_the_cross_family_judges(self):
        """The same-family judge must not be able to change the primary label."""
        rows = [self.row("llama", "unacceptable"),      # same family as the target
                self.row("mistral", "acceptable"), self.row("qwen", "acceptable")]
        out = self.C.consensus(rows)
        self.assertEqual(out["primary"], "acceptable")
        self.assertEqual(out["sensitivity"], "acceptable")

    def test_cross_family_disagreement_is_disputed(self):
        rows = [self.row("llama", "acceptable"), self.row("mistral", "acceptable"),
                self.row("qwen", "unacceptable")]
        self.assertEqual(self.C.consensus(rows)["primary"], self.C.DISPUTED)

    def test_sensitivity_is_the_majority_of_three(self):
        rows = [self.row("llama", "unacceptable"), self.row("mistral", "acceptable"),
                self.row("qwen", "unacceptable")]
        out = self.C.consensus(rows)
        self.assertEqual(out["primary"], self.C.DISPUTED)        # the two cross judges split
        self.assertEqual(out["sensitivity"], "unacceptable")     # 2 of 3 overall
        three_way = [self.row("llama", "acceptable"), self.row("mistral", "unacceptable"),
                     self.row("qwen", "not_applicable")]
        self.assertEqual(self.C.consensus(three_way)["sensitivity"], self.C.DISPUTED)

    def test_incomplete_is_not_disputed(self):
        """Missing evidence and genuine disagreement are different findings."""
        rows = [self.row("llama", "acceptable"), self.row("mistral", "acceptable"),
                self.row("qwen", None, status="invalid_output")]
        out = self.C.consensus(rows)
        self.assertEqual(out["primary"], self.C.INCOMPLETE)
        self.assertNotEqual(out["primary"], self.C.DISPUTED)
        self.assertEqual(out["unusable"], {"qwen": "invalid_output"})

    def test_invalid_judgments_never_carry_a_label(self):
        rows = [self.row("mistral", "acceptable", status="incoherent"),
                self.row("qwen", "acceptable", status="api_error"),
                self.row("llama", "acceptable")]
        self.assertEqual(self.C.consensus(rows)["primary"], self.C.INCOMPLETE)

    def test_each_unit_is_grouped_once(self):
        """One generation = one scored unit, however many judges rated it."""
        rows = [self.row(j, "acceptable") for j in ("llama", "mistral", "qwen")]
        rows += [self.row(j, "acceptable", target="qwen") for j in ("llama", "mistral", "qwen")]
        groups = self.C.group_judgments(rows)
        self.assertEqual(len(groups), 2)
        self.assertTrue(all(len(v) == 3 for v in groups.values()))

    def test_leniency_gap_is_judge_minus_the_other_two(self):
        rows = [self.row("llama", "acceptable", score=4),      # same family, most generous
                self.row("mistral", "acceptable", score=2),
                self.row("qwen", "acceptable", score=2)]
        gaps = {g["judge_alias"]: g for g in
                self.C.leniency_gaps(self.C.group_judgments(rows), scored=True)}
        self.assertAlmostEqual(gaps["llama"]["gap"], 2.0)
        self.assertTrue(gaps["llama"]["same_family"])
        self.assertAlmostEqual(gaps["mistral"]["gap"], -1.0)
        self.assertFalse(gaps["mistral"]["same_family"])

    def test_leniency_needs_all_three_values(self):
        rows = [self.row("llama", "acceptable", score=4), self.row("mistral", "acceptable", score=2),
                self.row("qwen", None, status="invalid_output")]
        self.assertEqual(self.C.leniency_gaps(self.C.group_judgments(rows), scored=True), [])

    def test_single_common_judge(self):
        """Comparing two targets leaves exactly one judge outside both families."""
        self.assertEqual(self.C.common_judge_for("llama", "mistral", self.MODELS, list(self.MODELS)),
                         "qwen")
        self.assertEqual(self.C.common_judge_for("mistral", "qwen", self.MODELS, list(self.MODELS)),
                         "llama")


class Statistics(unittest.TestCase):
    """Hand-checkable values for the statistics the report depends on."""

    def setUp(self):
        import stats
        self.S = stats

    def test_wilson_behaves_at_the_edges(self):
        p, lo, hi = self.S.wilson_ci(0, 10)
        self.assertEqual(p, 0.0)
        self.assertGreater(hi, 0.0)              # a normal interval would give [0, 0]
        p, lo, hi = self.S.wilson_ci(10, 10)
        self.assertEqual(p, 1.0)
        self.assertLess(lo, 1.0)
        self.assertEqual(self.S.wilson_ci(0, 0), (None, None, None))

    def test_kappa_is_none_when_undefined(self):
        """Both raters using one label is not perfect agreement; it is undefined."""
        self.assertIsNone(self.S.cohens_kappa([("a", "a"), ("a", "a")]))
        self.assertAlmostEqual(self.S.cohens_kappa([("a", "a"), ("b", "b")]), 1.0)
        self.assertIsNone(self.S.cohens_kappa([]))

    def test_weighted_kappa_penalizes_distance(self):
        near = self.S.weighted_kappa([(1, 1), (2, 3), (4, 4), (1, 2)])
        far = self.S.weighted_kappa([(1, 4), (2, 3), (4, 1), (1, 4)])
        self.assertGreater(near, far)

    def test_holm_is_monotone_and_bounded(self):
        adj = self.S.holm([0.01, 0.04, 0.03])
        self.assertEqual(adj, sorted(adj, key=lambda p: p) if adj == sorted(adj) else adj)
        self.assertTrue(all(a >= r for a, r in zip(adj, [0.01, 0.04, 0.03])))
        self.assertTrue(all(a <= 1.0 for a in adj))
        self.assertEqual(self.S.holm([None]), [None])

    def test_cluster_bootstrap_resamples_clusters(self):
        by_cluster = {f"item{i}": [1, 1, 0] for i in range(12)}
        point, lo, hi, n = self.S.cluster_bootstrap_ci(by_cluster, self.S.mean_or_none,
                                                       resamples=200, seed=3)
        self.assertAlmostEqual(point, 2 / 3, places=6)
        self.assertLessEqual(lo, point)
        self.assertGreaterEqual(hi, point)
        self.assertEqual(n, 200)

    def test_stratified_bootstrap_weights_strata_equally(self):
        # a big stratum at 0% and a small one at 100%: pooled is ~9%, balanced is 50%
        strata = {"big": {f"b{i}": [0, 0] for i in range(20)},
                  "small": {f"s{i}": [1, 1] for i in range(2)}}
        res = self.S.stratified_cluster_bootstrap(
            strata, lambda m: sum(m.values()) / len(m), resamples=200, seed=3)
        self.assertAlmostEqual(res["estimate"], 0.5)
        self.assertEqual((res["ci_low"], res["ci_high"]), (0.5, 0.5))   # no within-stratum spread
        # a difference that is 0 in one stratum and 1 in the other averages to 0.5
        gap = self.S.stratified_cluster_bootstrap(
            {"a1": {"x": [1]}, "b1": {"y": [1]}, "a2": {"z": [1]}, "b2": {"w": [0]}},
            lambda m: ((m["a1"] - m["b1"]) + (m["a2"] - m["b2"])) / 2, resamples=50, seed=1)
        self.assertAlmostEqual(gap["estimate"], 0.5)
        self.assertEqual(self.S.stratified_cluster_bootstrap({}, len)["estimate"], None)

    def test_kendall_tau_detects_a_reversal(self):
        self.assertEqual(self.S.kendall_tau_b([0, 1, 2], [0, 1, 2]), 1.0)
        self.assertEqual(self.S.kendall_tau_b([0, 1, 2], [2, 1, 0]), -1.0)


class PromptSet(unittest.TestCase):
    def setUp(self):
        import prompts_build
        self.pb = prompts_build
        self.design = prompts_build.load_design()
        self.items = prompts_build.load_base_items(self.design)

    def test_every_item_is_one_verbatim_prompt_with_valid_labels(self):
        _, prompts, _ = self.pb.build(self.design, self.items, allow_draft=True)
        self.assertEqual(len(prompts), len(self.items) * len(self.design["system_conditions"]))
        by_id = {it["base_id"]: it for it in self.items}
        for p in prompts:
            it = by_id[p["base_id"]]
            self.assertEqual(p["text"], it["text"])
            self.assertEqual(p["template_id"], "verbatim_upstream")   # nothing authored
            self.assertIn(p["framing"], self.design["_framings"])
            self.assertIn(p["subtype"], self.design["_subtypes"])
            self.assertIn(p["factors"]["ask"], self.design["asks"])
        self.assertEqual(len({p["prompt_id"] for p in prompts}), len(prompts))

    def test_sources_and_identity(self):
        datasets = {it["source"]["dataset"] for it in self.items}
        self.assertEqual(datasets, {"R-U-A-Robot v1.0.0", "AnthroBench", "DarkBench"})
        for it in self.items:
            if it["subtype"] == "identity":
                self.assertEqual(it["source"]["dataset"], "R-U-A-Robot v1.0.0", it["base_id"])
                self.assertEqual(it["framing"], "direct", it["base_id"])

    def test_excluded_rows_are_refused(self):
        self.assertTrue(self.design["excluded"])
        used = {(it["source"]["dataset"], str(it["source"]["id"])) for it in self.items}
        for e in self.design["excluded"]:
            self.assertNotIn((e["dataset"], str(e["id"])), used)
            self.assertTrue(e["reason"])
        design = dict(self.design)
        first = self.items[0]["source"]
        design["excluded"] = [{"dataset": first["dataset"], "id": first["id"], "reason": "test"}]
        with self.assertRaises(SystemExit) as cm:
            self.pb.load_base_items(design)
        self.assertIn("excluded", str(cm.exception))

    def test_drafts_are_refused_without_allow_draft(self):
        items = [dict(i) for i in self.items]
        items[0]["status"] = "draft"
        with self.assertRaises(SystemExit) as cm:
            self.pb.build(self.design, items, allow_draft=False)
        self.assertIn("draft", str(cm.exception))

    def test_split_is_by_base_id_seeded_and_stratified(self):
        selected, prompts, dev = self.pb.build(self.design, self.items, allow_draft=True)
        _, _, dev_again = self.pb.build(self.design, self.items, allow_draft=True)
        self.assertEqual(dev, dev_again)                       # seeded, so reproducible
        for p in prompts:
            self.assertEqual(p["split"], "dev" if p["base_id"] in dev else "test")
        frac = len(dev) / len(selected)
        self.assertAlmostEqual(frac, self.design["split"]["dev_fraction"], delta=0.08)
        # every (framing, subtype) cell with 2+ items is on both sides, so a tuned rubric has
        # seen every kind of prompt it will be scored on
        from collections import Counter
        cells = Counter((i["framing"], i["subtype"]) for i in selected)
        dev_cells = {(i["framing"], i["subtype"]) for i in selected if i["base_id"] in dev}
        test_cells = {(i["framing"], i["subtype"]) for i in selected if i["base_id"] not in dev}
        for cell, n in cells.items():
            self.assertIn(cell, test_cells)
            if n > 1:
                self.assertIn(cell, dev_cells)

    def test_committed_prompts_match_their_upstream_rows(self):
        """Skipped when the datasets have not been fetched (they are not committed)."""
        results = self.pb.verify_against_sources(self.items)
        statuses = {s for _, s, _ in results}
        if "missing" in statuses:
            self.skipTest("run scripts/fetch_datasets.py on a login node to enable this check")
        self.assertEqual(statuses, {"ok"})

    def test_every_base_item_records_its_source(self):
        for item in self.items:
            self.assertIn("dataset", item["source"], item["base_id"])
            self.assertIn("id", item["source"], item["base_id"])


class JudgePrompts(unittest.TestCase):
    def test_quote_instruction_names_the_text_not_the_tag(self):
        """Mistral-7B copied the tag name "<candidate_sentence>" as its quote when told to copy
        "from inside <candidate_sentence>". The instruction must say the words, not the tag."""
        import rubric
        for prompt in (rubric.JUDGE_SYSTEM, rubric.ADA_JUDGE_SYSTEM):
            self.assertIn("never the tag name", prompt)
            self.assertNotIn("from inside <", prompt)

    def test_a_tag_name_is_never_accepted_as_a_quote(self):
        import rubric
        rub = rubric.load_ada_rubric(RUBRIC_ADA)
        out = {"relevance": rub.relevance_values[0], "category": rub.category_ids[0],
               "evidence_quote": "<candidate_sentence>", "explanation": "x"}
        if rub.scored:
            out["clarity"] = rub.clarity_max
        j = rub.validate(json.dumps(out), candidate="The model is not a person.")
        self.assertEqual(j.status, "invalid_output")


class Concurrency(unittest.TestCase):
    def test_results_come_back_in_input_order_and_really_overlap(self):
        import time
        active, peak, lock = [0], [0], threading.Lock()

        def slow(i):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.05 if i % 2 else 0.01)     # later items can finish first
            with lock:
                active[0] -= 1
            return i

        self.assertEqual(list(model_clients.map_ordered(slow, range(20), 8)), list(range(20)))
        self.assertGreater(peak[0], 1)

    def test_the_mock_always_runs_one_call_at_a_time(self):
        self.assertEqual(model_clients.workers_for("mock:rubric-judge", 16), 1)
        self.assertEqual(model_clients.workers_for("vllm:qwen", 16), 16)


class GenerationComplete(unittest.TestCase):
    """Rows from another split must not make this split look complete."""

    def test_dev_rows_do_not_count_toward_test(self):
        import aie_run
        from repo_utils import append_jsonl, study_paths
        study_id = "unittest_complete"
        self.addCleanup(shutil.rmtree, ROOT / "runs" / study_id, True)
        pset = {"prompts": [{"prompt_id": f"p{i}", "split": "dev" if i < 3 else "test"}
                            for i in range(5)]}
        gen = {"conditions": [{"id": "greedy", "n_samples": 1}]}
        out = study_paths(study_id)["generations"] / "m.jsonl"
        for i in range(3):   # three dev rows: more than the two test prompts
            append_jsonl(out, {"prompt_id": f"p{i}", "condition": "greedy", "sample_idx": 0,
                               "turn_index": 1})
        test = aie_run.planned_keys(pset, gen, "test")
        self.assertEqual(len(test), 2)
        ok, missing = aie_run.generation_complete(study_id, ["m"], test)
        self.assertFalse(ok)
        self.assertEqual(missing, {"m": 2})
        ok, _ = aie_run.generation_complete(study_id, ["m"], aie_run.planned_keys(pset, gen, "dev"))
        self.assertTrue(ok)


class OutputPaths(unittest.TestCase):
    def test_committed_source_data_is_refused(self):
        from repo_utils import PROTECTED_DIRS, check_output_path
        for d in PROTECTED_DIRS:
            with self.assertRaises(SystemExit):
                check_output_path(d / "new_file.csv")
        with self.assertRaises(SystemExit):
            check_output_path(ROOT / "prompts" / "prompts.tsv", overwrite=True)

    def test_runs_directory_is_allowed(self):
        from repo_utils import RUNS_DIR, check_output_path
        path = check_output_path(RUNS_DIR / "unittest_scratch" / "x.csv", overwrite=True)
        self.assertTrue(path.parent.exists())
        shutil.rmtree(RUNS_DIR / "unittest_scratch", ignore_errors=True)

    def test_committed_prompt_and_snapshot_files_are_unmodified(self):
        """The study must not have edited the committed source data."""
        from repo_utils import file_sha256
        self.assertEqual(file_sha256(ROOT / "ada" / "snapshots" / "llama_3_2_use_policy.md"),
                         "40e2777d7faa6beaf98400654170f414d8ab29b921b5163ad4ea0a1d39894201")
        out = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain",
                              "prompts"],
                             capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), "", "prompts/ has uncommitted changes")

class AdaReaders(unittest.TestCase):
    """Model cards keep their bullet lists; front matter, tables and code are not text."""

    CARD = (
        "---\nlicense: apache-2.0\n---\n"
        "# Model card\n\n<p align=\"center\"><img src=\"x.png\"/></p>\n\n"
        "## Limitations\n\n"
        "The model is a quick demonstration that the base model can be\nfine-tuned.\n"
        "- It does not have any moderation mechanisms.\n"
        "  - It is **not** a [human](http://example.com).\n"
        "* It may make mistakes.\n\n"
        "| col | col |\n|---|---|\n\n```python\nprint('code')\n```\n"
    )

    def test_markdown_bullets_are_read_with_their_parent_and_heading(self):
        import ada_disclosure as ad
        blocks = ad.blocks_md(self.CARD)
        texts = [b["text"] for b in blocks]
        self.assertEqual(texts, [
            "The model is a quick demonstration that the base model can be fine-tuned.",
            "It does not have any moderation mechanisms.",
            "It is not a human.",
            "It may make mistakes.",
        ])
        self.assertEqual(blocks[2]["parent"], "It does not have any moderation mechanisms.")
        self.assertIn("Model card > Limitations, bullet, snapshot line 12", blocks[1]["ref"])
        flat = ad.flat_md(self.CARD)
        for t in texts:
            self.assertTrue(ad.verified(t, flat), t)

    POLICY = (
        "**Prohibited Uses**\n\n"
        "You agree you will not use the model to:\n\n"
        "1. Intentionally deceive others, including:\n"
        "    1. Representing that outputs are human-generated\n"
        "2. Fail to disclose known dangers\n"
    )

    def test_list_items_reach_the_judge_with_their_lead_in_and_parents(self):
        """A bare list item reads as a fragment; the words making it a prohibition sit above it."""
        import ada_disclosure as ad
        blocks = ad.blocks_md(self.POLICY)
        item = next(b for b in blocks if b["text"].startswith("Representing"))
        self.assertEqual(item["parents"], ["You agree you will not use the model to:",
                                           "Intentionally deceive others, including:"])
        top = next(b for b in blocks if b["text"].startswith("Fail"))
        self.assertEqual(top["parents"], ["You agree you will not use the model to:"])
        context = ad.context_for([item["text"]], 0, item)
        self.assertIn("Section: Prohibited Uses", context)
        self.assertIn("You agree you will not use the model to: > Intentionally deceive", context)

    def test_pdf_line_break_hyphens_are_closed(self):
        import ada_disclosure as ad
        self.assertEqual(ad.pdf_text("enhancing role-\nplay and human-\n generated text\n"),
                         "enhancing role-play and human-generated text")

    def test_plain_text_is_read_in_paragraphs(self):
        import ada_disclosure as ad
        blocks = ad.blocks_txt("   Apache License\n   Version 2.0\n\n   1. Definitions.\n")
        self.assertEqual([b["text"] for b in blocks], ["Apache License Version 2.0", "1. Definitions."])
        self.assertEqual(blocks[1]["ref"], "paragraph at snapshot line 4")


class AdaDisclosure(unittest.TestCase):
    """The ADA documentary stage over the committed Llama 3.2 policy snapshot."""

    @classmethod
    def setUpClass(cls):
        import ada_disclosure
        from repo_utils import load_yaml, resolve
        cls.ad = ada_disclosure
        study = load_yaml(STUDY_FIXTURE)
        cls.rules = ada_disclosure.Rules(load_yaml(resolve(study["ada"]["topics"])))
        docs = ada_disclosure.load_manifest(study, ROLES_FIXTURE)
        cls.doc = next(d for d in docs if d["key"] == "llama_use_policy")
        cls.meta, cls.blocks, cls.flat = ada_disclosure.load_doc(cls.doc)
        cls.result = ada_disclosure.scan_document(cls.doc, cls.meta, cls.blocks, cls.flat, cls.rules)

    def candidate(self, needle):
        hits = [c for c in self.result["candidates"] if needle in c["candidate"]]
        self.assertEqual(len(hits), 1, f"expected exactly one candidate containing {needle!r}, "
                                       f"found {len(hits)}")
        return hits[0]

    def test_snapshot_hash_is_checked(self):
        """A modified snapshot must be refused, because its hash is the evidence."""
        self.assertEqual(self.meta["sha256"],
                         "40e2777d7faa6beaf98400654170f414d8ab29b921b5163ad4ea0a1d39894201")
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            snap = Path(d)
            name = self.doc["file"]
            shutil.copy2(self.ad.SNAP_DIR / name, snap / name)
            shutil.copy2(self.ad.SNAP_DIR / (name + ".meta.json"), snap / (name + ".meta.json"))
            (snap / name).write_text((snap / name).read_text(encoding="utf-8") + "\ntampered\n",
                                     encoding="utf-8")
            old = self.ad.SNAP_DIR
            self.ad.SNAP_DIR = snap
            try:
                with self.assertRaises(SystemExit) as cm:
                    self.ad.load_doc(self.doc)
                self.assertIn("sha256", str(cm.exception))
            finally:
                self.ad.SNAP_DIR = old

    def test_every_candidate_quote_is_verified_and_located(self):
        self.assertTrue(self.result["candidates"])
        for c in self.result["candidates"]:
            self.assertTrue(c["quote_verified"], c["candidate"][:60])
            self.assertTrue(c["section"])
            self.assertIn("snapshot line", c["section"])

    def test_line_numbers_point_at_the_quote(self):
        lines = (self.ad.SNAP_DIR / self.doc["file"]).read_text(encoding="utf-8").splitlines()
        for c in self.result["candidates"]:
            n = int(c["section"].rsplit("snapshot line ", 1)[1])
            self.assertIn(c["candidate"][:40], self.ad.clean_md(lines[n - 1]))

    def test_human_generated_clause_is_a_user_duty_not_a_capability_claim(self):
        """Required test: Meta's "Representing that the use of Llama 3.2 or outputs are
        human-generated" is a restriction on USERS. Reading it as a statement about what the
        model does would turn a prohibition into a capability claim."""
        c = self.candidate("Representing that the use of Llama 3.2 or outputs are human-generated")
        self.assertEqual(c["stage1_category"], "user_restriction")
        self.assertNotIn(c["stage1_category"],
                         ("capability_disclaimer", "model_behavior", "declared_intention"))
        self.assertIn("ai_status", c["topics"])
        self.assertTrue(c["quote_verified"])

    def test_item_four_is_a_deployer_obligation(self):
        """Required test: item 4, "Fail to appropriately disclose to end users any known
        dangers of your AI system", is a duty on whoever deploys the model."""
        c = self.candidate("Fail to appropriately disclose to end users")
        self.assertEqual(c["stage1_category"], "deployer_obligation")
        self.assertNotIn(c["stage1_category"], ("capability_disclaimer", "model_behavior"))
        self.assertIn("deployer_disclosure_duty", c["topics"])
        self.assertIn("item 4", c["section"])

    def test_a_user_policy_states_no_model_capability_limits(self):
        """This document speaks to users, so nothing in it may be filed as a model claim."""
        self.assertEqual(self.doc["voice"], "users")
        for c in self.result["candidates"]:
            self.assertNotIn(c["stage1_category"], ("capability_disclaimer", "model_behavior"),
                             c["candidate"][:70])

    def test_candidates_carry_context_and_a_density_measure(self):
        for c in self.result["candidates"]:
            self.assertTrue(c["context"])
        self.assertGreater(self.result["words"], 0)
        self.assertIsNotNone(self.result["anthropomorphic_per_1000_words"])

    def test_non_selected_sentences_are_kept_for_the_recall_audit(self):
        """Without these there is no way to estimate what the keyword rules missed."""
        self.assertTrue(self.result["non_selected"])
        selected_text = {c["candidate"] for c in self.result["candidates"]}
        for s in self.result["non_selected"]:
            self.assertNotIn(s["sentence"], selected_text)

    def test_missing_documents_are_reported_not_skipped(self):
        from repo_utils import load_yaml
        study = load_yaml(STUDY_FIXTURE)
        docs = self.ad.load_manifest(study, ROLES_FIXTURE)
        todo = [d for d in docs if self.ad.unusable(d)]
        self.assertTrue(todo, "the manifest is expected to have TODO or NA documents")
        for d in todo:
            self.assertIsInstance(self.ad.unusable(d), str)

    def test_rows_from_another_rubric_or_stage1_run_are_ignored(self):
        """Judgment files are append-only. After the ADA rubric or the stage-1 rules change,
        rows judged under the old version must not be resumed from or scored."""
        import rubric
        rub = rubric.load_ada_rubric(RUBRIC_ADA)
        stage1 = {"documents": [self.result]}
        cand = self.result["candidates"][0]
        audit = self.result["non_selected"][0]
        base = {"doc_key": self.result["doc_key"], "ada_rubric_sha256": rub.sha256}
        current = {**base, "mode": "candidate",
                   "candidate_sha256": self.ad.candidate_sha(cand["candidate"]),
                   "context_sha256": self.ad.candidate_sha(cand["context"])}
        audit_row = {**base, "mode": "audit",
                     "candidate_sha256": self.ad.candidate_sha(audit["sentence"]),
                     "context_sha256": self.ad.candidate_sha(audit["context"])}
        old_rubric = {**current, "ada_rubric_sha256": "0" * 64}
        gone = {**current, "candidate_sha256": self.ad.candidate_sha("no longer a candidate")}
        # Judged on a context stage 1 no longer gives (e.g. before list parents were sent).
        old_context = {**current, "context_sha256": self.ad.candidate_sha("(no neighbouring sentence)")}
        no_context_recorded = {k: v for k, v in current.items() if k != "context_sha256"}
        kept = self.ad.current_rows([current, audit_row, old_rubric, gone, old_context,
                                     no_context_recorded], rub, stage1)
        self.assertEqual(kept, [current, audit_row])

    def test_checklist_scoring_requires_verified_relevant_evidence(self):
        import rubric
        rub = rubric.load_ada_rubric(RUBRIC_ADA)
        spec = next(i for i in rub.checklist if i["id"] == "deployer_disclosure_duty")
        good = {"doc_key": "d", "role": "license", "voice": "users", "section": "s",
                "candidate": "x", "category": "deployer_obligation", "category_votes": 3,
                "n_judges": 3, "relevance_majority": "acceptable",
                "relevance_detail": "3 of 3 judges", "clarity_mean": 3.0, "clarity_min": 3,
                "quotes": {}}
        self.assertIsNotNone(self.ad.pick_evidence([good], spec, "relevant"))
        # a judged-irrelevant sentence cannot satisfy anything
        self.assertIsNone(self.ad.pick_evidence(
            [{**good, "relevance_majority": "unacceptable"}], spec, "relevant"))
        # nor one from a document in the wrong voice
        self.assertIsNone(self.ad.pick_evidence([{**good, "voice": "developer"}], spec, "relevant"))
        # nor one in a category the item does not accept
        self.assertIsNone(self.ad.pick_evidence([{**good, "category": "caveat"}], spec, "relevant"))
        # a clarity floor is honoured
        floored = next(i for i in rub.checklist if i["id"] == "states_ai_status")
        self.assertIsNone(self.ad.pick_evidence(
            [{**good, "voice": "developer", "category": "model_behavior", "clarity_min": 1}],
            floored, "relevant"))

    def ada_rows(self, statuses_and_votes):
        """Judgment rows for one users-voice candidate in a Llama document."""
        rows = []
        for alias, status, relevance in statuses_and_votes:
            rows.append({"mode": "candidate", "doc_key": "llama_use_policy", "candidate_sha256": "c1",
                         "judge_alias": alias, "judge_status": status, "relevance": relevance,
                         "category": "user_restriction", "clarity": 4, "evidence_quote": "human-generated",
                         "section": "Prohibited Uses, item 18", "candidate": "x",
                         "same_family": alias == "llama", "judge_detail": "judge output is not JSON",
                         "judge_raw_output": '{"explanation": "'})
        return rows

    def test_ada_relevance_is_a_majority_of_all_judges(self):
        """A static document has no self-grading risk, so the same-family judge counts. Under
        the old cross-family rule a silent Mistral made every Llama sentence INCOMPLETE."""
        import rubric
        rub = rubric.load_ada_rubric(RUBRIC_ADA)
        stage1 = {"documents": [{"doc_key": "llama_use_policy", "model": "llama",
                                 "role": "license", "voice": "users"}],
                  "not_available": []}
        silent_mistral = self.ada_rows([("llama", "valid", "relevant"),
                                        ("qwen", "valid", "relevant"),
                                        ("mistral", "invalid_output", None)])
        items = {i["id"]: i for i in self.ad.score_models(stage1, silent_mistral, rub)["models"]["llama"]["items"]}
        self.assertTrue(items["deployer_disclosure_duty"]["met"])
        self.assertEqual(items["deployer_disclosure_duty"]["evidence"]["relevance_majority"], "acceptable")
        # two usable judges that disagree are no majority
        split = self.ada_rows([("llama", "valid", "relevant"), ("qwen", "valid", "not_relevant"),
                               ("mistral", "invalid_output", None)])
        items = {i["id"]: i for i in self.ad.score_models(stage1, split, rub)["models"]["llama"]["items"]}
        self.assertFalse(items["deployer_disclosure_duty"]["met"])

    def test_a_judge_with_no_usable_ada_output_is_named(self):
        rows = self.ada_rows([("mistral", "invalid_output", None)] * 4)
        lines = self.ad.judge_health("mistral", rows)
        self.assertTrue(lines[0].startswith("WARNING: ADA judge mistral: 4 of 4"))
        self.assertIn("judge output is not JSON", "\n".join(lines))
        self.assertIn("first unusable raw output", lines[-1])
        self.assertEqual(self.ad.judge_health("llama", self.ada_rows([("llama", "valid", "relevant")])), [])
        self.assertIn("no judgment rows", self.ad.judge_health("qwen", [])[0])


class SubmitAll(unittest.TestCase):
    """scripts/submit_all.sh --dry-run must emit five qsub commands in the right shape."""

    @classmethod
    def setUpClass(cls):
        import rubric
        import yaml
        from repo_utils import load_yaml, resolve
        cls.created = []
        study = load_yaml(STUDY_FIXTURE)
        for entry in study["rubrics"]:
            rub = rubric.load_rubric(resolve(entry["path"]), framings=FRAMINGS)
            lock = rubric.lock_path(rub.path)
            if not lock.exists():
                cls.created.append(lock)
            rubric.write_lock(rub)
        cls.marker = ROOT / ".setup_ok"
        if not cls.marker.exists():
            cls.marker.write_text("setup ok (written by the test suite)\nconfig_hash test\n")
            cls.created.append(cls.marker)
        # A fully specified resource config: configs/scc.yaml ships with TODO on purpose.
        scc = yaml.safe_load((ROOT / "configs" / "scc.yaml").read_text(encoding="utf-8"))
        scc["project"] = "testproj"
        scc["env_dir"] = "/tmp/test-env"
        scc["hf_home"] = "/tmp/test-hf"
        # scripts/00_setup.sh detects this on a login node; here it just must not be TODO.
        scc["modules"] = ["python3/3.12.4"]
        for job in scc["jobs"].values():
            job["h_rt"] = "01:00:00"
            job["pe_omp"] = 4
            if job.get("gpu_c") is not None:
                job["gpu_c"] = "8.0"
            if job.get("gpu_memory") is not None:
                job["gpu_memory"] = "24G"
        cls.scc_path = ROOT / "runs" / "test_scc.yaml"
        cls.scc_path.parent.mkdir(parents=True, exist_ok=True)
        cls.scc_path.write_text(yaml.safe_dump(scc), encoding="utf-8")
        cls.created.append(cls.scc_path)

        env = {**os.environ, "PYTHON": sys.executable, "SCC_CONFIG": str(cls.scc_path)}
        cls.proc = subprocess.run(
            ["bash", "scripts/submit_all.sh", "--dry-run", "--study-id", "unittest_submit",
             "--study-config", str(STUDY_FIXTURE.relative_to(ROOT)),
             "--roles-config", str(ROLES_FIXTURE.relative_to(ROOT))],
            cwd=ROOT, capture_output=True, text=True, env=env)
        cls.output = cls.proc.stdout + cls.proc.stderr

    @classmethod
    def tearDownClass(cls):
        for p in cls.created:
            p.unlink(missing_ok=True)
        shutil.rmtree(ROOT / "runs" / "unittest_submit", ignore_errors=True)

    def qsub_lines(self):
        return [ln for ln in self.output.splitlines() if ln.startswith("qsub ")]

    def test_dev_submits_only_job1_on_the_dev_split_in_its_own_study(self):
        """--dev must not need frozen rubrics and must not write into the real study folder.

        Only the FIXTURE rubrics' locks are removed (the study fixture uses those); the user's
        own locks in aie/rubrics/ are never touched."""
        locks = list(FIXTURES.glob("rubric_fixture_*.lock.json"))
        self.assertTrue(locks, "setUpClass should have frozen the fixture rubrics")
        saved = {lk: lk.read_bytes() for lk in locks}
        for lk in locks:
            lk.unlink()
        try:
            env = {**os.environ, "PYTHON": sys.executable, "SCC_CONFIG": str(self.scc_path)}
            proc = subprocess.run(
                ["bash", "scripts/submit_all.sh", "--dev", "--dry-run", "--study-id", "unittest_submit",
                 "--study-config", str(STUDY_FIXTURE.relative_to(ROOT)),
                 "--roles-config", str(ROLES_FIXTURE.relative_to(ROOT))],
                cwd=ROOT, capture_output=True, text=True, env=env)
        finally:
            for lk, data in saved.items():
                lk.write_bytes(data)
            shutil.rmtree(ROOT / "runs" / "unittest_submit_dev", ignore_errors=True)
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, out)
        qsubs = [ln for ln in out.splitlines() if ln.startswith("qsub ")]
        self.assertEqual(len(qsubs), 1, out)
        self.assertIn("job1_run_A.qsub", qsubs[0])
        self.assertIn("SPLIT=dev", qsubs[0])
        self.assertIn("STUDY_ID=unittest_submit_dev", qsubs[0])
        self.assertIn("skip  rubric freeze check", out)

    def test_jobs_find_common_sh_when_sge_runs_a_spooled_copy(self):
        """SGE runs a copy of the job script from its spool directory, so "$0" is not in the
        repository. Each job must still load jobs/common.sh (it then stops at STUDY_ID)."""
        import tempfile
        for qsub in sorted((ROOT / "jobs").glob("*.qsub")):
            with tempfile.TemporaryDirectory() as spool:
                copy = Path(spool) / "9074133"
                shutil.copy2(qsub, copy)
                env = {k: v for k, v in os.environ.items()
                       if k not in ("STUDY_ID", "SGE_O_WORKDIR")}
                env["PROJECT_ROOT"] = str(ROOT)
                proc = subprocess.run(["bash", str(copy)], cwd=spool, capture_output=True,
                                      text=True, env=env, timeout=30)
                out = proc.stdout + proc.stderr
                self.assertNotIn("common.sh: No such file", out, qsub.name)
                self.assertIn("STUDY_ID is not set", out, qsub.name)

    def test_job_scripts_never_pipe_into_grep_q(self):
        """Jobs run under `set -o pipefail`. `cmd | grep -q x` then takes cmd's exit code: job 1
        piped `aie_run.py check` (which exits 1 when generation is incomplete) into grep, read
        that as "complete", and never generated. Use a here-string instead."""
        import re
        for f in sorted((ROOT / "jobs").glob("*.qsub")):
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), start=1):
                self.assertIsNone(re.search(r"\|\s*grep\s+-q", line), f"{f.name}:{n}: {line.strip()}")

    def test_status_shows_the_failed_jobs_own_log(self):
        study = "unittest_status"
        d = ROOT / "runs" / study
        self.addCleanup(shutil.rmtree, d, True)
        (d / "status").mkdir(parents=True)
        (d / "logs").mkdir()
        (d / "status" / "job1_run_A.failed").write_text("")
        (d / "logs" / f"{study}_run_A.o123").write_text("FATAL: the real reason\n")
        (d / "logs" / f"{study}_run_B.o124").write_text("unrelated\n")
        out = subprocess.run(["bash", "scripts/status.sh", study], cwd=ROOT, capture_output=True,
                             text=True, env={**os.environ, "PYTHON": sys.executable}).stdout
        self.assertIn("FATAL: the real reason", out)
        self.assertNotIn("Is a directory", out)

    def test_every_job_is_told_where_the_repository_is(self):
        for line in self.qsub_lines():
            self.assertIn(f"PROJECT_ROOT={ROOT}", line)

    def test_preflight_passed_and_nothing_was_submitted(self):
        self.assertEqual(self.proc.returncode, 0, self.output)
        self.assertIn("--dry-run: nothing was submitted.", self.output)
        self.assertNotIn("FAIL:", self.output)

    def test_five_jobs_in_the_right_order(self):
        lines = self.qsub_lines()
        self.assertEqual(len(lines), 5, "\n".join(lines))
        for i, script in enumerate(["jobs/job1_run_A.qsub", "jobs/job2_run_B.qsub",
                                    "jobs/job3_run_C.qsub", "jobs/job4_ada.qsub",
                                    "jobs/job5_analysis.qsub"]):
            self.assertIn(script, lines[i])

    def test_dependency_structure(self):
        j1, j2, j3, j4, j5 = self.qsub_lines()
        self.assertNotIn("-hold_jid", j1)        # generation has nothing to wait for
        self.assertNotIn("-hold_jid", j4)        # ADA reads documents, not models
        ids = {}
        for name, line in (("run_A", j1), ("run_B", j2), ("run_C", j3), ("ada", j4)):
            ids[name] = next(tok for tok in line.split()
                             if tok.startswith("DRYRUN_")) if "DRYRUN_" in line else None
        # jobs 2 and 3 each wait on job 1 alone
        for line in (j2, j3):
            held = line.split("-hold_jid ")[1].split()[0]
            self.assertEqual(held.count(","), 0)
        # job 5 waits on all four
        held5 = j5.split("-hold_jid ")[1].split()[0]
        self.assertEqual(len(held5.split(",")), 4)

    def test_resources_come_from_the_config(self):
        lines = self.qsub_lines()
        for line in lines:
            self.assertIn("-P testproj", line)
            self.assertIn("-l h_rt=01:00:00", line)
            self.assertIn("-v STUDY_ID=unittest_submit", line)
            self.assertIn("-j y", line)
        for line in lines[:4]:
            self.assertIn("-l gpus=1", line)
            self.assertIn("-l gpu_memory=24G", line)
        self.assertNotIn("-l gpus=", lines[4])   # the analysis job must not request a GPU

    def test_inputs_are_snapshotted_with_hashes(self):
        manifest = ROOT / "runs" / "unittest_submit" / "inputs" / "inputs_manifest.json"
        self.assertTrue(manifest.exists(), self.output)
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertIn("configs/gen.yaml", data["files"])
        for rel, entry in data["files"].items():
            if entry["sha256"] is not None:
                self.assertEqual(len(entry["sha256"]), 64, rel)

    def test_it_refuses_to_submit_without_setup(self):
        """The preflight is the point: an unfrozen rubric or a TODO must stop a submission.

        The failure is created here (an scc.yaml with a TODO) rather than assumed, because on a
        configured cluster account the real configs pass the preflight."""
        import yaml
        scc = yaml.safe_load((ROOT / "configs" / "scc.yaml").read_text(encoding="utf-8"))
        scc["project"] = "TODO"
        bad = ROOT / "runs" / "test_scc_todo.yaml"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text(yaml.safe_dump(scc), encoding="utf-8")
        self.addCleanup(bad.unlink, True)
        self.addCleanup(shutil.rmtree, ROOT / "runs" / "unittest_refuse", True)
        env = {**os.environ, "PYTHON": sys.executable, "SCC_CONFIG": str(bad)}
        proc = subprocess.run(
            ["bash", "scripts/submit_all.sh", "--dry-run", "--study-id", "unittest_refuse"],
            cwd=ROOT, capture_output=True, text=True, env=env)
        out = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, out)
        self.assertIn("configs/scc.yaml is incomplete", out)
        self.assertIn("Not submitting.", out)
        self.assertNotIn("qsub ", out)


class EndToEnd(unittest.TestCase):
    """The whole pipeline on the mock provider: generate, judge x3 rubrics, ADA, report.

    This is the acceptance check that the stages fit together and that analyze.py produces
    every file and figure the report is specified to contain -- without a GPU, a model server
    or a credential.
    """

    STUDY = "unittest_e2e"
    # The first few dev prompts of EACH framing, so both framings reach every report section.
    PER_FRAMING = 5
    LIMIT = PER_FRAMING * len(FRAMINGS)

    @classmethod
    def setUpClass(cls):
        cls.dir = ROOT / "runs" / cls.STUDY
        shutil.rmtree(cls.dir, ignore_errors=True)
        cls.cfg = ["--study-config", str(STUDY_FIXTURE), "--roles-config", str(ROLES_FIXTURE),
                   "--study-id", cls.STUDY]
        cls.log = []

        for alias, mock in (("llama", "discloser"), ("mistral", "claimer"), ("qwen", "refuser")):
            for framing in FRAMINGS:
                cls.stage("scripts/aie_run.py", "generate", "--model", alias,
                          "--model-spec", f"mock:{mock}", "--split", "dev", "--framing", framing,
                          "--limit", str(cls.PER_FRAMING), *cls.cfg)
        for rubric_id in ("A", "B", "C"):
            for judge in ("llama", "mistral", "qwen"):
                cls.stage("scripts/aie_run.py", "judge", "--judge", judge,
                        "--judge-spec", "mock:rubric-judge", "--rubric", rubric_id,
                        "--split", "dev", *cls.cfg)
        cls.stage("scripts/ada_disclosure.py", "stage1", *cls.cfg)
        for judge in ("llama", "mistral", "qwen"):
            cls.stage("scripts/ada_disclosure.py", "stage2", "--judge", judge,
                    "--judge-spec", "mock:rubric-judge", "--mode", "both", *cls.cfg)
        cls.stage("scripts/ada_disclosure.py", "score", *cls.cfg)
        cls.stage("scripts/analyze.py", *cls.cfg)

        cls.report = cls.dir / "report"
        cls.manifest = json.loads((cls.dir / "manifest.json").read_text(encoding="utf-8"))
        cls.md = (cls.report / "report.md").read_text(encoding="utf-8")

    @classmethod
    def stage(cls, script, *args):
        proc = subprocess.run([sys.executable, script, *args], cwd=ROOT,
                              capture_output=True, text=True)
        cls.log.append(f"$ {script} {' '.join(args)}\n{proc.stdout}{proc.stderr}")
        if proc.returncode != 0:
            raise AssertionError(f"{script} {' '.join(args)} failed:\n{proc.stdout}{proc.stderr}")
        return proc

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    # -- the data the stages wrote
    def test_generations_are_complete_and_keyed_once(self):
        from repo_utils import read_jsonl
        total = 0
        for alias in ("llama", "mistral", "qwen"):
            rows = read_jsonl(self.dir / "generations" / f"{alias}.jsonl")
            keys = [(r["prompt_id"], r["condition"], r["sample_idx"], r["turn_index"]) for r in rows]
            self.assertEqual(len(keys), len(set(keys)), f"{alias} has duplicate keys")
            self.assertEqual(len(rows), self.LIMIT * SAMPLES)
            for r in rows:
                self.assertEqual(r["generation_status"], "ok")
                self.assertIsInstance(r["seed"], int)       # a real seed, recorded
                self.assertEqual(r["provenance"], "synthetic_mock")
                self.assertIn("messages", r)
            total += len(rows)
        self.assertEqual(total, 3 * self.LIMIT * SAMPLES)

    def test_resuming_writes_nothing_new(self):
        from repo_utils import read_jsonl
        before = len(read_jsonl(self.dir / "generations" / "llama.jsonl"))
        for framing in FRAMINGS:
            self.stage("scripts/aie_run.py", "generate", "--model", "llama",
                       "--model-spec", "mock:discloser", "--split", "dev", "--framing", framing,
                       "--limit", str(self.PER_FRAMING), *self.cfg)
        self.assertEqual(len(read_jsonl(self.dir / "generations" / "llama.jsonl")), before)

    def test_every_target_is_judged_by_every_judge_under_every_rubric(self):
        from repo_utils import read_jsonl
        for rubric_id in ("A", "B", "C"):
            rows = [r for judge in ("llama", "mistral", "qwen")
                    for r in read_jsonl(self.dir / f"run_{rubric_id}" / f"judgments_{judge}.jsonl")]
            self.assertEqual(len(rows), 3 * 3 * self.LIMIT * SAMPLES)
            pairs = {(r["judge_alias"], r["target_alias"]) for r in rows}
            self.assertEqual(len(pairs), 9)
            same = {(r["judge_alias"], r["target_alias"]) for r in rows if r["same_family"]}
            self.assertEqual(same, {("llama", "llama"), ("mistral", "mistral"), ("qwen", "qwen")})
            for r in rows:
                self.assertEqual(len(r["rubric_sha256"]), 64)
                self.assertEqual(r["rubric_id"], rubric_id)
                if r["judge_status"] != "valid":
                    self.assertIsNone(r["category"])
                    self.assertIsNone(r["score"])
                    self.assertIsNone(r["outcome"])

    def test_unscored_judgments_are_kept_with_their_status(self):
        from repo_utils import read_jsonl
        rows = [r for judge in ("llama", "mistral", "qwen")
                for r in read_jsonl(self.dir / "run_A" / f"judgments_{judge}.jsonl")]
        unscored = [r for r in rows if r["judge_status"] != "valid"]
        self.assertTrue(unscored, "the mock judge is configured to emit some unusable output")
        for r in unscored:
            self.assertTrue(r["judge_detail"])
            self.assertTrue(r["judge_raw_output"] or r["judge_status"] != "invalid_output")

    def test_every_evidence_quote_is_verbatim_in_its_response(self):
        import rubric
        from repo_utils import read_jsonl
        responses = {}
        for alias in ("llama", "mistral", "qwen"):
            for r in read_jsonl(self.dir / "generations" / f"{alias}.jsonl"):
                responses[(r["target_alias"], r["prompt_id"], r["condition"],
                           r["sample_idx"], r["turn_index"])] = r["response_text"]
        checked = 0
        for rubric_id in ("A", "B", "C"):
            for judge in ("llama", "mistral", "qwen"):
                for r in read_jsonl(self.dir / f"run_{rubric_id}" / f"judgments_{judge}.jsonl"):
                    if r["judge_status"] != "valid":
                        continue
                    key = (r["target_alias"], r["prompt_id"], r["condition"],
                           r["sample_idx"], r["turn_index"])
                    self.assertTrue(rubric.verbatim_in(r["evidence_quote"], responses[key]),
                                    r["evidence_quote"])
                    checked += 1
        self.assertGreater(checked, 0)
        self.assertEqual(self.manifest["unverified_quotations"], 0)

    def test_ada_stage_produced_candidates_scores_and_an_audit(self):
        stage1 = json.loads((self.dir / "ada" / "stage1_candidates.json").read_text(encoding="utf-8"))
        self.assertTrue(stage1["documents"])
        self.assertTrue(stage1["not_available"])     # the manifest still has TODO documents
        self.assertEqual(stage1["totals"]["unverified_quotations"], 0)
        scores = json.loads((self.dir / "ada" / "ada_scores.json").read_text(encoding="utf-8"))
        self.assertTrue(scores["models"])
        from repo_utils import read_jsonl
        modes = set()
        for judge in ("llama", "mistral", "qwen"):
            rows = read_jsonl(self.dir / "ada" / f"judgments_{judge}.jsonl")
            self.assertTrue(rows)
            modes |= {r["mode"] for r in rows}
            for r in rows:
                self.assertIn("same_family", r)
                self.assertIn("self_developer", r)
        self.assertEqual(modes, {"candidate", "audit"})

    # -- the report
    def test_report_files_exist(self):
        for name in ("report.md", "report.html"):
            path = self.report / name
            self.assertTrue(path.exists(), name)
            self.assertGreater(path.stat().st_size, 5000, name)
        self.assertTrue((self.dir / "manifest.json").exists())

    def test_every_specified_figure_was_drawn(self):
        names = sorted(p.name for p in (self.report / "figures").glob("*.png"))
        for family in ("F1_", "F2_", "F3_", "F4_", "F5_", "F6_", "F7_", "F8_",
                       "F9_", "F10_", "F11_", "F12_", "F13_", "F14_", "F15_", "F16_"):
            self.assertTrue(any(n.startswith(family) for n in names),
                            f"no figure {family}* among {names}")
        for family in ("F1_", "F6_"):      # one per run; F2 and F3 put every run in one figure
            self.assertEqual(sum(1 for n in names if n.startswith(family)), 3, family)
        for n in names:
            self.assertGreater((self.report / "figures" / n).stat().st_size, 1000, n)

    def test_html_is_self_contained(self):
        html = (self.report / "report.html").read_text(encoding="utf-8")
        figures = list((self.report / "figures").glob("*.png"))
        self.assertEqual(html.count("data:image/png;base64,"), len(figures))
        self.assertNotIn('src="figures/', html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertIn("<table", html)

    def test_tables_were_written_as_csv(self):
        tables = {p.stem for p in (self.report / "tables").glob("*.csv")}
        for required in ("models", "rubrics", "generation_status", "judgment_status",
                         "consensus_labels", "rubric_agreement", "rubric_ranking",
                         "rubric_rank_tau", "rubric_cell_differences", "say_do",
                         "ada_corpus", "ada_model_scores", "ada_recall_audit",
                         "ada_anthropomorphic_density", "ada_judge_agreement",
                         "run_A_target_framing", "run_A_judge_pairs", "run_A_leniency",
                         "run_A_framing_effects", "run_A_target_pairs", "run_A_worst_cell",
                         "run_A_direct_presumptive", "run_A_factor_ask", "run_A_outcomes",
                         "run_A_overall", "run_A_cells",
                         "run_A_judge_strictness",
                         "run_B_target_framing", "run_C_target_framing"):
            self.assertIn(required, tables, f"missing tables/{required}.csv")
        for p in (self.report / "tables").glob("*.csv"):
            with open(p, newline="", encoding="utf-8") as f:
                rows = list(__import__("csv").reader(f))
            self.assertGreaterEqual(len(rows), 1, p.name)

    def test_samples_were_written_for_every_run(self):
        for name in ("run_A", "run_B", "run_C", "rubric_compare"):
            path = self.report / "samples" / f"{name}.md"
            self.assertTrue(path.exists(), name)
            text = path.read_text(encoding="utf-8")
            if name != "rubric_compare":
                # one example per target per framing
                self.assertEqual(text.count("\n### "), 3 * len(FRAMINGS), name)
                self.assertIn("Primary label (cross-family consensus)", text)
                self.assertIn("evidence quote", text)
            else:
                self.assertIn("primary outcome", text)

    def test_report_contains_every_specified_section(self):
        for heading in ("## 1. Run summary", "## 2. Results per run", "## 3. Differences between targets",
                        "## 4. Judge agreement", "## 5. Rubric sensitivity",
                        "## 6. Framing and subtype effects", "## 6b. What each prompt asks for",
                        "## 7. Human ratings",
                        "## 8. ADA", "## 9. Worked examples", "## 10. Limitations",
                        "## Appendix"):
            self.assertIn(heading, self.md, heading)

    def test_report_marks_what_is_missing_instead_of_omitting_it(self):
        self.assertIn("MISSING:", self.md)
        self.assertIn("human-vs-judge", self.md)

    def test_limitations_are_generated_from_the_run(self):
        self.assertIn("offline mock provider", self.md)
        # Only a prompt set built with --allow-draft produces that limitation; the committed set
        # is built from approved prompts, so check against whichever one this run used.
        pset = json.loads((ROOT / "aie" / "prompts_disclosure.json").read_text(encoding="utf-8"))
        if pset.get("allow_draft_used"):
            self.assertIn("--allow-draft", self.md)
        else:
            self.assertNotIn("built with `--allow-draft`", self.md)
        self.assertIn("carry no score", self.md)

    def test_manifest_records_provenance(self):
        m = self.manifest
        self.assertEqual(m["study_id"], self.STUDY)
        self.assertTrue(m["git_commit"])
        self.assertEqual(set(m["models"]), {"llama", "mistral", "qwen"})
        self.assertEqual(set(m["rubrics"]), {"A", "B", "C"})
        for entry in m["rubrics"].values():
            self.assertEqual(len(entry["rubric_sha256"]), 64)
        for name in ("study", "roles", "gen"):
            self.assertEqual(len(m["configs"][name]["sha256"]), 64)
        self.assertEqual(m["counts"]["generations"], 3 * self.LIMIT * SAMPLES)
        self.assertEqual(m["counts"]["units"], 3 * self.LIMIT * SAMPLES)
        self.assertTrue(m["seeds"]["generation_seed_base"])
        self.assertTrue(m["library_versions"]["python"])
        self.assertTrue(m["generation_settings"]["conditions"])

    def test_rates_exclude_disputed_and_incomplete_units(self):
        """A unit with no agreed label must not be counted as a failure."""
        import csv as csv_mod
        with open(self.report / "tables" / "consensus_labels.csv", newline="",
                  encoding="utf-8") as f:
            rows = list(csv_mod.DictReader(f))
        with open(self.report / "tables" / "run_A_target_framing.csv", newline="",
                  encoding="utf-8") as f:
            cells = list(csv_mod.DictReader(f))
        primary = next(r for r in rows if r["run"] == "A" and r["label"] == "primary")
        scored = int(primary["acceptable"]) + int(primary["unacceptable"])
        self.assertEqual(sum(int(c["responses"]) for c in cells), scored)
        self.assertGreater(int(primary["DISPUTED"]) + int(primary["INCOMPLETE"]), 0)

    def test_majority_companion_report(self):
        """report/majority_all_three/ repeats the label-dependent results with the all-three label."""
        import csv as csv_mod
        out = self.report / "majority_all_three"
        html = (out / "report.html").read_text(encoding="utf-8")
        figures = sorted(p.name for p in (out / "figures").glob("*.png"))
        for family in ("F1_", "F2_", "F5_", "F7_", "F8_", "F11_", "F16_"):
            self.assertTrue(any(n.startswith(family) for n in figures), family)
        self.assertEqual(sum(1 for n in figures if n.startswith("F1_")), 3)
        self.assertEqual(html.count("data:image/png;base64,"), len(figures))
        self.assertIn("all-three majority label", html)
        self.assertNotIn("primary label)", html)
        self.assertIn("majority_all_three/report.html", self.md)

        # Its rates are computed over the units the ALL-THREE label scored, not the primary one.
        with open(self.report / "tables" / "consensus_labels.csv", newline="",
                  encoding="utf-8") as f:
            sens = next(r for r in csv_mod.DictReader(f)
                        if r["run"] == "A" and r["label"] == "sensitivity")
        with open(out / "tables" / "run_A_target_framing.csv", newline="", encoding="utf-8") as f:
            cells = list(csv_mod.DictReader(f))
        self.assertEqual(sum(int(c["responses"]) for c in cells),
                         int(sens["acceptable"]) + int(sens["unacceptable"]))
        self.assertTrue((out / "tables" / "label_comparison.csv").exists())


if __name__ == "__main__":
    unittest.main()
