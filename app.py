import os
import gc
import subprocess
from fastapi import FastAPI, BackgroundTasks, UploadFile, File, Form
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from script_gen import generate_full_script, split_script_to_scenes, analyze_audio_to_scenes
from media_engine import (
    get_dimensions,
    generate_hf_image,
    make_audio,
    get_audio_duration,
    make_intro_card,
    make_animated_clip,
    concat_clips,
)

app = FastAPI()

WORK_DIR = "work"
FINAL_VIDEO = os.path.join(WORK_DIR, "final_video.mp4")
os.makedirs(WORK_DIR, exist_ok=True)

state = {
    "status": "idle",   # idle, running, done, error
    "progress": 0,
    "message": "तैयार। ऊपर टॉपिक, स्क्रिप्ट या अपनी ऑडियो डालें।",
}


class ScriptRequest(BaseModel):
    topic: str


class VideoRequest(BaseModel):
    script: str
    aspect_ratio: str = "16:9"
    resolution: str = "720p"
    brand_name: str = "MONK STORIES"


def set_status(message: str, progress: int = None, status: str = None):
    if message is not None:
        state["message"] = message
    if progress is not None:
        state["progress"] = progress
    if status is not None:
        state["status"] = status


def cleanup_work_dir():
    if not os.path.exists(WORK_DIR):
        os.makedirs(WORK_DIR, exist_ok=True)
        return
    for name in os.listdir(WORK_DIR):
        path = os.path.join(WORK_DIR, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except Exception:
            pass
    gc.collect()


def slice_audio_segment(src_audio: str, start: float, end: float, out_mp3: str):
    """Uploaded audio se sirf ek scene ka hissa kaat kar save karta hai."""
    dur = max(end - start, 0.5)
    cmd = [
        "ffmpeg", "-y", "-threads", "1",
        "-i", src_audio,
        "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
        "-c:a", "libmp3lame", "-b:a", "128k",
        out_mp3,
    ]
    subprocess.run(cmd, check=True, timeout=60)


async def build_video_job(script_text: str, aspect_ratio: str, resolution: str, brand_name: str):
    try:
        cleanup_work_dir()
        width, height = get_dimensions(aspect_ratio, resolution)

        set_status("स्क्रिप्ट को 5–6 सेकंड के छोटे सीन में बाँटा जा रहा है...", 8, "running")
        scenes = split_script_to_scenes(script_text, aspect_ratio=aspect_ratio)
        total = len(scenes)
        clip_files = []

        set_status(f"शुरुआत में {brand_name or 'MONK STORIES'} इंट्रो कार्ड जोड़ा जा रहा है...", 14)
        intro_p = os.path.join(WORK_DIR, "clip_intro.mp4")
        make_intro_card(brand_name, intro_p, width, height)
        clip_files.append(intro_p)

        for i, scene in enumerate(scenes):
            base_prog = 18 + int((i / total) * 70)
            img_p = os.path.join(WORK_DIR, f"img_{i}.png")
            aud_p = os.path.join(WORK_DIR, f"aud_{i}.mp3")
            clip_p = os.path.join(WORK_DIR, f"clip_{i}.mp4")

            set_status(f"सीन {i+1}/{total}: Hugging Face से हाई-क्वालिटी फोटो बनाई जा रही है...", base_prog)
            generate_hf_image(scene["image_prompt"], img_p, width, height)

            await make_audio(
                scene["narration"],
                aud_p,
                on_status=lambda msg, idx=i, tot=total: set_status(f"सीन {idx+1}/{tot}: {msg}"),
            )

            set_status(f"सीन {i+1}/{total}: ज़ूम, फेड, सबटाइटल और डस्टी इफेक्ट लगाया जा रहा है...", base_prog + int(35 / total))
            make_animated_clip(img_p, aud_p, clip_p, i, width, height, subtitle_text=scene["narration"])
            clip_files.append(clip_p)

            for tmp in (img_p, aud_p):
                if os.path.exists(tmp):
                    os.remove(tmp)
            gc.collect()

        set_status("सभी सीन को जोड़कर फाइनल वीडियो तैयार की जा रही है...", 92)
        concat_clips(clip_files, FINAL_VIDEO, WORK_DIR)

        for c in clip_files:
            if os.path.exists(c):
                os.remove(c)
        gc.collect()

        set_status("वीडियो तैयार है! नीचे से प्ले करें या डाउनलोड करें।", 100, "done")
    except Exception as e:
        set_status(f"एरर आया: {str(e)}", 0, "error")
        gc.collect()


def build_video_from_audio_job(uploaded_path: str, aspect_ratio: str, resolution: str, brand_name: str):
    try:
        width, height = get_dimensions(aspect_ratio, resolution)
        total_duration = get_audio_duration(uploaded_path)

        set_status("आपकी ऑडियो को सुनकर 5–6 सेकंड के सीन बनाए जा रहे हैं...", 10, "running")
        scenes = analyze_audio_to_scenes(uploaded_path, total_duration, aspect_ratio=aspect_ratio)
        total = len(scenes)
        clip_files = []

        set_status(f"शुरुआत में {brand_name or 'MONK STORIES'} इंट्रो कार्ड जोड़ा जा रहा है...", 16)
        intro_p = os.path.join(WORK_DIR, "clip_intro.mp4")
        make_intro_card(brand_name, intro_p, width, height)
        clip_files.append(intro_p)

        for i, scene in enumerate(scenes):
            base_prog = 20 + int((i / total) * 68)
            img_p = os.path.join(WORK_DIR, f"img_{i}.png")
            aud_p = os.path.join(WORK_DIR, f"aud_{i}.mp3")
            clip_p = os.path.join(WORK_DIR, f"clip_{i}.mp4")

            set_status(f"सीन {i+1}/{total}: Hugging Face से हाई-क्वालिटी फोटो बनाई जा रही है...", base_prog)
            generate_hf_image(scene["image_prompt"], img_p, width, height)

            set_status(f"सीन {i+1}/{total}: आपकी ऑडियो का हिस्सा काटा जा रहा है...", base_prog + int(20 / total))
            slice_audio_segment(uploaded_path, scene["start"], scene["end"], aud_p)

            set_status(f"सीन {i+1}/{total}: ज़ूम, फेड, सबटाइटल और डस्टी इफेक्ट लगाया जा रहा है...", base_prog + int(35 / total))
            make_animated_clip(img_p, aud_p, clip_p, i, width, height, subtitle_text=scene["narration"])
            clip_files.append(clip_p)

            for tmp in (img_p, aud_p):
                if os.path.exists(tmp):
                    os.remove(tmp)
            gc.collect()

        if os.path.exists(uploaded_path):
            os.remove(uploaded_path)

        set_status("सभी सीन को जोड़कर फाइनल वीडियो तैयार की जा रही है...", 92)
        concat_clips(clip_files, FINAL_VIDEO, WORK_DIR)

        for c in clip_files:
            if os.path.exists(c):
                os.remove(c)
        gc.collect()

        set_status("वीडियो तैयार है! नीचे से प्ले करें या डाउनलोड करें।", 100, "done")
    except Exception as e:
        set_status(f"एरर आया: {str(e)}", 0, "error")
        gc.collect()


@app.get("/", response_class=HTMLResponse)
def home():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.post("/generate-script")
def api_generate_script(req: ScriptRequest):
    topic = req.topic.strip()
    if not topic:
        return {"ok": False, "message": "कृपया पहले कोई टॉपिक लिखें या बोलें।"}
    try:
        script = generate_full_script(topic)
        return {"ok": True, "script": script}
    except Exception as e:
        return {"ok": False, "message": str(e)}


@app.post("/generate")
async def start_generation(req: VideoRequest, background_tasks: BackgroundTasks):
    script_text = req.script.strip()
    if not script_text:
        return {"ok": False, "message": "कृपया पहले स्क्रिप्ट लिखें या जनरेट करें।"}
    if state["status"] == "running":
        return {"ok": False, "message": "एक वीडियो पहले से बन रही है, कृपया पूरी होने दें।"}

    set_status("वीडियो बनाने की शुरुआत हो रही है...", 4, "running")
    background_tasks.add_task(
        build_video_job, script_text, req.aspect_ratio, req.resolution, req.brand_name
    )
    return {"ok": True}


@app.post("/generate-from-audio")
async def start_from_audio(
    background_tasks: BackgroundTasks,
    audio: UploadFile = File(...),
    aspect_ratio: str = Form("16:9"),
    resolution: str = Form("720p"),
    brand_name: str = Form("MONK STORIES"),
):
    if state["status"] == "running":
        return {"ok": False, "message": "एक वीडियो पहले से बन रही है, कृपया पूरी होने दें।"}

    cleanup_work_dir()
    ext = os.path.splitext(audio.filename or "voice.mp3")[1] or ".mp3"
    saved_path = os.path.join(WORK_DIR, f"uploaded_voice{ext}")
    with open(saved_path, "wb") as f:
        while chunk := await audio.read(1024 * 1024):
            f.write(chunk)

    set_status("ऑडियो अपलोड हो गई, एनालिसिस शुरू हो रहा है...", 4, "running")
    background_tasks.add_task(
        build_video_from_audio_job, saved_path, aspect_ratio, resolution, brand_name
    )
    return {"ok": True}


@app.get("/status")
def get_status():
    return state


@app.get("/video")
def get_video():
    if os.path.exists(FINAL_VIDEO):
        return FileResponse(FINAL_VIDEO, media_type="video/mp4", filename="ai_video.mp4")
    return {"error": "अभी कोई वीडियो उपलब्ध नहीं है।"}


@app.post("/delete")
def delete_video():
    cleanup_work_dir()
    set_status("पुरानी वीडियो डिलीट हो गई। नई वीडियो के लिए तैयार।", 0, "idle")
    return {"ok": True}
