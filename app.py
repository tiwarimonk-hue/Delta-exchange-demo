import os
import gc
from fastapi import FastAPI, BackgroundTasks
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from script_gen import generate_scenes
from media_engine import download_image, make_audio, make_animated_clip, concat_clips

app = FastAPI()

WORK_DIR = "work"
FINAL_VIDEO = os.path.join(WORK_DIR, "final_video.mp4")
os.makedirs(WORK_DIR, exist_ok=True)

state = {
    "status": "idle",   # idle, running, done, error
    "progress": 0,      # 0 to 100
    "message": "वीडियो बनाने के लिए तैयार। नीचे टॉपिक लिखें या माइक से बोलें।",
}


class VideoRequest(BaseModel):
    topic: str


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


async def build_video_job(topic: str):
    global state
    try:
        cleanup_work_dir()
        state.update({
            "status": "running",
            "progress": 8,
            "message": "Gemini AI से स्क्रिप्ट और 6 सीन तैयार किए जा रहे हैं...",
        })

        scenes = generate_scenes(topic, num_scenes=6)
        total = len(scenes)
        clip_files = []

        for i, scene in enumerate(scenes):
            base_prog = 15 + int((i / total) * 70)
            state.update({
                "progress": base_prog,
                "message": f"सीन {i+1}/{total}: फोटो डाउनलोड और हिंदी आवाज़ बन रही है...",
            })

            img_p = os.path.join(WORK_DIR, f"img_{i}.jpg")
            aud_p = os.path.join(WORK_DIR, f"aud_{i}.mp3")
            clip_p = os.path.join(WORK_DIR, f"clip_{i}.mp4")

            download_image(scene["image_prompt"], img_p)
            await make_audio(scene["narration"], aud_p)

            state.update({
                "progress": base_prog + int(35 / total),
                "message": f"सीन {i+1}/{total}: फोटो में एनिमेशन जोड़ा जा रहा है...",
            })
            make_animated_clip(img_p, aud_p, clip_p, i)
            clip_files.append(clip_p)

            # RAM व डिस्क हल्की रखने के लिए कच्ची फाइल तुरंत डिलीट
            for tmp in (img_p, aud_p):
                if os.path.exists(tmp):
                    os.remove(tmp)
            gc.collect()

        state.update({
            "progress": 90,
            "message": "सभी सीन को जोड़कर फाइनल वीडियो तैयार हो रही है...",
        })
        concat_clips(clip_files, FINAL_VIDEO, WORK_DIR)

        for c in clip_files:
            if os.path.exists(c):
                os.remove(c)
        gc.collect()

        state.update({
            "status": "done",
            "progress": 100,
            "message": "वीडियो तैयार है! नीचे से प्ले करें या फोन में डाउनलोड करें।",
        })
    except Exception as e:
        state.update({
            "status": "error",
            "progress": 0,
            "message": f"एरर आया: {str(e)}",
        })
        gc.collect()


@app.get("/", response_class=HTMLResponse)
def home():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()


@app.post("/generate")
async def start_generation(req: VideoRequest, background_tasks: BackgroundTasks):
    topic = req.topic.strip()
    if not topic:
        return {"ok": False, "message": "कृपया पहले कोई टॉपिक लिखें या बोलें।"}
    if state["status"] == "running":
        return {"ok": False, "message": "एक वीडियो पहले से बन रही है, कृपया पूरी होने दें।"}

    state.update({
        "status": "running",
        "progress": 5,
        "message": "प्रोसेस शुरू हो रहा है...",
    })
    background_tasks.add_task(build_video_job, topic)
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
    state.update({
        "status": "idle",
        "progress": 0,
        "message": "पुरानी वीडियो डिलीट हो गई। नई वीडियो के लिए तैयार।",
    })
    return {"ok": True}
