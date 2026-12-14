# Adobe Connect Export

Convert an Adobe Connect recording into an MKV with audio, screen sharing, PDF presentation views, recorded pen strokes, and optional public chat subtitles.

## Requirements

- Python 3, NumPy, and Pillow
- FFmpeg and ffprobe, with libx264 and AAC encoding support
- Poppler utilities (`pdftoppm` and `pdfinfo`) for PDF presentations

On Ubuntu or Debian:

```bash
sudo apt install ffmpeg poppler-utils python3-numpy python3-pil
```

## Usage

1. Download the recording ZIP by appending `/output/export.zip?download=zip` to the recording URL. For example, change `https://vroom.um.ac.ir/abx123` to:

   ```text
   https://vroom.um.ac.ir/abx123/output/export.zip?download=zip
   ```

   This downloads the recording as `export.zip`.

2. Extract the ZIP. If the recording includes a shared PDF, download the original presentation and place it in the extracted directory, or specify its path with `--pdf`.

3. Run:

   ```bash
   python3 adobe_connect_export.py /path/to/extracted-recording --pdf /path/to/presentation.pdf -o recording.mkv
   ```

   If the PDF is missing, add `--recording-url https://vroom.um.ac.ir/abx123` to print its download link when available. Download the PDF in your browser and run the exporter again.

   Omit `--pdf` if the extracted directory contains exactly one PDF, or if the recording has no PDF presentation. Use `--skip-pdf` to export without PDF visuals.

Public chat is included as a selectable ASS subtitle track when available, and saved alongside the video as an `.ass` file. Enable the subtitle track in your video player to see it. The exporter supports one shared PDF per recording and renders video at 2 frames per second. It needs free disk space for temporary files in the output directory.

Run `python3 adobe_connect_export.py --help` for additional options, including adding chat to an existing video.
