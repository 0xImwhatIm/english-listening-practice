import os
import json
import time
import socket
import datetime
import http.client
import urllib.request
import urllib.error

LESSONS_FILE = "lessons.json"

# 優先使用經 ListModels 與 generateContent 驗證可用的文字模型，並動態查詢其餘純文字 Flash 模型作為備援
PRIMARY_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-flash-lite-latest",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
]

EXCLUDED_MODEL_KEYWORDS = (
    "tts",
    "image",
    "audio",
    "transcribe",
    "omni",
    "nano-banana",
    "embedding",
    "aqa",
    "imagen",
    "veo",
    "lyria",
    "robotics",
    "computer-use",
    "live",
    "customtools",
    "deep-research",
    "gemini-2.0",
    "gemini-2.5",
)

RETRYABLE_HTTP_CODES = {500, 502, 503, 504}
RETRY_DELAYS_SECONDS = (5, 15)  # 初始嘗試 + 至少 2 次遞增間隔重試
REQUEST_TIMEOUT_SECONDS = 120


def build_prompt(existing_titles, week_num, today_str):
    return f"""你是一位台灣國中英語科專業教材編寫老師。請幫「國中七年級（國一）」學生設計一週的全新英聽與閱讀練習教材。
請避開以下已出過的標題：{', '.join(existing_titles)}
請從台灣國中生熟悉的生活情境（如：校園運動會、社團活動、夜市美食、搭捷運與公車、超商購物、週末河濱騎單車、段考準備、家庭旅遊、寵物與動物收容所等）挑選一個新鮮有趣的故事主題，並搭配一個國一核心文法（如：現在進行式、過去簡單式、頻率副詞、可數與不可數名詞、助動詞 can/may、未來式、祈使句等）。
程度規範：使用台灣教育部國中小基礎 1200 單字，英文短文約 85~115 字（約 5~7 句），具故事性與少年感。

請嚴格只輸出一段合法的 JSON 物件，格式如下：
{{
  "id": "week-{week_num}-{today_str}",
  "weekLabel": "Week {week_num} • [填入核心文法與主題簡稱]",
  "date": "{today_str}",
  "title": "[英文標題]",
  "articleZh": "[符合台灣國中生語感的繁體中文全文翻譯]",
  "grammarFocus": "[核心文法說明]",
  "article": "[85~115字的英文短文]",
  "vocabulary": [
    {{"word": "單字1", "kk": "[KK音標]", "pos": "詞性", "zh": "繁體中文解釋", "sentence": "包含該單字的簡單例句"}}
  ],
  "exercises": [
    {{"id": "w{week_num}-d1", "day": 1, "type": "Day 1｜聽力與大意理解", "isListening": true, "audioPrompt": "從文章擷取的關鍵句供朗讀", "q": "英文問題?", "options": ["選項A", "選項B", "選項C"], "answer": 0, "explanation": "繁體中文詳解"}},
    {{"id": "w{week_num}-d2", "day": 2, "type": "Day 2｜單字聽辨與填空", "isListening": true, "audioPrompt": "完整句子音檔", "q": "挖空句子 ______", "options": ["單字A", "單字B", "單字C"], "answer": 1, "explanation": "繁體中文詳解"}},
    {{"id": "w{week_num}-d3", "day": 3, "type": "Day 3｜核心文法檢測", "isListening": false, "audioPrompt": "", "q": "文法題目", "options": ["選項A", "選項B", "選項C"], "answer": 2, "explanation": "繁體中文詳解"}},
    {{"id": "w{week_num}-d4", "day": 4, "type": "Day 4｜細節聽力問答", "isListening": true, "audioPrompt": "文章細節句子", "q": "細節問題?", "options": ["選項A", "選項B", "選項C"], "answer": 0, "explanation": "繁體中文詳解"}},
    {{"id": "w{week_num}-d5", "day": 5, "type": "Day 5｜全週綜合挑戰", "isListening": false, "audioPrompt": "", "q": "綜合理解問題?", "options": ["選項A", "選項B", "選項C"], "answer": 1, "explanation": "繁體中文詳解"}}
  ]
}}
（注意：vocabulary 請提供 6 個核心單字）"""


def is_supported_text_flash_model(model_info):
    name = model_info.get("name", "").replace("models/", "")
    methods = model_info.get("supportedGenerationMethods", [])
    lowered = name.lower()
    if "generateContent" not in methods:
        return False
    if not lowered.startswith("gemini-") or "flash" not in lowered:
        return False
    return not any(keyword in lowered for keyword in EXCLUDED_MODEL_KEYWORDS)


