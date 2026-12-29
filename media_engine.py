import os
import gc
import time
import subprocess
import requests
import edge_tts
from urllib.parse import quote


def _create_fallback_image(out_path: str):
    """Agar koi image API kaam na kare to FFmpeg se ek saaf dark-gold cinematic image banata hai."""
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=#1a1408:s=1280x720:d=1",
        "-frames:v", "1",
        out_path,
    ]
    subprocess.run(cmd, check=True, timeout=30)


def download_image(prompt: str, out_path: str, retries: int = 2):
    """Bina paise wale free endpoints try karta hai; fail hone par safe fallback banata hai."""
    safe_prompt = quote(prompt[:220])
    # Pehle turbo/default free URLs try karein (flux par 402 Payment Required aa raha hai)
    urls = [
        f"https://image.pollinations.ai/prompt/{safe_prompt}?width=1280&height=720&nologo=true&model=turbo",
        f"https://image.pollinations.ai/prompt/{safe_prompt}?width=1280&height=720&nologo=true",
    ]
    headers = {"User-Agent": "Mozilla/5.0"}

    for url in urls:
        for attempt in range(retries):
            try:
                with requests.get(url, headers=headers, timeout=60, stream=True) as res:
                    if res.status_code == 402:
                        break
                    res.raise_for_status()
                    with open(out_path, "wb") as f:
                        for chunk in res.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)
                if os.path.exists(out_path) and os.path.getsize(out_path) > 5000:
                    return
            except Exception:
                time.sleep(2 * (attempt + 1))

    # Agar free image APIs 402/error dein to video crash hone se bachane ke liye fallback
    _create_fallback_image(out_path)


async def make_audio(text: str, mp3_path: str, voice: str = "hi-IN-MadhurNeural"):
    """edge-tts se Hindi awaaz (.mp3) banata hai."""
    last_err = None
    for attempt in range(3):
        try:
            comm = edge_tts.Communicate(text, voice)
            await comm.save(mp3_path)
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
                return
        except Exception as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Audio nahi ban paya: {last_err}")


def get_audio_duration(mp3_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", mp3_path,
    ]
    out = subprocess.check_output(cmd, timeout=30).decode().strip()
    return max(float(out), 1.0)


def make_animated_clip(img_path: str, audio_path: str, out_mp4: str, index: int):
    """Photo mein halka Zoom-in / Zoom-out animation aur audio jodta hai (Low RAM)."""
    duration = get_audio_duration(audio_path)
    fps = 24
    total_frames = max(int(duration * fps), 1)

    if index % 2 == 0:
        zoom_expr = "min(zoom+0.0007,1.14)"
    else:
        zoom_expr = "if(lte(zoom,1.0),1.14,max(1.001,zoom-0.0007))"

    vf = (
        f"scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,"
        f"zoompan=z='{zoom_expr}':d={total_frames}:s=1280x720:fps={fps}"
    )

    cmd = [
        "ffmpeg", "-y", "-threads", "1",
        "-i", img_path, "-i", audio_path,
        "-vf", vf,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "29",
        "-c:a", "aac", "-b:a", "96k",
        "-pix_fmt", "yuv420p", "-shortest",
        out_mp4,
    ]
    subprocess.run(cmd, check=True, timeout=180)
    gc.collect()


def concat_clips(clip_files: list, final_path: str, work_dir: str):
    """Sabhi chhote clips ko jodkar ek final MP4 banata hai."""
    list_file = os.path.join(work_dir, "clips.txt")
    with open(list_file, "w", encoding="utf-8") as f:
        for c in clip_files:
            f.write(f"file '{os.path.abspath(c)}'\n")

    cmd = [
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", list_file, "-c", "copy", final_path,
    ]
    subprocess.run(cmd, check=True, timeout=180)

    if os.path.exists(list_file):
        os.remove(list_file)
    gc.collect()
