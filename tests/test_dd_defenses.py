import ast
import json
import re
import types as pytypes
import unittest
from pathlib import Path


def load_pure_logic_namespace():
    """Extract and execute pure functions/constants from app.py without requiring Streamlit runtime."""
    app_path = Path(__file__).resolve().parent.parent / "app.py"
    source = app_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    # Mock google.genai.types.GenerateContentConfig
    class FakeGenerateContentConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_types = pytypes.SimpleNamespace(GenerateContentConfig=FakeGenerateContentConfig)
    ns = {"json": json, "re": re, "types": fake_types}

    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.FunctionDef)):
            # Stop once we reach Streamlit UI initialization (st.set_page_config)
            if isinstance(node, ast.Assign):
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if any(t in ("supabase_connected", "supabase") for t in targets):
                    break
            if isinstance(node, ast.FunctionDef) and node.name == "set_template":
                break
            mod = ast.Module(body=[node], type_ignores=[])
            ast.fix_missing_locations(mod)
            exec(compile(mod, str(app_path), "exec"), ns)
    return ns, source


class FakeModelInfo:
    def __init__(self, name, supported_actions=None):
        self.name = name
        self.supported_actions = supported_actions


class FakeResponse:
    def __init__(self, text=None, candidates=None):
        self.text = text
        self.candidates = candidates


class FakeModelsAPI:
    def __init__(self, behavior, available_models=None):
        self.behavior = behavior
        self.available_models = available_models or []
        self.calls = []

    def generate_content(self, model, contents, config=None):
        self.calls.append((model, config.kwargs if config else None))
        action = self.behavior.get(model)
        if callable(action):
            return action(contents, config)
        if isinstance(action, Exception):
            raise action
        if action is None:
            raise RuntimeError(f"404 models/{model} is no longer available")
        return FakeResponse(text=action)

    def list(self):
        return self.available_models


class FakeClient:
    def __init__(self, behavior, available_models=None):
        self.models = FakeModelsAPI(behavior, available_models)


