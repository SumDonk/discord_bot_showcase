import os
import uuid
import yt_dlp

queue = []


def yt_dl(url):
    filename = f"{uuid.uuid4()}.m4a"
    ydl_opts = {
        "format": "m4a/bestaudio/best",
        "outtmpl": filename,
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
            }
        ],
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])

    return filename


def delete_song(file):
    if os.path.exists(file):
        os.remove(file)
