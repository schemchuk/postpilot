import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

AI_AVATAR_CAPTION_LABEL = "KI-generierter Avatar / AI-generated avatar"

AI_VIDEO_CAPTION_LABEL = "KI-generiertes Video / AI-generated video"

AI_VIDEO_CAPTION_SUFFIX = "\n\n" + AI_VIDEO_CAPTION_LABEL

AI_IMAGE_CAPTION_LABEL = "KI-generiertes Bild / AI-generated image"

# ADR 028 decision 4: label under a Ukrainian caption on Facebook and Instagram.
AI_VIDEO_CAPTION_LABEL_UA = "Відео створено за допомогою ШІ / AI-generated video"

AI_VIDEO_CAPTION_SUFFIX_UA = "\n\n" + AI_VIDEO_CAPTION_LABEL_UA

# Fontconfig resolves the font family on the runner without a fixed font file path.
_FILTER = (
    "drawtext=font=DejaVu Sans:text=KI-generierter Avatar:"
    "x=w*0.04:y=h*0.04:fontsize=h*0.035:fontcolor=white:box=1:"
    "boxcolor=black@0.8:boxborderw=6"
)


def label_video_thread(text: str) -> str:
    if text.endswith(AI_VIDEO_CAPTION_SUFFIX):
        return text
    return text + AI_VIDEO_CAPTION_SUFFIX


def burn_ai_label(video: bytes) -> bytes:
    with TemporaryDirectory() as directory:
        source = Path(directory) / "source.mp4"
        output = Path(directory) / "labelled.mp4"
        source.write_bytes(video)
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-i",
                str(source),
                "-vf",
                _FILTER,
                "-c:v",
                "libx264",
                "-c:a",
                "copy",
                "-movflags",
                "+faststart",
                str(output),
            ],
            check=True,
            capture_output=True,
            timeout=180,
        )
        return output.read_bytes()