class TestPromptGuidebookDDDefenses(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ns, cls.source = load_pure_logic_namespace()

    def test_no_deprecated_sdk_or_global_configure(self):
        self.assertNotIn("google.generativeai", self.source)
        self.assertNotIn("genai.configure(", self.source)
        self.assertIn("from google import genai", self.source)
        self.assertIn("genai.Client(api_key=", self.source)

    def test_no_retired_models_in_radar_or_fallback(self):
        retired = (
            "gemini-1.5-flash",
            "gemini-2.0-flash",
            "gemini-2.0-flash-lite",
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-3.6-flash",
            "gemini-3.7-flash",
            "gemini-4-argon",
        )
        radar_models = [v["model"] for v in self.ns["MODEL_RADAR"].values()]
        fallback_models = list(self.ns["CASCADE_FALLBACK_CHAIN"])
        for bad in retired:
            self.assertNotIn(bad, radar_models)
            self.assertNotIn(bad, fallback_models)
            self.assertNotIn(f"models/{bad}", radar_models)
            self.assertNotIn(f"models/{bad}", fallback_models)

    def test_sanitize_api_key(self):
        fn = self.ns["sanitize_api_key"]
        self.assertEqual(fn('  "AIzaSyTest123"\n'), "AIzaSyTest123")
        self.assertEqual(fn("\u3000\u200bAIzaSy\tTest\ufeff'"), "AIzaSyTest")
        self.assertEqual(fn(""), "")
        self.assertEqual(fn(None), "")

    def test_cascade_fallback_recovers_from_404_and_429(self):
        fn = self.ns["call_gemini_with_cascade"]
        client = FakeClient(
            behavior={
                "gemini-3.8-flash": RuntimeError("404 NOT_FOUND: model no longer available"),
                "gemini-4-hydrogen": RuntimeError("429 RESOURCE_EXHAUSTED: quota limit 0"),
                "gemini-3.5-flash-lite": '{"summary": "recovered"}',
            }
        )
        text, used, fell_back = fn(client, "models/gemini-3.8-flash", "hello", response_mime_type="application/json")
        self.assertEqual(text, '{"summary": "recovered"}')
        self.assertEqual(used, "gemini-3.5-flash-lite")
        self.assertTrue(fell_back)

    def test_dynamic_model_discovery_ultimate_fallback(self):
        fn = self.ns["call_gemini_with_cascade"]
        client = FakeClient(
            behavior={
                "gemini-4.2-flash": '{"summary": "future-proof"}',
            },
            available_models=[
                FakeModelInfo("models/text-embedding-004", ["embedContent"]),
                FakeModelInfo("models/gemini-3-pro-image", ["generateContent"]),
                FakeModelInfo("models/gemini-3.8-flash-cyber", ["generateContent"]),
                FakeModelInfo("models/gemini-4-argon", ["generateContent"]),
                FakeModelInfo("models/gemini-4.2-flash", ["generateContent"]),
                FakeModelInfo("models/gemini-4-live", ["generateContent"]),
            ],
        )
        text, used, fell_back = fn(client, "gemini-3.8-flash", "hello")
        self.assertEqual(text, '{"summary": "future-proof"}')
        self.assertEqual(used, "gemini-4.2-flash")
        self.assertTrue(fell_back)

    def test_dynamic_discovery_prefers_free_tier_hydrogen_and_filters_excluded(self):
        discover = self.ns["discover_available_models"]
        client = FakeClient(
            behavior={},
            available_models=[
                FakeModelInfo("models/gemini-4-neon", ["generateContent"]),
                FakeModelInfo("models/gemini-4-carbon", ["generateContent"]),
                FakeModelInfo("models/gemini-4-hydrogen", ["generateContent"]),
                FakeModelInfo("models/gemini-4-argon", ["generateContent"]),
                FakeModelInfo("models/gemini-3.8-flash-cyber", ["generateContent"]),
            ],
        )
        models = discover(client)
        self.assertEqual(models[0], "gemini-4-hydrogen")
        self.assertNotIn("gemini-4-argon", models)
        self.assertNotIn("gemini-3.8-flash-cyber", models)

    def test_invalid_api_key_fails_fast_without_retrying_other_models(self):
        fn = self.ns["call_gemini_with_cascade"]
        client = FakeClient(
            behavior={
                "gemini-3.8-flash": RuntimeError("400 API_KEY_INVALID: API key not valid"),
                "gemini-3.5-flash-lite": '{"summary": "should not reach"}',
            }
        )
        with self.assertRaises(RuntimeError):
            fn(client, "gemini-3.8-flash", "hello")
        self.assertEqual(len(client.models.calls), 1)

    def test_json_mode_unsupported_retries_without_mime_type(self):
        fn = self.ns["call_gemini_with_cascade"]

        def handler(contents, config):
            if config and config.kwargs.get("response_mime_type") == "application/json":
                raise RuntimeError("400 INVALID_ARGUMENT: response_mime_type JSON mode is unsupported")
            return FakeResponse(text='```json\n{"summary": "ok"}\n```')

        client = FakeClient(behavior={"gemini-3.8-flash": handler})
        text, used, fell_back = fn(client, "gemini-3.8-flash", "hello", response_mime_type="application/json")
        self.assertIn('"summary": "ok"', text)
        self.assertEqual(used, "gemini-3.8-flash")
        self.assertFalse(fell_back)
        self.assertEqual(len(client.models.calls), 2)

    def test_clean_and_parse_json_edge_cases(self):
        fn = self.ns["clean_and_parse_json"]
        self.assertEqual(fn('Here you go:\n```json\n{"a": 1,}\n```'), {"a": 1})
        self.assertEqual(fn('{"text": "line1\nline2"}')["text"], "line1\nline2")
        with self.assertRaises(ValueError):
            fn("not json at all")

    def test_parse_score_and_normalize_compiled_result_never_crash(self):
        parse_score = self.ns["parse_score"]
        normalize = self.ns["normalize_compiled_result"]

        self.assertEqual(parse_score("85/100"), 85)
        self.assertEqual(parse_score("150"), 100)
        self.assertEqual(parse_score("-5"), 0)
        self.assertEqual(parse_score("bad"), 60)
        self.assertEqual(parse_score(None), 60)

        messy = {
            "optimized_prompt": {"Role": "Consultant", "Task": "Write report"},
            "diagnostics": [None, "single string", {"roast": "R", "guide": None}],
            "scorecard": None,
            "summary": None,
            "markdown_export": None,
        }
        norm = normalize(messy)
        self.assertEqual(norm["scorecard"]["score"], 60)
        self.assertIn("## Role", norm["markdown_export"])
        self.assertIn("Consultant", norm["markdown_export"])
        self.assertEqual(len(norm["diagnostics"]), 2)

    def test_friendly_error_classification(self):
        fmt = self.ns["format_friendly_error"]
        self.assertIn("地區限制", fmt(RuntimeError("400 FAILED_PRECONDITION: User location is not supported")))
        self.assertIn("API Key 無效", fmt(RuntimeError("400 API_KEY_INVALID: API key not valid")))
        self.assertIn("429", fmt(RuntimeError("429 RESOURCE_EXHAUSTED")))
        self.assertIn("安全機制", fmt(ValueError("EMPTY_OR_BLOCKED_RESPONSE")))

    def test_supabase_user_isolation_and_session_restore(self):
        self.assertIn('supabase.auth.set_session(', self.source)
        self.assertIn('.eq("user_id", st.session_state["user"].id)', self.source)

    def test_structured_prompt_one_click_copy_formatting(self):
        fmt_field = self.ns["format_prompt_field_value"]
        fmt_full = self.ns["format_structured_prompt_text"]

        self.assertEqual(fmt_field("null"), "")
        self.assertEqual(fmt_field(None), "")
        self.assertEqual(fmt_field(["Step 1", "null", "Step 2"]), "- Step 1\n- Step 2")
        self.assertEqual(fmt_field({"Tone": "專業", "Empty": None}), "- **Tone**: 專業")

        full = fmt_full(
            {
                "Role": "資深商務顧問",
                "Steps": ["釐清重點", "提出補救方案"],
                "Examples": "null",
                "Context": None,
            }
        )
        self.assertEqual(full, "【Role】\n資深商務顧問\n\n【Steps】\n- 釐清重點\n- 提出補救方案")
        self.assertIn('st.code(structured_copy_text, language="markdown", wrap_lines=True)', self.source)
        self.assertIn('st.code(section_text, language="markdown", wrap_lines=True)', self.source)


    def test_model_copy_avoids_latest_and_availability_guarantees(self):
        self.assertNotIn("旗艦推薦", self.source)
        self.assertNotIn("最新主力旗艦", self.source)
        self.assertNotIn("零死角容錯", self.source)


if __name__ == "__main__":
    unittest.main()
