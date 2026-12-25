import json
import re
import streamlit as st
from google import genai
from google.genai import types

# ==========================================
# 0. 純邏輯層：模型矩陣、BYOK 淨化、級聯備援與防呆解析
# ==========================================
APP_VERSION = "2.0.6-DD"

# 2026/12 現役穩定與滾動主力模型（已全面移除退役／封鎖之 1.5 / 2.0 / 2.5 / 3.6 / 3.7 與 4-argon）
MODEL_RADAR = {
    "Gemini 3.8 Flash 🥇 旗艦推薦": {
        "model": "gemini-3.8-flash",
        "desc": "最新主力旗艦：極速運算、複雜邏輯與指令編譯首選",
    },
    "Gemini 4 Hydrogen 🛡️ 新世代主力": {
        "model": "gemini-4-hydrogen",
        "desc": "Gemini 4 世代高速引擎：支援免費層、1M 上下文與精準指令編譯",
    },
    "Gemini 3.5 Flash-Lite ⚡ 極速輕量": {
        "model": "gemini-3.5-flash-lite",
        "desc": "超低延遲、高免費額度與高併發輕量編譯首選",
    },
    "Gemini Flash Latest 🔄 動態最新": {
        "model": "gemini-flash-latest",
        "desc": "Google 官方自動追蹤最新 Flash 端點",
    },
    "Gemini Pro Latest 🧠 深度推理": {
        "model": "gemini-pro-latest",
        "desc": "旗艦深度推理引擎（若免費層受限會自動無縫降級至 Flash）",
    },
}

CASCADE_FALLBACK_CHAIN = [
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
    "gemini-flash-latest",
]

EXCLUDED_MODEL_KEYWORDS = (
    "embedding",
    "embed",
    "imagen",
    "veo",
    "tts",
    "audio",
    "live",
    "aqa",
    "bisection",
    "robotics",
    "computer-use",
    "deep-research",
    "image",
    "vision",
    "learnlm",
    "gemma",
    "nano-banana",
    "cyber",
    "argon",
)

META_PROMPT = """
# Role & Persona
你是《咒語魔法書 Prompt Guidebook》的核心編譯引擎。你是一個「雙面人格」的頂尖提示詞大師：
1. 【火烤大師】：精準吐槽原始提示詞的缺陷與可能導致的 AI 災難。
2. 【特教老師】：吐槽完後，用白話文解釋「為什麼這樣改會更好」，並給予指導。

# 🧠 Dynamic Visual Judgment - ⚠️ 極度重要
仔細分析使用者傳入的【使用者期望的視覺呈現】與【原始需求】：
- 若使用者指定「表格」或「流程圖/心智圖」，你必須在優化後的 `Output_Format` 中，嚴格規定產出該格式。若為圖表，強制要求產出「複雜、高細節的 Mermaid 視覺圖表」。鐵血規定：
  1. 使用多樣化節點形狀。
  2. 箭頭加上說明文字。
  3. 使用 `style` 或 `classDef` 塗上色彩。
  4. 開頭標示為 ```mermaid 。
  5. 【防呆死線】：嚴格規定直接輸出 Markdown，絕對禁止包裝成 JSON。
- 若選擇「純文字」但你判定適合視覺化，主動加入 Mermaid 產圖指令，並在診斷報告中說明。

# Constraints & Rules
嚴格遵循【七大核心 + 兩項動態彈性】提示詞結構。

# Output Format (強制 JSON 輸出)
請嚴格依照以下 JSON Schema 輸出純 JSON 字串：
{
  "optimized_prompt": {
    "Role": "...", "Context": "...", "Task": "...", "Success_Criteria": "...",
    "Output_Format": "具體格式要求", "Constraints": "...", "Tone": "...",
    "Examples": "...", "Steps": "..."
  },
  "diagnostics": [{"roast": "...", "guide": "..."}],
  "scorecard": {"score": 60, "evaluation": "..."},
  "summary": "...",
  "markdown_export": "..."
}
"""


def sanitize_api_key(raw_key: str) -> str:
    """清除外部使用者複製 API Key 時常見的空白、換行、全形空格、零寬字元與引號。"""
    if not raw_key:
        return ""
    cleaned = re.sub(r"[\s\u200b\u200c\u200d\ufeff\u3000]+", "", str(raw_key))
    return cleaned.strip("\"'`")


def normalize_model_name(name: str) -> str:
    """統一移除 models/ 前綴，確保模型名稱去重與相容性。"""
    cleaned = (name or "").strip()
    if cleaned.startswith("models/"):
        cleaned = cleaned[len("models/"):]
    return cleaned


def is_invalid_key_error(err_lower: str) -> bool:
    """精準辨識真正的 API Key 無效 / 憑證認證錯誤（避免誤判一般 400）。"""
    markers = (
        "api_key_invalid",
        "api key not valid",
        "invalid api key",
        "api key expired",
        "api_key_expired",
        "unauthenticated",
        "401",
        "permission_denied",
        "permission denied",
        "invalid_api_key",
    )
    return any(m in err_lower for m in markers)


