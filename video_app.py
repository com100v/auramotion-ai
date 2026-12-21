import os
import json
import shutil
import asyncio
import tempfile
import subprocess
import urllib.request
import urllib.parse
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
import imageio_ffmpeg
import edge_tts
from PIL import Image, ImageOps
from gradio_client import Client, handle_file

HF_TOKEN = os.getenv("HF_TOKEN", "")

GUMROAD_PRODUCTS = {
    "tjdybf8HRe3iuRevQxSOHg==": {"plan": "creator", "credits": 50},
    "QVbpbI4xsZSBAp4q8HsUcA==": {"plan": "agency", "credits": 9999}
}

BASE_DIR = Path(__file__).parent
OUT_DIR = BASE_DIR / "generated"
OUT_DIR.mkdir(exist_ok=True)
DB_FILE = BASE_DIR / "studio_licenses.json"
FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()

RESOLUTIONS = {
    "16:9_hd": (1920, 1080),
    "9:16_hd": (1080, 1920),
    "1:1_hd": (1080, 1080)
}
STYLE_PROMPTS = {
    "realistic": "photorealistic, 8k resolution, natural cinematic lighting, lifelike skin texture, realistic physics",
    "3d": "3D Pixar and Disney animation style, rendered in Unreal Engine 5, vibrant colors, smooth 3D character",
    "cartoon": "2D classic hand-drawn cartoon animation style, bold outlines, expressive animated features",
    "anime": "high quality Japanese anime style, Studio Ghibli aesthetic, dynamic lighting, detailed anime art"
}

ACTION_PROMPTS = {
    "talking_expressive": "person speaking expressively, natural lip movement, expressive facial emotions, moving hands and body gestures naturally, dynamic environment",
    "jumping": "person jumping joyfully into the air with full body motion, dynamic clothes and hair movement, energetic expression",
    "walking_scene": "person walking forward confidently while looking at camera, wind blowing gently in background, cinematic camera tracking"
}

def load_db():
    if DB_FILE.exists():
        try:
            return json.loads(DB_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"free_ips": {}, "licenses": {}}

def save_db(db):
    DB_FILE.write_text(json.dumps(db, indent=2), encoding="utf-8")

def verify_gumroad_key(license_key, db):
    if not license_key:
        return None
    if license_key in db["licenses"]:
        return db["licenses"][license_key]

    verify_url = "https://api." + "https://gumroad.com"
    for prod_id, info in GUMROAD_PRODUCTS.items():
        if prod_id.startswith("PUT_"):
            continue
        try:
            data = urllib.parse.urlencode({
                "product_id": prod_id,
                "license_key": license_key,
                "increment_uses_count": "false"
            }).encode("utf-8")
            req = urllib.request.Request(verify_url, data=data)
            with urllib.request.urlopen(req, timeout=10) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if res.get("success") and not res.get("purchase", {}).get("refunded"):
                    entry = {"plan": info["plan"], "credits": info["credits"]}
                    db["licenses"][license_key] = entry
                    save_db(db)
                    return entry
        except Exception:
            continue
    return None
def parse_multipart(content_type, body):
    raw = f"Content-Type: {content_type}\r\n\r\n".encode("utf-8") + body
    msg = BytesParser(policy=default).parsebytes(raw)
    fields = {}
    files = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename and name:
            ext = Path(filename).suffix or ".bin"
            tmp = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
            tmp.write(payload)
            tmp.close()
            files.setdefault(name, []).append(tmp.name)
        elif name:
            fields[name] = payload.decode("utf-8", errors="ignore")
    return fields, files