def build_candidate_models(api_key):
    candidates = list(PRIMARY_MODELS)
    try:
        headers = {"x-goog-api-key": api_key}
        page_token = ""
        while True:
            list_url = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=100"
            if page_token:
                list_url += f"&pageToken={page_token}"
            req = urllib.request.Request(list_url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=20) as resp:
                m_data = json.loads(resp.read().decode("utf-8"))
            for m in m_data.get("models", []):
                if is_supported_text_flash_model(m):
                    name = m.get("name", "").replace("models/", "")
                    if name not in candidates:
                        candidates.append(name)
            page_token = m_data.get("nextPageToken", "")
            if not page_token:
                break
    except Exception as e:
        print(f"⚠️ 查詢可用模型清單略過: {type(e).__name__}: {e}")
    return candidates


def request_lesson_from_model(model_name, payload_bytes, api_key):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    total_attempts = 1 + len(RETRY_DELAYS_SECONDS)

    for attempt in range(1, total_attempts + 1):
        req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECONDS) as resp:
                res_data = json.loads(resp.read().decode("utf-8"))
                return res_data["candidates"][0]["content"]["parts"][0]["text"]
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            print(
                f"⚠️ 模型 {model_name} 第 {attempt}/{total_attempts} 次嘗試失敗 "
                f"(HTTP {e.code}): {err_body}"
            )
            if e.code in RETRYABLE_HTTP_CODES and attempt < total_attempts:
                delay = RETRY_DELAYS_SECONDS[attempt - 1]
                print(f"⏳ 遇到暫時性錯誤 HTTP {e.code}，{delay} 秒後重試 {model_name}...")
                time.sleep(delay)
                continue
            raise
        except (TimeoutError, socket.timeout, urllib.error.URLError, http.client.HTTPException) as e:
            print(
                f"⚠️ 模型 {model_name} 第 {attempt}/{total_attempts} 次嘗試逾時或連線異常 "
                f"({type(e).__name__}): {e}"
            )
            if attempt < total_attempts:
                delay = RETRY_DELAYS_SECONDS[attempt - 1]
                print(f"⏳ {delay} 秒後重試 {model_name}...")
                time.sleep(delay)
                continue
            raise


def main():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("❌ 找不到 GEMINI_API_KEY！請確認 GitHub Secrets 設定。")

    if os.path.exists(LESSONS_FILE):
        with open(LESSONS_FILE, "r", encoding="utf-8") as f:
            lessons = json.load(f)
    else:
        lessons = []

    existing_titles = [l.get("title", "") for l in lessons[:15]]
    week_num = len(lessons) + 1
    today_str = datetime.date.today().isoformat()
    prompt = build_prompt(existing_titles, week_num, today_str)

    candidate_models = build_candidate_models(api_key)
    print(f"ℹ️ 候選文字模型清單: {', '.join(candidate_models)}")

    payload_bytes = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }).encode("utf-8")

    new_lesson = None
    last_err = None

    for model_name in candidate_models:
        try:
            raw_text = request_lesson_from_model(model_name, payload_bytes, api_key)
            cleaned = raw_text.replace("```json", "").replace("```", "").strip()
            parsed = json.loads(cleaned)
            if not isinstance(parsed, dict) or not all(
                k in parsed for k in ("id", "weekLabel", "date", "title", "article", "vocabulary", "exercises")
            ):
                raise ValueError("回傳 JSON 缺少必要教材欄位")
            new_lesson = parsed
            print(f"✅ 使用模型 {model_name} 呼叫成功")
            break
        except (urllib.error.HTTPError, TimeoutError, socket.timeout, urllib.error.URLError, http.client.HTTPException) as e:
            last_err = e
        except Exception as e:
            print(f"⚠️ 模型 {model_name} 回傳內容解析失敗 ({type(e).__name__}): {e}")
            last_err = e

    if not new_lesson:
        raise RuntimeError(f"所有 Gemini 模型皆呼叫失敗: {last_err}")

    lessons.insert(0, new_lesson)

    with open(LESSONS_FILE, "w", encoding="utf-8") as f:
        json.dump(lessons, f, ensure_ascii=False, indent=2)

    print(f"🎉 成功生成最新教材：{new_lesson.get('weekLabel')} - {new_lesson.get('title')}")


if __name__ == "__main__":
    main()