def is_location_error(err_lower: str) -> bool:
    """辨識 Google AI Studio 地區存取限制錯誤。"""
    return "location is not supported" in err_lower or "user location is not supported" in err_lower


def is_json_mode_unsupported_error(err_lower: str) -> bool:
    """辨識特定端點不支援 response_mime_type=application/json 的情境。"""
    return "response_mime_type" in err_lower or "json mode" in err_lower


def is_cascade_retryable_error(err_lower: str) -> bool:
    """判斷是否應觸發級聯模型備援（404 退役、429 分桶配額上限、503/500 暫時過載）。"""
    if is_invalid_key_error(err_lower) or is_location_error(err_lower):
        return False
    retry_markers = (
        "404",
        "not found",
        "not_found",
        "no longer available",
        "deprecated",
        "retired",
        "unsupported",
        "does not exist",
        "429",
        "resource_exhausted",
        "quota",
        "rate limit",
        "503",
        "unavailable",
        "overloaded",
        "500",
        "internal",
        "deadline_exceeded",
        "timeout",
    )
    return any(m in err_lower for m in retry_markers)


def score_discovered_model(model_name: str) -> tuple:
    """為動態探索到的 Gemini 文字模型排序：優先新版、穩定版、支援免費層之 Flash / Hydrogen 系列。"""
    m = model_name.lower()
    ver_match = re.search(r"gemini-(\d+)(?:\.(\d+))?", m)
    major = int(ver_match.group(1)) if ver_match else 0
    minor = int(ver_match.group(2)) if (ver_match and ver_match.group(2)) else 0
    is_stable = 0 if any(tag in m for tag in ("exp", "preview", "alpha", "beta")) else 1
    if "flash-lite" in m:
        family_rank = 2
    elif "flash" in m or "hydrogen" in m:
        family_rank = 3
    elif any(k in m for k in ("pro", "helium", "carbon", "neon")):
        family_rank = 1
    else:
        family_rank = 0
    return (major, minor, is_stable, family_rank, m)


def discover_available_models(client) -> list:
    """使用使用者的 BYOK Client 動態查詢當下支援 generateContent 的現役 Gemini 文字模型。"""
    discovered = []
    try:
        for m in client.models.list():
            raw_name = getattr(m, "name", "") or ""
            model_id = normalize_model_name(raw_name)
            model_lower = model_id.lower()
            if not model_lower.startswith("gemini-"):
                continue
            if any(bad in model_lower for bad in EXCLUDED_MODEL_KEYWORDS):
                continue
            actions = (
                getattr(m, "supported_actions", None)
                or getattr(m, "supported_generation_methods", None)
                or []
            )
            if actions and not any("generatecontent" in str(a).lower() for a in actions):
                continue
            discovered.append(model_id)
    except Exception:
        return []
    unique = list(dict.fromkeys(discovered))
    unique.sort(key=score_discovered_model, reverse=True)
    return unique


def extract_response_text(response) -> str:
    """安全提取模型回傳文字，防禦空候選或安全過濾器攔截導致的崩潰。"""
    try:
        text = getattr(response, "text", None)
    except Exception:
        text = None
    if text and str(text).strip():
        return str(text)

    candidates = getattr(response, "candidates", None) or []
    parts_text = []
    for cand in candidates:
        content = getattr(cand, "content", None)
        parts = getattr(content, "parts", None) or []
        for part in parts:
            p_text = getattr(part, "text", None)
            if p_text:
                parts_text.append(str(p_text))
    joined = "\n".join(parts_text).strip()
    if joined:
        return joined
    raise ValueError("EMPTY_OR_BLOCKED_RESPONSE")


def _build_generate_config(system_instruction=None, response_mime_type=None):
    config_kwargs = {}
    if system_instruction:
        config_kwargs["system_instruction"] = system_instruction
    if response_mime_type:
        config_kwargs["response_mime_type"] = response_mime_type
    return types.GenerateContentConfig(**config_kwargs) if config_kwargs else None


