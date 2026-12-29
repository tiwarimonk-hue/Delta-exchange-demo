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

    # Agar jawab mein koi extra text ho to keval [...] wala hissa nikalen
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if match:
        data = json.loads(match.group(0))
        if isinstance(data, list) and len(data) > 0:
            return data

    raise ValueError("Gemini se sahi JSON scene data nahi mil paya.")


def generate_scenes(topic: str, num_scenes: int = 6):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY set nahi hai. Kripya Render ke Environment Variables mein ise jodein.")

    client = genai.Client(api_key=api_key)

    prompt = f"""
विषय: {topic}
लगभग 2 मिनट की हिंदी डॉक्यूमेंट्री वीडियो के लिए ठीक {num_scenes} सीन की स्क्रिप्ट बनाओ।
केवल एक वैध JSON array लौटाओ (कोई markdown या extra text नहीं)।
हर ऑब्जेक्ट में ठीक ये 2 keys होनी चाहिए:
- "narration": शुद्ध हिंदी में 30 से 40 शब्दों का बोलने वाला रोचक विवरण (सरल और स्पष्ट हिंदी, कोई special symbols नहीं)।
- "image_prompt": अंग्रेज़ी में उस सीन की फोटो का स्पष्ट विवरण (cinematic epic painting style, dramatic lighting, high detail, 16:9 widescreen, no text, no watermark)।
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
            for s in scenes[:num_scenes]:
                narration = str(s.get("narration", "")).strip()
                img_prompt = str(s.get("image_prompt", "")).strip()
                if narration and img_prompt:
                    cleaned.append({"narration": narration, "image_prompt": img_prompt})
            if cleaned:
                return cleaned
            raise ValueError("Script khali mili.")
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))

    raise RuntimeError(f"Script banane mein error: {last_err}")