def get_media_duration(media_path):
    cmd = [FFMPEG_EXE, "-i", media_path]
    res = subprocess.run(cmd, stderr=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    for line in res.stderr.splitlines():
        if "Duration:" in line:
            t_str = line.split("Duration:")[1].split(",")[0].strip()
            h, m, s = t_str.split(":")
            return max(3.0, float(h) * 3600 + float(m) * 60 + float(s))
    return 5.0

async def generate_edge_tts(text, voice, out_mp3):
    communicate = edge_tts.Communicate(text, voice)
    await communicate.save(out_mp3)

def clone_voice_api(ref_audio_path, text, out_wav):
    tok = None if HF_TOKEN.startswith("PUT_") else HF_TOKEN
    client = Client("ResembleAI/Chatterbox", token=tok, httpx_kwargs={"timeout": 180.0})
    res = client.predict(
        text_input=text,
        audio_prompt_path_input=handle_file(ref_audio_path),
        exaggeration_input=0.5,
        temperature_input=0.8,
        seed_num_input=0,
        cfgw_input=0.5,
        api_name="/generate_tts_audio"
    )
    src = res[0] if isinstance(res, (list, tuple)) else res
    subprocess.run([FFMPEG_EXE, "-y", "-i", src, out_wav], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
def generate_ai_character_video(img_path, style_key, action_key, custom_prompt):
    tok = None if HF_TOKEN.startswith("PUT_") else HF_TOKEN
    style_desc = STYLE_PROMPTS.get(style_key, STYLE_PROMPTS["realistic"])
    action_desc = ACTION_PROMPTS.get(action_key, ACTION_PROMPTS["talking_expressive"])
    full_prompt = f"{action_desc}, {style_desc}. {custom_prompt}".strip()

    client = Client("Lightricks/ltx-video-distilled", token=tok, httpx_kwargs={"timeout": 240.0})
    res = client.predict(
        prompt=full_prompt,
        negative_prompt="static, frozen, blurry, distorted face, extra limbs, low quality, watermark",
        input_image_filepath=handle_file(img_path),
        input_video_filepath=None,
        height_ui=512,
        width_ui=704,
        mode="image-to-video",
        duration_ui=3.0,
        ui_frames_to_use=9,
        seed_ui=42,
        randomize_seed=True,
        ui_guidance_scale=1.0,
        improve_texture_flag=True,
        api_name="/image_to_video"
    )
    if isinstance(res, str) and res.endswith(".mp4"):
        return res
    if isinstance(res, dict) and "video" in res:
        return res["video"]
    if isinstance(res, (list, tuple)):
        for item in res:
            if isinstance(item, str) and item.endswith(".mp4"):
                return item
            if isinstance(item, dict) and "video" in item:
                return item["video"]
    raise ValueError("AI engine did not return a video file.")

def create_local_motion_video(image_paths, audio_path, output_path, res_key, duration_choice, motion_style, fx_filter):
    w, h = RESOLUTIONS.get(res_key, (1920, 1080))
    duration = get_media_duration(audio_path) if (duration_choice == "auto" and audio_path) else (5.0 if duration_choice == "auto" else float(duration_choice))
    fps = 25
    num_imgs = len(image_paths)
    per_img_dur = duration / num_imgs
    per_img_frames = max(1, int(per_img_dur * fps))

    fx_map = {
        "none": "",
        "cartoon_fx": ",edgedetect=low=0.1:high=0.3:mode=colormix,eq=saturation=1.6:contrast=1.2",
        "cinematic_warm": ",colorbalance=rs=0.08:gs=0.02:bs=-0.08,eq=contrast=1.15:saturation=1.25",
        "bw_classic": ",hue=s=0,eq=contrast=1.3"
    }
    extra_fx = fx_map.get(fx_filter, "")
    cmd = [FFMPEG_EXE, "-y"]
    filter_parts = []

    for idx, img in enumerate(image_paths):
        cmd += ["-loop", "1", "-t", str(per_img_dur), "-i", img]
        if motion_style == "zoom_out":
            zp = f"zoompan=z='max(1.0,1.20-0.20*(on/{per_img_frames}))':d={per_img_frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps}"
        elif motion_style == "pan_right":
            zp = f"zoompan=z='1.15':d={per_img_frames}:x='(iw-iw/zoom)*(on/{per_img_frames})':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps}"
        elif motion_style == "pulse_bounce":
            zp = f"zoompan=z='1.06+0.05*sin(on*0.25)':d={per_img_frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)+15*sin(on*0.25)':s={w}x{h}:fps={fps}"
        else:
            zp = f"zoompan=z='1.0+0.18*(on/{per_img_frames})':d={per_img_frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={w}x{h}:fps={fps}"

        filter_parts.append(
            f"[{idx}:v]scale={w*2}:{h*2}:force_original_aspect_ratio=increase,crop={w*2}:{h*2},"
            f"{zp}{extra_fx},setsar=1[v{idx}]"
        )

    concat_inputs = "".join(f"[v{i}]" for i in range(num_imgs))
    filter_parts.append(f"{concat_inputs}concat=n={num_imgs}:v=1:a=0,format=yuv420p[vfinal]")
    vf_complex = ";".join(filter_parts)

    if audio_path:
        cmd += ["-i", audio_path, "-filter_complex", vf_complex, "-map", "[vfinal]", "-map", f"{num_imgs}:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-b:a", "192k", "-t", str(duration), output_path]
    else:
        cmd += ["-filter_complex", vf_complex, "-map", "[vfinal]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-t", str(duration), output_path]

    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def process_image_edit(img_path, crop_mode, custom_w, custom_h, out_fmt, quality):
    img = Image.open(img_path)
    img = ImageOps.exif_transpose(img)
    if crop_mode in ("1:1", "16:9", "9:16", "4:5"):
        ratios = {"1:1": 1.0, "16:9": 16/9, "9:16": 9/16, "4:5": 4/5}
        target_r = ratios[crop_mode]
        w, h = img.size
        curr_r = w / h
        if curr_r > target_r:
            new_w = int(h * target_r)
            img = img.crop(((w - new_w) // 2, 0, (w - new_w) // 2 + new_w, h))
        elif curr_r < target_r:
            new_h = int(w / target_r)
            img = img.crop((0, (h - new_h) // 2, w, (h - new_h) // 2 + new_h))

    w, h = img.size
    cw = int(custom_w) if custom_w.isdigit() and int(custom_w) > 0 else 0
    ch = int(custom_h) if custom_h.isdigit() and int(custom_h) > 0 else 0
    if cw and ch: img = img.resize((cw, ch), Image.Resampling.LANCZOS)
    elif cw: img = img.resize((cw, max(1, int(h * (cw / w)))), Image.Resampling.LANCZOS)
    elif ch: img = img.resize((max(1, int(w * (ch / h))), ch), Image.Resampling.LANCZOS)
    fmt_clean = out_fmt.lower().strip()
    ext_map = {"png": ".png", "jpg": ".jpg", "webp": ".webp", "ico": ".ico", "bmp": ".bmp"}
    pil_fmt_map = {"png": "PNG", "jpg": "JPEG", "webp": "WEBP", "ico": "ICO", "bmp": "BMP"}
    ext, pil_fmt = ext_map.get(fmt_clean, ".png"), pil_fmt_map.get(fmt_clean, "PNG")
    out_name = f"img_{os.urandom(4).hex()}{ext}"
    out_path = OUT_DIR / out_name

    if pil_fmt in ("JPEG", "BMP") and img.mode in ("RGBA", "P", "LA"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
        img = bg
    elif pil_fmt == "JPEG" and img.mode != "RGB":
        img = img.convert("RGB")

    save_kwargs = {"quality": int(quality)} if pil_fmt in ("JPEG", "WEBP") else {}
    if pil_fmt == "ICO": img = img.resize((256, 256), Image.Resampling.LANCZOS)
    img.save(out_path, format=pil_fmt, **save_kwargs)
    return out_name, img.size[0], img.size[1]

def convert_or_extract_audio(input_media, out_fmt):
    fmt = out_fmt.lower().strip()
    valid_exts = {"mp3": ".mp3", "wav": ".wav", "ogg": ".ogg", "m4a": ".m4a", "flac": ".flac"}
    ext = valid_exts.get(fmt, ".mp3")
    out_name = f"aud_{os.urandom(4).hex()}{ext}"
    out_path = OUT_DIR / out_name
    subprocess.run([FFMPEG_EXE, "-y", "-i", input_media, "-vn", str(out_path)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out_name

class VideoStudioHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/generated/"):
            file_path = OUT_DIR / Path(self.path).name
            if file_path.exists():
                mime_map = {".mp4": "video/mp4", ".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".ico": "image/x-icon", ".bmp": "image/bmp", ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".m4a": "audio/mp4", ".flac": "audio/flac"}
                self.send_response(200)
                self.send_header("Content-Type", mime_map.get(file_path.suffix.lower(), "application/octet-stream"))
                self.end_headers()
                self.wfile.write(file_path.read_bytes())
                return
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write((BASE_DIR / "index.html").read_bytes())
    def do_POST(self):
        temp_files = []
        client_ip = self.headers.get("X-Real-IP") or self.client_address[0]
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            db = load_db()

            if self.path == "/check-license":
                payload = json.loads(body.decode("utf-8"))
                lic = verify_gumroad_key(str(payload.get("license_key", "")).strip(), db)
                if not lic or lic["credits"] <= 0:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(json.dumps({"error": "Invalid or expired License Key."}).encode("utf-8"))
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"valid": True, "credits": lic["credits"], "plan": lic["plan"]}).encode("utf-8"))
                return

            fields, files = parse_multipart(self.headers.get("Content-Type", ""), body)
            for flist in files.values(): temp_files.extend(flist)

            if self.path == "/edit-image":
                img_list = files.get("image", [])
                if not img_list: raise ValueError("Please select an image first!")
                out_name, final_w, final_h = process_image_edit(img_list[0], fields.get("crop_mode", "original"), fields.get("custom_w", ""), fields.get("custom_h", ""), fields.get("out_fmt", "png"), fields.get("quality", "85"))
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"image_url": f"/generated/{out_name}", "filename": out_name, "dimensions": f"{final_w} × {final_h} px"}).encode("utf-8"))
                return

            if self.path == "/generate-audio":
                aud_list, ref_list = files.get("audio", []), files.get("ref_voice", [])
                tts_text, voice_id, out_fmt = fields.get("tts_text", "").strip(), fields.get("voice_id", "en-US-AndrewNeural"), fields.get("audio_fmt", "mp3")
                source_media = aud_list[0] if aud_list else None
                if ref_list and tts_text:
                    cloned_wav = tempfile.NamedTemporaryFile(delete=False, suffix=".wav").name
                    temp_files.append(cloned_wav)
                    clone_voice_api(ref_list[0], tts_text, cloned_wav)
                    source_media = cloned_wav
                elif tts_text:
                    tts_mp3 = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3").name
                    temp_files.append(tts_mp3)
                    asyncio.run(generate_edge_tts(tts_text, voice_id, tts_mp3))
                    source_media = tts_mp3
                if not source_media: raise ValueError("Enter text or upload an audio/video file!")
                out_name = convert_or_extract_audio(source_media, out_fmt)
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"audio_url": f"/generated/{out_name}", "filename": out_name}).encode("utf-8"))
                return
            if self.path == "/generate-video":
                img_list, aud_list, ref_list = files.get("images", []), files.get("audio", []), files.get("ref_voice", [])
                tts_text, voice_id = fields.get("tts_text", "").strip(), fields.get("voice_id", "en-US-AndrewNeural")
                res_key, duration_choice = fields.get("resolution", "16:9_hd"), fields.get("duration", "auto")
                motion_style, fx_filter = fields.get("motion_style", "zoom_in"), fields.get("fx_filter", "none")
                engine_mode, ai_style = fields.get("engine_mode", "local"), fields.get("ai_style", "realistic")
                ai_action, ai_prompt = fields.get("ai_action", "talking_expressive"), fields.get("ai_prompt", "").strip()
                key = fields.get("license", "").strip()

                if not img_list: raise ValueError("Please upload at least one image!")
                lic = verify_gumroad_key(key, db)
                is_pro = bool(lic and lic["credits"] > 0)

                if not is_pro:
                    if engine_mode == "ai_character": raise ValueError("AI 3D/Cartoon Character Motion requires a Pro Plan ($29 or $79). Switch to Fast Local Engine for free!")
                    if duration_choice not in ("auto", "5", "15"): raise ValueError("Videos longer than 15s require a Pro Plan ($29 or $79).")
                    used = db["free_ips"].get(client_ip, 0)
                    if used >= 2: raise ValueError("Free trial limit reached (2/2 videos). Upgrade to Creator Pro ($29) below!")
                    db["free_ips"][client_ip] = used + 1
                    remaining = 0
                else:
                    db["licenses"][key]["credits"] -= 1
                    remaining = db["licenses"][key]["credits"]
                save_db(db)

                final_audio = aud_list[0] if aud_list else None
                if ref_list and tts_text:
                    cloned_wav = tempfile.NamedTemporaryFile(delete=False, suffix=".wav").name
                    temp_files.append(cloned_wav)
                    clone_voice_api(ref_list[0], tts_text, cloned_wav)
                    final_audio = cloned_wav
                elif tts_text:
                    tts_mp3 = tempfile.NamedTemporaryFile(delete=False, suffix=".mp3").name
                    temp_files.append(tts_mp3)
                    asyncio.run(generate_edge_tts(tts_text, voice_id, tts_mp3))
                    final_audio = tts_mp3

                out_name = f"vid_{os.urandom(4).hex()}.mp4"
                final_path = OUT_DIR / out_name
                if engine_mode == "ai_character":
                    ai_vid = generate_ai_character_video(img_list[0], ai_style, ai_action, ai_prompt)
                    if final_audio:
                        subprocess.run([FFMPEG_EXE, "-y", "-stream_loop", "-1", "-i", ai_vid, "-i", final_audio, "-c:v", "libx264", "-c:a", "aac", "-shortest", str(final_path)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    else:
                        shutil.copy(ai_vid, final_path)
                else:
                    create_local_motion_video(img_list, final_audio, str(final_path), res_key, duration_choice, motion_style, fx_filter)

                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(json.dumps({"video_url": f"/generated/{out_name}", "is_pro": is_pro, "remaining_credits": remaining}).encode("utf-8"))
                return

            self.send_error(404)
        except Exception as e:
            self.send_response(500)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(e)}).encode("utf-8"))
        finally:
            for p in temp_files:
                if p and os.path.exists(p):
                    try: os.remove(p)
                    except Exception: pass

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print(f"AuraMotion Commercial Studio running at: http://127.0.0.1:{port}")
    HTTPServer(("0.0.0.0", port), VideoStudioHandler).serve_forever()
