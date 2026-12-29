import os
import json
import re
import time
from google import genai


def _extract_json_array(raw_text: str):
    """Gemini ke jawab se surakshit roop se JSON array nikalta hai."""
    text = (raw_text or "").strip()
    try:
        data = json.loads(text)
        if isinstance(data, list) and len(data) > 0:
            return data
    except Exception:
        pass

    match = re.search(r"\[.*\]", text, re.DOTALL)
    if match:
        data = json.loads(match.group(0))
        if isinstance(data, list) and len(data) > 0:
            return data

    raise ValueError("Gemini se sahi JSON scene data nahi mil paya.")


def _get_client():
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY set nahi hai. Kripya Render Environment Variables mein ise jodein.")
    return genai.Client(api_key=api_key)


def generate_full_script(topic: str) -> str:
    """Topic se lagbhag 2 minute ki Hindi script banata hai (user review/edit ke liye)."""
    client = _get_client()
    prompt = f"""
विषय: {topic}
लगभग 2 मिनट की हिंदी डॉक्यूमेंट्री वीडियो के लिए एक दमदार, रोचक और स्पष्ट हिंदी स्क्रिप्ट लिखो।
लगभग 240 से 280 शब्दों में रखो। कोई markdown, heading या special symbols मत डालो—केवल बोलने वाला शुद्ध हिंदी टेक्स्ट लिखो।
"""
    last_err = None
    for attempt in range(3):
        try:
            resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
            )
            script = (resp.text or "").strip()
            if len(script) > 30:
                return script
            raise ValueError("Script bahut chhoti mili.")
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"Script banane mein error: {last_err}")


def split_script_to_scenes(script_text: str, aspect_ratio: str = "16:9"):
    """Kisi bhi Hindi script ko har 5-6 second (12-16 shabd) ke chhote scenes mein baant-ta hai."""
    client = _get_client()
    ratio_hint = "16:9 widescreen" if aspect_ratio == "16:9" else "9:16 vertical portrait"

    prompt = f"""
नीचे दी गई हिंदी स्क्रिप्ट को छोटे-छोटे सीन में बाँटो ताकि हर सीन बोलने में लगभग 5 से 6 सेकंड का हो (लगभग 12 से 16 शब्द प्रति सीन)।
पूरी स्क्रिप्ट को बिना कोई वाक्य छोड़े क्रम से बाँटो।
केवल एक वैध JSON array लौटाओ (कोई markdown या extra text नहीं)।
हर ऑब्जेक्ट में ठीक ये 2 keys होनी चाहिए:
- "narration": उस 5-6 सेकंड वाले हिस्से का शुद्ध हिंदी टेक्स्ट।
- "image_prompt": अंग्रेज़ी में उस सीन की प्रो-लेवल फोटो का स्पष्ट विवरण (cinematic epic art style, dramatic lighting, ultra detailed, {ratio_hint}, no text, no watermark)।

स्क्रिप्ट:
{script_text}
"""
    last_err = None
    for attempt in range(3):
        try:
            resp = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config={"response_mime_type": "application/json"},
            )
            scenes = _extract_json_array(resp.text)
            cleaned = []
            for s in scenes:
                narration = str(s.get("narration", "")).strip()
                img_prompt = str(s.get("image_prompt", "")).strip()
                if narration and img_prompt:
                    cleaned.append({"narration": narration, "image_prompt": img_prompt})
            if cleaned:
                return cleaned
            raise ValueError("Scenes khali mile.")
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"Script ko scenes mein baantne mein error: {last_err}")