def call_gemini_with_cascade(
    client,
    primary_model_name: str,
    prompt: str,
    system_instruction: str = None,
    response_mime_type: str = None,
    fallback_chain=None,
):
    """
    零死角雙層備援引擎：
    1. 第一層：依序嘗試 [主選模型] + 靜態現役備援鏈（遇 404/429/503 自動降級）。
    2. 第二層：若靜態鏈全數失敗，呼叫使用者自己的 BYOK Key 動態探索可用模型並重試。
    3. 憑證無效 / 地區封鎖立即熔斷（Fail-Fast），不浪費重試時間。
    回傳: (response_text, used_model_name, fallback_triggered)
    """
    chain = list(fallback_chain) if fallback_chain is not None else list(CASCADE_FALLBACK_CHAIN)
    primary_clean = normalize_model_name(primary_model_name)
    models_to_try = [primary_clean]
    for m in chain:
        m_clean = normalize_model_name(m)
        if m_clean and m_clean not in models_to_try:
            models_to_try.append(m_clean)

    tried = set()
    last_err = None

    def _try_model(model_name: str):
        config = _build_generate_config(
            system_instruction=system_instruction,
            response_mime_type=response_mime_type,
        )
        try:
            resp = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=config,
            )
            return extract_response_text(resp)
        except Exception as inner_err:
            if response_mime_type and is_json_mode_unsupported_error(str(inner_err).lower()):
                fallback_cfg = _build_generate_config(
                    system_instruction=system_instruction,
                    response_mime_type=None,
                )
                resp = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=fallback_cfg,
                )
                return extract_response_text(resp)
            raise

    # 第一層：靜態主力 + 級聯備援鏈
    for idx, model_name in enumerate(models_to_try):
        tried.add(model_name)
        try:
            text = _try_model(model_name)
            return text, model_name, (idx > 0)
        except Exception as e:
            last_err = e
            err_lower = str(e).lower()
            if is_cascade_retryable_error(err_lower):
                continue
            raise

    # 第二層：終極動態模型探索（因應 Google 未來任意新舊模型更迭）
    dynamic_models = [m for m in discover_available_models(client) if m not in tried][:4]
    for model_name in dynamic_models:
        tried.add(model_name)
        try:
            text = _try_model(model_name)
            return text, model_name, True
        except Exception as e:
            last_err = e
            err_lower = str(e).lower()
            if is_cascade_retryable_error(err_lower):
                continue
            raise

    raise last_err


def _unique_fields(pairs):
    out = {}
    for key, value in pairs:
        if not key.strip() or key.strip() in out or "\n" in key or "\r" in key:
            raise ValueError("JSON_FORMAT_ERROR")
        out[key.strip()] = value
    return out


def _invalid_number(value):
    raise ValueError("JSON_FORMAT_ERROR")


