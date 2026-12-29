import os
import gc
import time
import base64
import shutil
import subprocess
import requests
from urllib.parse import quote
import edge_tts
from gradio_client import Client as GradioClient
from PIL import Image, ImageDraw, ImageFont


def get_dimensions(aspect_ratio: str, resolution: str):
    if aspect_ratio == "9:16":
        return (480, 854) if resolution == "480p" else (720, 1280)
    return (854, 480) if resolution == "480p" else (1280, 720)


def generate_hf_image(prompt: str, out_path: str, width: int, height: int, retries: int = 2):
    """3-layer free FLUX chain: Hugging Face -> Cloudflare Workers AI -> Pollinations backup."""
    last_err = None

    # Layer 1: Hugging Face Public Gradio Space (FLUX.1-schnell)
    hf_token = os.environ.get("HF_TOKEN", "").strip() or None
    for attempt in range(retries):
        try:
            gr = GradioClient("black-forest-labs/FLUX.1-schnell", token=hf_token)
            result = gr.predict(
                prompt=prompt,
                seed=0,
                randomize_seed=True,
                width=width,
                height=height,
                num_inference_steps=4,
                api_name="/infer",
            )
            src_file = result[0] if isinstance(result, (list, tuple)) else result
            if isinstance(src_file, str) and os.path.exists(src_file):
                shutil.copy(src_file, out_path)
                if os.path.getsize(out_path) > 5000:
                    return
        except Exception as e:
            last_err = e
            print(f"[HF FLUX ERROR attempt {attempt+1}]: {e}")
            time.sleep(2 * (attempt + 1))

    # Layer 2: Cloudflare Workers AI (FLUX.1-schnell — HF quota khatam hone par auto-switch)
    cf_account = os.environ.get("CF_ACCOUNT_ID", "").strip()
    cf_token = os.environ.get("CF_API_TOKEN", "").strip()
    if cf_account and cf_token:
        cf_url = f"https://api.cloudflare.com/client/v4/accounts/{cf_account}/ai/run/@cf/black-forest-labs/flux-1-schnell"
        headers = {
            "Authorization": f"Bearer {cf_token}",
            "Content-Type": "application/json",
        }
        payload = {"prompt": prompt, "num_steps": 4}
        for attempt in range(retries):
            try:
                r = requests.post(cf_url, headers=headers, json=payload, timeout=60)
                if r.status_code == 200:
                    data = r.json()
                    img_b64 = data.get("result", {}).get("image")
                    if img_b64:
                        raw_bytes = base64.b64decode(img_b64)
                        with open(out_path, "wb") as f:
                            f.write(raw_bytes)
                        if os.path.getsize(out_path) > 5000:
                            return
                else:
                    last_err = f"Cloudflare HTTP {r.status_code}: {r.text[:150]}"
                    print(f"[CF IMAGE ERROR attempt {attempt+1}]: {last_err}")
            except Exception as e:
                last_err = e
                print(f"[CF IMAGE ERROR attempt {attempt+1}]: {e}")
            time.sleep(2 * (attempt + 1))

    # Layer 3: Pollinations.ai (Unlimited free fallback)
    safe_prompt = quote(prompt[:220])
    seed = int(time.time()) % 99999
    for url in (
        f"https://image.pollinations.ai/prompt/{safe_prompt}?width={width}&height={height}&nologo=true&seed={seed}",
        f"https://image.pollinations.ai/prompt/{safe_prompt}?width={width}&height={height}&nologo=true&model=turbo&seed={seed+1}",
    ):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
            if r.status_code == 200 and len(r.content) > 5000:
                with open(out_path, "wb") as f:
                    f.write(r.content)
                return
        except Exception as e:
            last_err = e

    raise RuntimeError(f"Hugging Face, Cloudflare aur Pollinations sab fail hue: {last_err}")


def _try_hf_male_voice(text: str, out_path: str) -> bool:
    hf_token = os.environ.get("HF_TOKEN", "").strip() or None
    try:
        gr = GradioClient("ai4bharat/indic-parler-tts", token=hf_token)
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


def _find_hindi_font():
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansDevanagari-Regular.otf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _split_caption_chunks(text: str, max_words: int = 4):
    """Hindi narration ko 4-5 shabd ke chhote 1-line premium chunks mein baant-ta hai."""
    words = text.strip().split()
    if not words:
        return []
    return [" ".join(words[i:i + max_words]) for i in range(0, len(words), max_words)]


