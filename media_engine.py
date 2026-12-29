import os
import gc
import time
import shutil
import subprocess
import edge_tts
from huggingface_hub import InferenceClient
from gradio_client import Client as GradioClient


def get_dimensions(aspect_ratio: str, resolution: str):
    """Aspect ratio aur quality ke hisaab se video size tay karta hai."""
    if aspect_ratio == "9:16":
        return (480, 854) if resolution == "480p" else (720, 1280)
    return (854, 480) if resolution == "480p" else (1280, 720)


def _create_fallback_image(out_path: str, width: int, height: int):
    """Safe backup dark-gold cinematic image."""
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"color=c=#181207:s={width}x{height}:d=1",
        "-vf", "vignette=PI/4",
        "-frames:v", "1",
        out_path,
    ]
    subprocess.run(cmd, check=True, timeout=30)


def generate_hf_image(prompt: str, out_path: str, width: int, height: int, retries: int = 2):
    """Hugging Face FLUX.1-schnell se pro-level image banata hai."""
    hf_token = os.environ.get("HF_TOKEN", "").strip()
    if not hf_token:
        _create_fallback_image(out_path, width, height)
        return

    client = InferenceClient(token=hf_token)
    for attempt in range(retries):
        try:
            image = client.text_to_image(
                prompt,
                model="black-forest-labs/FLUX.1-schnell",
                width=width,
                height=height,
            )
            image.save(out_path)
            if os.path.exists(out_path) and os.path.getsize(out_path) > 5000:
                return
        except Exception:
            time.sleep(3 * (attempt + 1))

    _create_fallback_image(out_path, width, height)


def _try_hf_male_voice(text: str, out_path: str) -> bool:
    """Hugging Face public TTS space se male voice try karta hai (wait support ke saath)."""
    hf_token = os.environ.get("HF_TOKEN", "").strip() or None
    try:
        # Public Parler/Edge-style Indic TTS ya Coqui space (agar queue/down ho to fallback)
        gr = GradioClient("ai4bharat/indic-parler-tts", hf_token=hf_token)
        result = gr.predict(
            text=text,
            description="A deep, resonant, calm Indian male narrator speaking clear Hindi in a studio documentary tone.",
            api_name="/predict",
        )
        src_file = result[0] if isinstance(result, (list, tuple)) else result
        if isinstance(src_file, str) and os.path.exists(src_file):
            shutil.copy(src_file, out_path)
            return os.path.getsize(out_path) > 1000
    except Exception:
        pass
    return False


async def make_audio(text: str, mp3_path: str, on_status=None):
    """Pehle Hugging Face male voice try karta hai; fail/timeout par deep-tuned edge-tts fallback."""
    if on_status:
        on_status("Hugging Face मेल वॉइस से ऑडियो बन रहा है (क्यू होने पर इंतज़ार जारी)...")

    wav_tmp = mp3_path + ".wav"
    if _try_hf_male_voice(text, wav_tmp):
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", wav_tmp, "-c:a", "libmp3lame", "-b:a", "128k", mp3_path],
                check=True,
                timeout=60,
            )
            if os.path.exists(wav_tmp):
                os.remove(wav_tmp)
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
                return
        except Exception:
            if os.path.exists(wav_tmp):
                os.remove(wav_tmp)

    if on_status:
        on_status("क्यू/एरर की वजह से बैकअप दमदार मेल वॉइस लगाई जा रही है...")

    # Backup: Deep documentary tuned male voice
    for attempt in range(3):
        try:
            comm = edge_tts.Communicate(text, "hi-IN-MadhurNeural", rate="-8%", pitch="-6Hz")
            await comm.save(mp3_path)
            if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 1000:
                return
        except Exception:
            time.sleep(2 * (attempt + 1))

    raise RuntimeError("Audio nahi ban paya.")


def get_audio_duration(mp3_path: str) -> float:
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", mp3_path,
    ]
    out = subprocess.check_output(cmd, timeout=30).decode().strip()
    return max(float(out), 1.0)


def make_intro_card(brand_text: str, out_mp4: str, width: int, height: int):
    """Shuruat ke liye 3-second ka dark black-and-gold logo/intro card banata hai."""
    safe_brand = (brand_text or "MONK STORIES").replace("'", "").replace(":", "").strip()[:30]
    font_size = max(int(min(width, height) * 0.085), 28)

    vf = (
        f"drawtext=text='{safe_brand}':fontcolor=#d4af37:fontsize={font_size}:"
        f"x=(w-text_w)/2:y=(h-text_h)/2,"
        f"fade=t=in:st=0:d=0.6,fade=t=out:st=2.4:d=0.6,"
        f"vignette=PI/4"
    )
    cmd = [
        "ffmpeg", "-y", "-threads", "1",
        "-f", "lavfi", "-i", f"color=c=#0b0b0b:s={width}x{height}:d=3:r=24",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-vf", vf,
        "-t", "3",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
        "-c:a", "aac", "-b:a", "96k",
        "-pix_fmt", "yuv420p", "-shortest",
        out_mp4,
    ]
    subprocess.run(cmd, check=True, timeout=60)
    gc.collect()


def make_animated_clip(img_path: str, audio_path: str, out_mp4: str, index: int, width: int, height: int):
    """Smooth Zoom/Pan + Fade transition + Vignette + Dusty grain effect."""
    duration = get_audio_duration(audio_path)
    fps = 24
    total_frames = max(int(duration * fps), 1)
    fade_out_start = max(duration - 0.35, 0.1)

    if index % 3 == 0:
        # Smooth zoom-in center
        zp = f"zoompan=z='min(zoom+0.001,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"
    elif index % 3 == 1:
        # Smooth zoom-out
        zp = f"zoompan=z='if(lte(zoom,1.0),1.15,max(1.001,zoom-0.001))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"
    else:
        # Slow pan with slight zoom
        zp = f"zoompan=z='1.12':x='if(eq(on,1),0,min(iw-iw/zoom,x+1))':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"

    vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
        f"{zp},"
        f"noise=alls=7:allf=t+u,"
        f"vignette=PI/4,"
        f"fade=t=in:st=0:d=0.35,fade=t=out:st={fade_out_start:.2f}:d=0.35"
    )

    cmd = [
        "ffmpeg", "-y", "-threads", "1",
        "-i", img_path, "-i", audio_path,
        "-vf", vf,
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27",
        "-c:a", "aac", "-b:a", "96k",
        "-ar", "44100", "-ac", "2",
        "-pix_fmt", "yuv420p", "-shortest",
        out_mp4,
    ]
    subprocess.run(cmd, check=True, timeout=180)
    gc.collect()


def concat_clips(clip_files: list, final_path: str, work_dir: str):
    """Sabhi clips ko jodkar final MP4 banata hai."""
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