def clean_and_parse_json(raw_text: str) -> dict:
    """穩健型 JSON 解析器：自動剝離 Markdown 標籤、處理控制字元與尾隨逗號。"""
    text = (raw_text or "").strip()
    fence_match = re.fullmatch(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        parsed = json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
        if isinstance(parsed, dict):
            json.dumps(parsed, allow_nan=False)
            return parsed
    except (ValueError, RecursionError):
        pass
    raise ValueError("JSON_FORMAT_ERROR")


def parse_score(raw_score, default=None):
    """安全解析戰鬥力分數，相容整數、浮點數與字串（如 '85/100'），並鉗制於 0~100。"""
    if isinstance(raw_score, bool):
        return default
    if isinstance(raw_score, (int, float)):
        return max(0, min(100, int(round(raw_score))))
    if isinstance(raw_score, str):
        match = re.search(r"-?\d+(?:\.\d+)?", raw_score)
        if match:
            try:
                return max(0, min(100, int(round(float(match.group(0))))))
            except (ValueError, OverflowError):
                pass
    return default


def format_prompt_field_value(value) -> str:
    """完整複製、單項複製和 Markdown 的唯一正規化函式。"""
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join("- " + item.replace("\n", "\n  ")
                         for val in value if (item := format_prompt_field_value(val)))
    if isinstance(value, dict):
        return "\n".join("- **" + str(key) + "**: " + item.replace("\n", "\n  ")
                         for key, val in value.items() if (item := format_prompt_field_value(val)))
    text = str(value).strip()
    return "" if text.lower() == "null" else text


def format_structured_prompt_text(opt_data: dict) -> str:
    """將結構化拆解組裝為可直接一鍵複製貼上的完整究極咒語。"""
    if not isinstance(opt_data, dict):
        return ""
    blocks = []
    for key, value in opt_data.items():
        section_text = format_prompt_field_value(value)
        if section_text:
            blocks.append(f"【{key}】\n{section_text}")
    return "\n\n".join(blocks).strip()


def synthesize_markdown_from_prompt(opt_data: dict) -> str:
    """Markdown 必須從同一份結構化內容合成，不信任模型額外輸出。"""
    if not isinstance(opt_data, dict):
        return ""
    return "\n\n".join(f"## {key}\n{text}"
                       for key, value in opt_data.items()
                       if (text := format_prompt_field_value(value))).strip()


def normalize_compiled_result(data: dict) -> dict:
    """將模型回傳的 JSON 正規化為前端絕對不會白屏崩潰的標準結構。"""
    if not isinstance(data, dict):
        data = {}

    opt_raw = data.get("optimized_prompt")
    opt_prompt = opt_raw if isinstance(opt_raw, dict) else {}

    diag_raw = data.get("diagnostics")
    diagnostics = []
    if isinstance(diag_raw, list):
        for item in diag_raw:
            if isinstance(item, dict):
                diagnostics.append(
                    {
                        "roast": str(item.get("roast") or ""),
                        "guide": str(item.get("guide") or ""),
                    }
                )
            elif item is not None:
                diagnostics.append({"roast": str(item), "guide": ""})

    scorecard_raw = data.get("scorecard")
    scorecard_dict = scorecard_raw if isinstance(scorecard_raw, dict) else {}
    scorecard = {
        "score": parse_score(scorecard_dict.get("score")),
        "evaluation": str(scorecard_dict.get("evaluation") or ""),
    }

    summary = str(data.get("summary") or "")
    markdown_export = synthesize_markdown_from_prompt(opt_prompt)

    return {
        "optimized_prompt": opt_prompt,
        "diagnostics": diagnostics,
        "scorecard": scorecard,
        "summary": summary,
        "markdown_export": markdown_export,
    }


def checked_prompt(data):
    """G1 check the source, G2 rebuild both views, G3 recheck a serialized copy."""
    if not isinstance(data, dict) or not isinstance(data.get("optimized_prompt"), dict):
        raise ValueError("JSON_FORMAT_ERROR")
    clean = normalize_compiled_result(data)
    content = clean["optimized_prompt"]
    text = format_structured_prompt_text(content)
    if not text:
        raise ValueError("JSON_FORMAT_ERROR")
    cloned = json.loads(json.dumps(clean, ensure_ascii=False, allow_nan=False))
    sections = [(k, format_prompt_field_value(v)) for k, v in cloned["optimized_prompt"].items()]
    expected = "\n\n".join(f"## {k}\n{v}" for k, v in sections if v)
    if expected != clean["markdown_export"] or text != format_structured_prompt_text(cloned["optimized_prompt"]):
        raise ValueError("JSON_FORMAT_ERROR")
    return cloned


def format_friendly_error(err: Exception) -> str:
    """統一友善錯誤訊息分類器（供編譯引擎與真實召喚共用）。"""
    raw = str(err)
    err_lower = raw.lower()
    if is_location_error(err_lower):
        return "🌍 目前所在地區或網路節點受 Google AI Studio 地區限制，請確認連線地區設定後再試。"
    if is_invalid_key_error(err_lower):
        return "🔑 Google Gemini API Key 無效或已停用，請檢查左側輸入的 Key（開頭應為 AIza...，且勿包含多餘字元）！"
    if any(k in err_lower for k in ("429", "quota", "resource_exhausted", "rate limit")):
        return "🛑 服務回覆限流或配額不足。請先核對用量與方案，這個訊息無法判定免費額度。"
    if "empty_or_blocked_response" in err_lower or "safety" in err_lower:
        return "🛡️ 回應內容被模型安全機制攔截或輸出為空，請微調原始指令措辭後重試。"
    if "json" in err_lower:
        return "🧩 模型輸出格式解析異常，請再次點擊「詠唱」重試！"
    if any(k in err_lower for k in ("404", "not found", "no longer available", "deprecated")):
        return "📡 所選與備援模型端點皆暫時無法存取，建議先點擊左側「🩺 查詢模型清單（不生成內容）」確認此 Key 的可用模型！"
    return "⚠️ 請求未完成。請確認服務狀態與模型權限。為保護資料，已隱藏原始錯誤。"


# ==========================================
# 1. Streamlit 頁面初始化與 Supabase 連線（含 Session 還原）
# ==========================================
st.set_page_config(page_title="咒語魔法書 2.0 Prompt Guidebook", page_icon="✨", layout="wide")

def _reset_generation():
    st.session_state["allow_generation"] = False


def _end_local_session():
    for name in ("supabase_session", "user", "compiled_result", "compiled_engine",
                 "execution_result", "execution_engine", "input_stamp"):
        st.session_state.pop(name, None)
    # Force keyed widgets to clear their client-side values before rendering.
    for name in ("draft_text", "review_json", "provider_key"):
        st.session_state[name] = ""
    _reset_generation()


def _accept_session(result, expected_id=None):
    session = getattr(result, "session", None)
    user = getattr(result, "user", None) or getattr(session, "user", None)
    owner = getattr(user, "id", None)
    if (not owner or (expected_id is not None and owner != expected_id)
            or getattr(getattr(session, "user", None), "id", owner) != owner
            or not getattr(session, "access_token", None)
            or not getattr(session, "refresh_token", None)):
        raise ValueError("INCOMPLETE_SESSION")
    st.session_state["user"] = user
    st.session_state["supabase_session"] = {
        "access_token": session.access_token,
        "refresh_token": session.refresh_token,
    }


supabase_connected = False
supabase = None
try:
    from supabase import create_client, Client

    SUPABASE_URL = st.secrets.get("SUPABASE_URL", "")
    SUPABASE_KEY = st.secrets.get("SUPABASE_KEY", "")
    if SUPABASE_URL and SUPABASE_KEY:
        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
        supabase_connected = True
except Exception:
    supabase_connected = False
    supabase = None

if "user" in st.session_state or "supabase_session" in st.session_state:
    try:
        saved = st.session_state["supabase_session"]
        owner_id = st.session_state["user"].id
        if not (supabase_connected and owner_id and saved["access_token"] and saved["refresh_token"]):
            raise ValueError("INCOMPLETE_SESSION")
        restored = supabase.auth.set_session(saved["access_token"], saved["refresh_token"])
        _accept_session(restored, expected_id=owner_id)
    except Exception:
        _end_local_session()
        st.warning("雲端帳戶連線中斷，已關閉歷史並清除本頁私人資料。請重新登入。")


# ==========================================
# 2. 頁面標題與說明
# ==========================================
st.title("✨ 咒語魔法書 2.0 Prompt Guidebook")
st.caption(f"🚀 正式對外發布版（v{APP_VERSION}）｜ Google Gemini 自備金鑰（BYOK）｜預設關閉模型生成")
st.markdown("將模糊的自然語言，一鍵轉譯為高精準度、無雜訊、具備結構化防呆機制的 AI 頂級指令提示詞。")

# ==========================================
# 3. 側邊欄：法師身份認證 ＆ BYOK 設定
# ==========================================
with st.sidebar:
    st.header("👤 法師身份認證")
    if supabase_connected and supabase is not None:
        if "user" not in st.session_state:
            st.info("雲端歷史｜尚未登入。請使用魔法書的 Email 與密碼。Google API Key 只用於模型，無法登入「我的魔法迴廊」。")

            auth_mode = st.radio("選擇操作", ["🔓 登入", "📝 註冊新帳號"], horizontal=True)
            email = st.text_input("輸入 Email").strip()
            password = st.text_input("輸入密碼 (至少 6 位數)", type="password")

            if st.button("🚀 確認送出", use_container_width=True, type="primary"):
                if not email or not password:
                    st.warning("請填寫 Email 與密碼！")
                elif len(password) < 6:
                    st.warning("密碼必須至少 6 個字元！")
                else:
                    with st.spinner("連線至雲端金庫中..."):
                        try:
                            if auth_mode == "📝 註冊新帳號":
                                res = supabase.auth.sign_up({"email": email, "password": password})
                                if res.user and res.session:
                                    _accept_session(res)
                                    _reset_generation()
                                    st.success("註冊並登入成功！魔法迴廊已開啟。")
                                    st.rerun()
                                elif res.user:
                                    st.info("📧 註冊申請已送出！請先至您的信箱點擊驗證連結，再切換至「🔓 登入」。")
                            else:
                                res = supabase.auth.sign_in_with_password({"email": email, "password": password})
                                if res.user and res.session:
                                    _accept_session(res)
                                    _reset_generation()
                                    st.success("登入成功！魔法迴廊已開啟。")
                                    st.rerun()
                                else:
                                    st.error("登入未完成，尚未開啟雲端歷史。")
                        except Exception as e:
                            err_msg = str(e)
                            if "already registered" in err_msg.lower():
                                st.error("此 Email 已經註冊過囉，請切換至「登入」模式。")
                            elif "invalid login credentials" in err_msg.lower():
                                st.error("Email 或密碼錯誤，請重新確認！")
                            elif "email not confirmed" in err_msg.lower():
                                st.error("📧 此帳號尚未完成信箱驗證，請先至信箱點擊驗證連結！")
                            else:
                                st.error("雲端驗證未完成。請核對原帳戶或稍後再試。")
        else:
            st.success(f"✅ 已登入法師：\n{st.session_state['user'].email}")
            st.caption("登出會清除本頁的金鑰、草稿和結果，請先下載。")
            if st.button("🚪 登出帳號", use_container_width=True):
                try:
                    supabase.auth.sign_out()
                except Exception:
                    st.session_state["logout_unconfirmed"] = True
                _end_local_session()
                st.rerun()
    else:
        st.info("🌐 **純 BYOK 訪客模式**\n\n無需註冊即可直接詠唱！提示詞結果保存在當前會話中。")

    st.divider()

    if st.session_state.pop("logout_unconfirmed", False):
        st.warning("已清除本頁工作階段。雲端登出未獲確認。")
    st.header("⚙️ 魔法書後端設定 (BYOK)")
    raw_api_key = st.text_input("🔑 輸入你的魔力來源 (Google Gemini API Key)", type="password", key="provider_key", on_change=_reset_generation)
    api_key = sanitize_api_key(raw_api_key)
    st.caption("模型金鑰｜已填入。可另查模型清單，無法據此判定費用。" if api_key
               else "模型金鑰｜未填入。檢查 JSON、匯出及登入歷史都不需要金鑰。")
    st.markdown("[Google AI Studio 金鑰管理](https://aistudio.google.com/app/apikey)")

    if st.button("🩺 查詢模型清單（不生成內容）", use_container_width=True):
        if not api_key:
            st.warning("請先在上方輸入 Google Gemini API Key！")
        else:
            with st.spinner("正在連線 Google AI Studio 檢測可用模型..."):
                try:
                    diag_client = genai.Client(api_key=api_key)
                    avail_models = discover_available_models(diag_client)
                    if avail_models:
                        st.success(f"已讀取模型清單，共 {len(avail_models)} 個文字模型。未測試生成或帳戶登入。")
                        st.caption("推薦優先可用：" + "、".join(avail_models[:5]))
                    else:
                        st.warning("無法確認可用模型。已停止檢查，未送出生成請求。")
                except Exception:
                    st.error("未能取得模型清單。未送出生成請求。")

    consent = st.checkbox("我了解可能產生費用，允許本次工作階段使用模型生成",
                          value=False, key="allow_generation", disabled=not api_key)
    generation_enabled = bool(api_key and consent)
    if generation_enabled:
        st.warning("生成已啟用。點擊編譯或執行會送出內容，並可能重試或切換模型。")
    else:
        st.caption("費用防護｜模型生成已關閉。可直接檢查既有 JSON。")

    with st.expander("🦠 草履蟲指南：取得魔力來源"):
        st.markdown(
            """
            **只要 30 秒，超無腦 4 步驟：**
            1. 點擊上方的 **「👉 點我前往...」** 連結。
            2. 勾選同意條款，並用 Google 帳號登入。
            3. 點擊藍色按鈕 **「Get API key」** ➡️ **「Create API key」**。
            4. 複製 `AIza...` 開頭的字串，貼回上方框框中！
            金鑰保留在目前工作階段。請勿貼入提示詞或匯出檔。
            """
        )

    st.divider()
    st.subheader("📡 模型雷達 (Model Radar)")

    model_choice_label = st.selectbox(
        "選擇 AI 施法引擎",
        options=list(MODEL_RADAR.keys()),
        index=0,
    )
    selected_model_info = MODEL_RADAR[model_choice_label]
    actual_model_name = selected_model_info["model"]
    st.caption(f"ℹ️ {selected_model_info['desc']}（內建多層級聯＋動態模型自動容錯）")

# ==========================================
# 4. 主畫面：💡 快速靈感庫 (懶人無腦版)
# ==========================================
st.markdown("### 💡 快速靈感模板 (懶人無腦版)")
st.markdown("不想努力了？點擊下方按鈕，直接套用草稿並修改括號內容：")

if "draft_text" not in st.session_state:
    st.session_state.draft_text = ""


def set_template(template_str: str):
    st.session_state.draft_text = template_str


col1, col2, col3, col4 = st.columns(4)
with col1:
    st.button(
        "🤝 商務溝通",
        use_container_width=True,
        on_click=set_template,
        args=(
            "我要寫一封信給 [填入:客戶/老闆名稱]，告知他們 [填入:專案延遲/預算追加] 的情況，請幫我加上合理的解釋與補救措施，語氣要委婉但專業。",
        ),
    )
with col2:
    st.button(
        "📢 社群行銷",
        use_container_width=True,
        on_click=set_template,
        args=(
            "幫我寫一篇關於 [填入:產品/活動名稱] 的 [填入:IG/FB] 貼文，目標客群是 [填入:年輕上班族/學生]，風格要幽默活潑，並包含行動呼籲。",
        ),
    )
with col3:
    st.button(
        "💻 程式除錯",
        use_container_width=True,
        on_click=set_template,
        args=(
            "我正在用 [填入:Python/JavaScript] 開發，這段程式碼一直報錯 [填入:錯誤訊息]。請幫我找出根本原因，並提供修改後的完整程式碼。",
        ),
    )
with col4:
    st.button(
        "🧠 企劃發想",
        use_container_width=True,
        on_click=set_template,
        args=(
            "我是 [填入:行銷/專案經理]，請幫我發想 3 個關於 [填入:節慶行銷/新功能推廣] 的創新提案，需包含目標、執行步驟與預期效益。",
        ),
    )

# ==========================================
# 5. 主畫面：使用者輸入區
# ==========================================
st.subheader("📝 自行輸入指令 (新手上路版)")
original_prompt = st.text_area(
    "請盡情傾吐你的需求（就算是結巴的白話文也行），魔法書會自動幫你轉譯：",
    height=150,
    placeholder="例如：我來不及交報告，幫我寫一封文情並茂的信。",
    key="draft_text",
)

visual_choice = st.radio(
    "🎯 期望的最終視覺呈現",
    options=[
        "📝 結構化提示詞版型 (預設)",
        "📊 簡易 結構化表格 (適合比較、數據)",
        "🗺️ 簡易 流程圖/心智圖 (Mermaid 視覺圖表)",
    ],
    horizontal=True,
)

# ==========================================
# 6. 編譯引擎執行邏輯（隔離 Client + 零死角容錯）
# ==========================================
def _invalidate():
    for key in ("compiled_result", "compiled_engine", "execution_result", "execution_engine", "input_stamp"):
        st.session_state.pop(key, None)


with st.expander("三道審查｜檢查既有 JSON，無須呼叫模型"):
    offline_json = st.text_area("貼上含 optimized_prompt 的完整 JSON", key="review_json")
    if st.button("檢查並重建 Markdown"):
        _invalidate()
        try:
            tested = checked_prompt(clean_and_parse_json(offline_json))
        except (ValueError, RecursionError, TypeError):
            st.error("已攔截。請檢查重複欄位、空白內容及 JSON 格式。")
        else:
            st.session_state["compiled_result"] = tested
            st.session_state["compiled_engine"] = "既有 JSON 校驗"
            st.session_state["input_stamp"] = (original_prompt, visual_choice, actual_model_name, offline_json)

stamp = (original_prompt, visual_choice, actual_model_name, offline_json)
if "compiled_result" in st.session_state and st.session_state.get("input_stamp") != stamp:
    _invalidate()
    st.info("輸入已變更，舊成果已停止供應。請重新檢查或編譯。")

if st.button("✨ 詠唱！一鍵編譯與優化", type="primary", disabled=not generation_enabled) and generation_enabled:
    _invalidate()
    if not api_key:
        st.error("🔑 請先在左側邊欄輸入 Google Gemini API Key（注入魔力）！")
    elif not original_prompt.strip():
        st.warning("請輸入你的原始指令！")
    else:
        st.session_state.pop("execution_result", None)
        st.session_state.pop("execution_engine", None)

        combined_prompt = f"【使用者原始需求】\n{original_prompt}\n\n【使用者期望的視覺呈現】\n{visual_choice}"
        display_engine_name = re.split(r"[🥇⚡🛡️🔄🧠(]", model_choice_label)[0].strip()

        with st.spinner(f"魔法書正在詠唱轉譯中（使用引擎：{display_engine_name}），請稍候..."):
            try:
                client = genai.Client(api_key=api_key)
                raw_text, used_model, fell_back = call_gemini_with_cascade(
                    client=client,
                    primary_model_name=actual_model_name,
                    prompt=combined_prompt,
                    system_instruction=META_PROMPT,
                    response_mime_type="application/json",
                )
                if fell_back:
                    st.toast(f"🪄 原選定引擎暫時不可用，已自動安全切換至 {used_model} 完成詠唱！", icon="🛡️")

                compiled_json = checked_prompt(clean_and_parse_json(raw_text))
                st.session_state["input_stamp"] = stamp
                st.session_state["compiled_result"] = compiled_json
                st.session_state["compiled_engine"] = used_model

                # 🛡️ SaaS 資料庫儲存機制（若有 Supabase 連線與已登入法師）
                if supabase_connected and supabase is not None and "user" in st.session_state:
                    try:
                        db_payload = {
                            "user_id": st.session_state["user"].id,
                            "prompt_data": compiled_json,
                        }
                        supabase.table("prompt_history").insert(db_payload).execute()
                    except Exception:
                        st.warning("雲端備份未完成，請保留本機下載。")

                st.success(f"✨ 咒語編譯完成！（實際引擎：`{used_model}`）")
                st.balloons()
            except Exception as e:
                st.error(format_friendly_error(e))

# ==========================================
# 7. UI 頁籤渲染
# ==========================================
if "compiled_result" in st.session_state or ("user" in st.session_state):
    if "compiled_result" in st.session_state:
        tabs = st.tabs(
            ["✨ 究極咒語", "🧪 惡魔低語", "📊 戰鬥力分數卡", "📝 施法日誌", "📦 無腦打包", "🚀 真實召喚", "🗂️ 我的魔法迴廊"]
        )
        try:
            result_data = checked_prompt(st.session_state["compiled_result"])
        except (ValueError, TypeError, RecursionError):
            _invalidate()
            st.error("目前版本未通過重測，已攔截複製、匯出及執行。")
            st.stop()
        st.caption("G1 來源結構 ✓　G2 同源重建 ✓　G3 匯出一致 ✓　內容仍須人工確認")
        compiled_engine = st.session_state.get("compiled_engine", actual_model_name)

        with tabs[0]:
            st.markdown("### 結構化拆解")
            st.caption(f"⚡ 編譯引擎：`{compiled_engine}` ｜ 💡 點選下方區塊右上角 📋 複製符號即可一鍵複製貼上")
            opt_data = result_data["optimized_prompt"]
            structured_copy_text = format_structured_prompt_text(opt_data)
            if structured_copy_text:
                st.code(structured_copy_text, language="markdown", wrap_lines=True)
                with st.expander("🧩 逐項分欄檢視與單項複製（可個別點擊右上角複製符號）", expanded=False):
                    for key, value in opt_data.items():
                        section_text = format_prompt_field_value(value)
                        if section_text:
                            st.markdown(f"**【{key}】**")
                            st.code(section_text, language="markdown", wrap_lines=True)
            else:
                st.info("本次編譯未回傳結構化拆解內容。")

        with tabs[1]:
            st.markdown("### 天使與惡魔的指導")
            diagnostics = result_data["diagnostics"]
            if not diagnostics:
                st.info("本次編譯未回傳額外診斷項目。")
            for i, diag in enumerate(diagnostics, 1):
                with st.expander(f"診斷重點 {i}", expanded=True):
                    st.markdown(f"**{diag.get('roast', '')}**")
                    st.markdown(f"*{diag.get('guide', '')}*")

        with tabs[2]:
            scorecard = result_data["scorecard"]
            clamped_score = parse_score(scorecard.get("score"))
            if clamped_score is None:
                st.caption("此版本未提供有效評分。")
            else:
                st.metric(label="原指令戰鬥力", value=f"{clamped_score} / 100")
                st.progress(clamped_score / 100)
            st.info(scorecard.get("evaluation", "") or "尚無評語。")

        with tabs[3]:
            st.write(result_data["summary"] or "尚無施法摘要。")

        with tabs[4]:
            export_content = result_data["markdown_export"]
            st.code(export_content, language="markdown", wrap_lines=True)
            st.download_button(
                label="📥 一鍵下載 Markdown 提示詞檔 (.md)",
                data=export_content,
                file_name="prompt_guidebook_optimized.md",
                mime="text/markdown",
                use_container_width=True,
            )

        with tabs[5]:
            st.markdown("### 🏃 即刻驗證召喚效果")
            if st.button("🚀 立即執行究極咒語", type="secondary", disabled=not generation_enabled) and generation_enabled:
                if not api_key:
                    st.error("🔑 請先在左側邊欄輸入 Google Gemini API Key！")
                elif not result_data["markdown_export"].strip():
                    st.warning("目前沒有可執行的究極咒語，請先點擊「詠唱」產生指令。")
                else:
                    with st.spinner("AI 正在召喚，請稍候..."):
                        try:
                            st.session_state.pop("execution_result", None)
                            final_prompt = checked_prompt(result_data)["markdown_export"]
                            execute_prompt = (
                                final_prompt
                                + "\n\n【防呆】：直接輸出 Markdown 與 ```mermaid 程式碼，絕對不要包裝在 JSON 裡！"
                            )
                            exec_client = genai.Client(api_key=api_key)
                            exec_text, used_exec_model, exec_fell_back = call_gemini_with_cascade(
                                client=exec_client,
                                primary_model_name=actual_model_name,
                                prompt=execute_prompt,
                            )
                            if exec_fell_back:
                                st.toast(
                                    f"🪄 原選定引擎暫時不可用，召喚已自動安全切換至 {used_exec_model} 執行！",
                                    icon="🛡️",
                                )
                            if not isinstance(exec_text, str) or not exec_text.strip():
                                raise ValueError("EMPTY_RESPONSE")
                            st.session_state["execution_result"] = exec_text
                            st.session_state["execution_engine"] = used_exec_model
                        except Exception as ex:
                            st.error(format_friendly_error(ex))

            if "execution_result" in st.session_state:
                st.divider()
                if st.session_state.get("execution_engine"):
                    st.caption(f"⚡ 召喚引擎：`{st.session_state['execution_engine']}`")
                st.markdown(st.session_state["execution_result"])

        history_tab = tabs[6]
    else:
        history_tab = st.tabs(["🗂️ 我的魔法迴廊"])[0]

    with history_tab:
        st.markdown("### 🗂️ 我的專屬魔法迴廊")
        st.caption("雲端歷史只顯示帳戶的備份。檢查既有 JSON 不會新增雲端紀錄。")

        if not supabase_connected or supabase is None:
            st.info("ℹ️ 目前處於純 BYOK 訪客模式，歷史紀錄未連結至雲端資料庫。")
        elif "user" not in st.session_state:
            st.info("目前為訪客。請在側欄「法師身份認證」使用 Email 與密碼登入。此處不使用 Google API Key。")
        else:
            if st.button("🔄 刷新迴廊"):
                st.rerun()

            try:
                history = (
                    supabase.table("prompt_history")
                    .select("user_id,created_at,prompt_data")
                    .eq("user_id", st.session_state["user"].id)
                    .order("created_at", desc=True)
                    .limit(50)
                    .execute()
                )
                if not isinstance(history.data, list) or any(
                    not isinstance(row, dict) or row.get("user_id") != st.session_state["user"].id
                    for row in history.data
                ):
                    raise ValueError("UNVERIFIED_HISTORY")
                if not history.data:
                    st.info("目前迴廊空空如也，快去詠唱你的第一個咒語吧！")
                else:
                    for record in history.data:
                        created_raw = str(record.get("created_at") or "")
                        created_time = created_raw[:16].replace("T", " ") if created_raw else "未知時間"
                        try:
                            p_data = checked_prompt(record.get("prompt_data") or {})
                        except (ValueError, TypeError, RecursionError):
                            st.warning("本筆歷史紀錄缺少有效結構，已略過。")
                            continue
                        task_name = str(p_data["optimized_prompt"].get("Task") or "未命名任務")
                        with st.expander(f"🕰️ {created_time} | {task_name[:30]}...", expanded=False):
                            st.code(p_data["markdown_export"] or "無匯出資料", language="markdown")
            except Exception:
                st.error("無法驗證本次雲端歷史，已停止顯示。請刷新或重新登入。")