def _make_single_line_png(line_text: str, width: int, height: int, out_png: str):
    """Sirf 1 line ka premium caption pill PNG (RAQM Hindi matra shaping ke saath)."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    font_path = _find_hindi_font()
    is_vertical = height > width
    if is_vertical:
        font_size = 20 if width <= 500 else 28
    else:
        font_size = 20 if height <= 500 else 26

    if font_path:
        try:
            font = ImageFont.truetype(font_path, font_size, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            font = ImageFont.truetype(font_path, font_size)
    else:
        font = ImageFont.load_default()

    max_text_w = int(width * 0.88)
    bbox = draw.textbbox((0, 0), line_text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    while tw > max_text_w and font_size > 14 and font_path:
        font_size -= 2
        try:
            font = ImageFont.truetype(font_path, font_size, layout_engine=ImageFont.Layout.RAQM)
        except Exception:
            font = ImageFont.truetype(font_path, font_size)
        bbox = draw.textbbox((0, 0), line_text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]

    pad_x, pad_y = 14, 7
    bottom_margin = int(height * 0.12) if is_vertical else 30

    box_x1 = (width - tw) // 2 - pad_x
    box_y1 = height - bottom_margin - th - pad_y * 2
    box_x2 = (width + tw) // 2 + pad_x
    box_y2 = height - bottom_margin

    draw.rounded_rectangle([box_x1, box_y1, box_x2, box_y2], radius=8, fill=(0, 0, 0, 165))
    draw.text(((width - tw) // 2, box_y1 + pad_y - bbox[1]), line_text, font=font, fill=(255, 255, 255, 255))

    img.save(out_png)


def make_intro_card(brand_text: str, out_mp4: str, width: int, height: int):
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


def make_animated_clip(
    img_path: str, audio_path: str, out_mp4: str, index: int, width: int, height: int, subtitle_text: str = ""
):
    duration = get_audio_duration(audio_path)
    fps = 24
    total_frames = max(int(duration * fps), 1)
    fade_out_start = max(duration - 0.35, 0.1)

    if index % 3 == 0:
        zp = f"zoompan=z='min(zoom+0.001,1.15)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"
    elif index % 3 == 1:
        zp = f"zoompan=z='if(lte(zoom,1.0),1.15,max(1.001,zoom-0.001))':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"
    else:
        zp = f"zoompan=z='1.12':x='if(eq(on,1),0,min(iw-iw/zoom,x+1))':y='ih/2-(ih/zoom/2)':d={total_frames}:s={width}x{height}:fps={fps}"

    base_vf = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},"
        f"{zp},"
        f"noise=alls=7:allf=t+u,"
        f"vignette=PI/4,"
        f"fade=t=in:st=0:d=0.35,fade=t=out:st={fade_out_start:.2f}:d=0.35"
    )

    chunks = _split_caption_chunks(subtitle_text, max_words=4) if subtitle_text else []
    sub_pngs = []

    if chunks:
        chunk_dur = duration / len(chunks)
        inputs = ["-i", img_path]
        for ci, chunk in enumerate(chunks):
            p = f"{out_mp4}.sub_{ci}.png"
            _make_single_line_png(chunk, width, height, p)
            sub_pngs.append(p)
            inputs.extend(["-i", p])
        inputs.extend(["-i", audio_path])

        filter_parts = [f"[0:v]{base_vf}[v0]"]
        for ci in range(len(chunks)):
            st = ci * chunk_dur
            et = (ci + 1) * chunk_dur
            prev_v = f"v{ci}"
            next_v = f"v{ci+1}"
            img_idx = ci + 1
            filter_parts.append(
                f"[{prev_v}][{img_idx}:v]overlay=0:0:enable='between(t,{st:.2f},{et:.2f})'[{next_v}]"
            )

        audio_idx = len(chunks) + 1
        final_v = f"v{len(chunks)}"
        filter_complex = ";".join(filter_parts)

        cmd = [
            "ffmpeg", "-y", "-threads", "1",
            *inputs,
            "-filter_complex", filter_complex,
            "-map", f"[{final_v}]", "-map", f"{audio_idx}:a",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27",
            "-c:a", "aac", "-b:a", "96k",
            "-ar", "44100", "-ac", "2",
            "-pix_fmt", "yuv420p", "-shortest",
            out_mp4,
        ]
    else:
        cmd = [
            "ffmpeg", "-y", "-threads", "1",
            "-i", img_path, "-i", audio_path,
            "-vf", base_vf,
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27",
            "-c:a", "aac", "-b:a", "96k",
            "-ar", "44100", "-ac", "2",
            "-pix_fmt", "yuv420p", "-shortest",
            out_mp4,
        ]

    subprocess.run(cmd, check=True, timeout=180)

    for p in sub_pngs:
        if os.path.exists(p):
            os.remove(p)
    gc.collect()


def concat_clips(clip_files: list, final_path: str, work_dir: str):
    """Sabhi clips jodta hai; agar repo mein bgm.mp3 maujood ho to use halki awaaz (12%) mein mix karta hai."""
    list_file = os.path.join(work_dir, "clips.txt")
    with open(list_file, "w", encoding="utf-8") as f:
        for c in clip_files:
            f.write(f"file '{os.path.abspath(c)}'\n")

    raw_concat = os.path.join(work_dir, "raw_concat.mp4")
    cmd = [
        "ffmpeg", "-y", "-f", "concat", "-safe", "0",
        "-i", list_file, "-c", "copy", raw_concat,
    ]
    subprocess.run(cmd, check=True, timeout=180)

    if os.path.exists(list_file):
        os.remove(list_file)

    if os.path.exists("bgm.mp3"):
        mix_cmd = [
            "ffmpeg", "-y", "-threads", "1",
            "-i", raw_concat,
            "-stream_loop", "-1", "-i", "bgm.mp3",
            "-filter_complex", "[1:a]volume=0.12[bgm];[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=2[aout]",
            "-map", "0:v", "-map", "[aout]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
            "-shortest",
            final_path,
        ]
        subprocess.run(mix_cmd, check=True, timeout=180)
        if os.path.exists(raw_concat):
            os.remove(raw_concat)
    else:
        os.replace(raw_concat, final_path)

    gc.collect()
