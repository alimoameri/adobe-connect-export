#!/usr/bin/env python3
"""Convert an extracted Adobe Connect archive to MKV with optional ASS chat."""
import argparse
from bisect import bisect_right
from contextlib import ExitStack
from html import unescape
import math
from pathlib import Path
import re
import shutil
import subprocess as sp
from tempfile import TemporaryDirectory
from textwrap import wrap
import unicodedata
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

WIDTH, HEIGHT, FPS, RATE = 1920, 1088, 2, 16000
FF = ['ffmpeg', '-nostdin', '-y', '-hide_banner', '-loglevel', 'error']
VIDEO = ['-an', '-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast',
         '-crf', '22', '-pix_fmt', 'yuv420p', '-video_track_timescale', '16000']


def run(*args):
    sp.run([*FF, *map(str, args)], check=True)


def xml_messages(path):
    return ET.parse(path).getroot().findall('Message')


def probe(path, field, stream=None):
    args = ['ffprobe', '-v', 'error']
    if stream:
        args += ['-select_streams', stream]
    args += ['-show_entries', field, '-of', 'csv=p=0', str(path)]
    return sp.check_output(args, text=True).strip()


def offset(clip):
    for message in xml_messages(clip.with_suffix('.xml')):
        if message.findtext('Method') == 'pacingTick':
            return max(0, (int(message.findtext('Number')) - int(message.get('time'))) / 1000)
    raise ValueError(f'No pacing tick in {clip.with_suffix(".xml")}')


def render_audio(root, work, duration):
    import numpy as np

    tracks = []
    for path in sorted(root.glob('cameraVoip*.flv')):
        if not probe(path, 'stream=index', 'a:0'):
            continue
        start = round(offset(path) * RATE)
        if start >= duration * RATE:
            continue
        pcm = work / (path.stem + '.pcm')
        print(f'Decoding {path.name}', flush=True)
        run('-threads', 1, '-i', path, '-map', '0:a:0',
            '-af', f'aresample={RATE}:async=1:first_pts=0', '-ac', 1,
            '-t', duration - start / RATE, '-f', 's16le', pcm)
        tracks.append((pcm, start, start + pcm.stat().st_size // 2))

    print('Mixing audio', flush=True)
    sound = work / 'audio.m4a'
    with ExitStack() as stack:
        sources = [(stack.enter_context(p.open('rb')), a, b) for p, a, b in tracks]
        with sp.Popen([*FF, '-f', 's16le', '-ar', str(RATE), '-ac', '1',
                       '-i', 'pipe:0', '-c:a', 'aac', '-b:a', '64k', str(sound)],
                      stdin=sp.PIPE) as encoder:
            with encoder.stdin as stream:
                limit = round(duration * RATE)
                for start in range(0, limit, RATE):
                    end = min(start + RATE, limit)
                    mix = np.zeros(end - start, dtype=np.int32)
                    for source, a, b in sources:
                        first, last = max(start, a), min(end, b)
                        if first < last:
                            source.seek((first - a) * 2)
                            mix[first-start:last-start] += np.frombuffer(
                                source.read((last - first) * 2), dtype='<i2')
                    stream.write(mix.clip(-32768, 32767).astype('<i2').tobytes())
            if encoder.wait():
                raise RuntimeError('Audio encoding failed')
    for pcm, _, _ in tracks:
        pcm.unlink()
    return sound


def pdf_events(root):
    events = []
    documents = set()
    for path in sorted(root.glob('ftcontent*.xml')):
        for event in xml_messages(path):
            for entry in event.findall('./Array/Object'):
                if entry.findtext('soEventName') == 'setPdfContentSo':
                    documents.add(entry.findtext('soName'))
            if event.findtext('String') != 'setPdfContentSo':
                continue
            for node in event.findall('./Array/Object'):
                if node.findtext('name') == 'memento' and node.findtext('newValue'):
                    fields = dict(part.split('-', 1) for part in node.findtext('newValue').split('|') if part)
                    if 'tPgNum' in fields and 'bPgNum' in fields:
                        clock = int(event.findtext('./Object/time') or event.get('time')) / 1000
                        events.append((clock, fields))
    if len(documents) > 1:
        raise ValueError('Multiple PDF shares found. This exporter supports one shared PDF per recording.')
    return sorted(events, key=lambda event: event[0]), next(iter(documents), None)


def pdf_download(root, document):
    match = re.search(r'(?:^|/)([0-9]+)_pdfContent', document or '')
    if not match:
        return None, None
    content_id = match.group(1)
    name = None
    for filename in ('indexstream.xml', 'mainstream.xml'):
        path = root / filename
        if not path.is_file():
            continue
        for message in xml_messages(path):
            for entry in message.findall('./Array/Object/newValue'):
                if entry.findtext('ctID') != content_id:
                    continue
                descriptor = entry.find('documentDescriptor')
                if descriptor is None:
                    continue
                name = descriptor.findtext('theName') or name
                link = descriptor.findtext('downloadUrl', '').strip()
                if link:
                    return name, link
    return name, None


def resolve_pdf(root, pdf, document, recording_url):
    if pdf is not None and pdf.is_file():
        return pdf
    if pdf is None:
        candidates = sorted(path for path in root.glob('*.pdf') if path.is_file())
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            raise ValueError('Multiple local PDFs found. Select the original presentation with --pdf.')

    name, link = pdf_download(root, document)
    message = [f'Shared PDF missing: {name or pdf or "original presentation"}']
    if link:
        parts = urlsplit(link)
        if parts.scheme in ('http', 'https') and parts.hostname:
            message.append(f'Download: {link}')
        elif not parts.scheme and not parts.netloc:
            if recording_url:
                message.append(f'Download: {urljoin(recording_url, link)}')
            else:
                message.append(f'Download path: {link}')
                message.append('Rerun with --recording-url URL to show the full download link.')
    else:
        message.append('The archive does not list a PDF download link.')
    message.append('Save the PDF in the extracted directory or pass its path with --pdf, then rerun.')
    message.append('Use --skip-pdf to export without PDF visuals.')
    raise ValueError('\n'.join(message))


def annotation_events(root):
    events = []
    for path in sorted(root.glob('ftcontent*.xml')):
        for message in xml_messages(path):
            event = message.findtext('String') or ''
            match = re.fullmatch(r'set_WB_So_(\d+)', event)
            if not match:
                continue
            page = int(match.group(1))
            time = int(message.findtext('./Object/time') or message.get('time')) / 1000
            for entry in message.findall('./Array/Object'):
                shape = entry.findtext('name') or ''
                if not shape.isdecimal():
                    continue
                op = entry.findtext('code')
                data = entry.find('newValue')
                if op == 'delete':
                    events.append((time, page, shape, None))
                elif op == 'change' and data is not None and data.find('pts') is not None:
                    events.append((time, page, shape, data))
    return sorted(events, key=lambda event: event[0])


def draw_annotations(page, shapes, coordinate_size):
    from PIL import Image, ImageDraw

    sx, sy = page.width / coordinate_size[0], page.height / coordinate_size[1]
    result = page.convert('RGBA')
    for data in sorted(shapes, key=lambda node: float(node.findtext('depth', '0'))):
        x, y = (float(data.findtext(axis, '0')) for axis in ('x', 'y'))
        width, height = (float(data.findtext(axis, '0')) for axis in ('width', 'height'))
        points = [((x + width * float(point.findtext('x'))) * sx,
                   (y + height * float(point.findtext('y'))) * sy)
                  for point in data.findall('./pts/Object')]
        if len(points) < 2:
            continue
        color = data.findtext('strokeCol', '0')
        rgb = int(color[1:], 16) if color.startswith('#') else int(float(color))
        alpha = round(255 * min(1, max(0, float(data.findtext('alpha', '1')))))
        fill = (rgb >> 16 & 255, rgb >> 8 & 255, rgb & 255, alpha)
        weight = max(1, round(float(data.findtext('strokeWeight', '2')) * sx))
        ink = Image.new('RGBA', result.size)
        ImageDraw.Draw(ink).line(points, fill=fill, width=weight, joint='curve')
        result.alpha_composite(ink)
    return result.convert('RGB')


def viewport_timeline(events, annotations, stop):
    """Snapshot the visible pages and their ink at each output video frame."""
    buckets = {}
    for time, view in events:
        frame = math.ceil(time * FPS)
        if frame / FPS < stop:
            buckets.setdefault(frame, []).append((time, 0, view))
    for time, page, shape, data in annotations:
        frame = math.ceil(time * FPS)
        if frame / FPS < stop:
            buckets.setdefault(frame, []).append((time, 1, (page, shape, data)))

    annotations_on_page = {}
    view = None
    previous = None
    for frame, changes in sorted(buckets.items()):
        for _, kind, change in sorted(changes, key=lambda change: (change[0], change[1])):
            if kind == 0:
                view = change
                continue
            page, shape, data = change
            strokes = annotations_on_page.setdefault(page, {})
            if data is None:
                strokes.pop(shape, None)
            else:
                strokes[shape] = data
        if view is None:
            continue
        visible = {page: tuple(annotations_on_page.get(page, {}).values()) for page in
                   range(int(view['tPgNum']), int(view['bPgNum']) + 1)}
        state = (view, visible)
        if state != previous:
            yield frame / FPS, view, visible
            previous = state


def write_concat(path, entries):
    with path.open('w', encoding='utf-8') as file:
        file.write('ffconcat version 1.0\n')
        for item, duration in entries:
            escaped = str(item).replace("'", "'\\''")
            file.write(f"file '{escaped}'\n")
            if duration is not None:
                file.write(f'duration {duration:.6f}\n')


def render_view(fields, pages, page_base, output, ink, coordinate_size):
    from PIL import Image

    first = int(fields['tPgNum']) + (page_base == 0)
    last = int(fields['bPgNum']) + (page_base == 0)
    if not 1 <= first <= last <= len(pages):
        raise ValueError(f'Pages {first}–{last} are outside the PDF ({len(pages)} pages). Check --pdf and --page-base.')
    with Image.open(pages[first - 1]) as page:
        page_height = round(WIDTH * page.height / page.width)
    gap = round(page_height * 0.02)
    paper = Image.new('RGB', (WIDTH, (page_height + gap) * (last - first) + page_height), '#303030')
    for number in range(first, last + 1):
        with Image.open(pages[number - 1]) as page:
            resized = page.resize((WIDTH, page_height), Image.Resampling.LANCZOS)
            strokes = ink.get(number - (page_base == 0), ())
            if strokes:
                resized = draw_annotations(resized, strokes, coordinate_size)
            paper.paste(resized, (0, (number - first) * (page_height + gap)))
    y0 = round(float(fields.get('tPgPct', '0')) * page_height)
    y1 = (last - first) * (page_height + gap) + round(float(fields.get('bPgPct', '1')) * page_height)
    if y1 <= y0:
        y0, y1 = 0, paper.height
    view = paper.crop((0, y0, WIDTH, y1))
    view.thumbnail((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
    canvas = Image.new('RGB', (WIDTH, HEIGHT), '#303030')
    canvas.paste(view, ((WIDTH - view.width)//2, (HEIGHT - view.height)//2))
    canvas.save(output, quality=94, subsampling=0)


def screen_interval(root, clip):
    """Align the decodable screen frames with the recording clock."""
    packet_times = probe(clip, 'packet=pts_time', 'v:0').splitlines()
    timestamps = [float(t) for t in packet_times if t and t != 'N/A']
    if not timestamps:
        raise ValueError(f'No screen video packets in {clip.name}')
    stream_start = None
    stream_stop = None
    index = root / 'indexstream.xml'
    if index.exists():
        for event in xml_messages(index):
            action = event.findtext('String')
            if action not in ('streamAdded', 'streamRemoved'):
                continue
            for stream in event.findall('./Array/Object'):
                if (stream.findtext('streamName') or '').lstrip('/') != clip.stem:
                    continue
                start = stream.findtext('startTime')
                end = event.findtext('./Object/time') or event.get('time')
                if start:
                    stream_start = int(start) / 1000
                if action == 'streamRemoved' and end:
                    stream_stop = int(end) / 1000
    base = stream_start if stream_start is not None else offset(clip)
    start = round((base + min(timestamps)) * FPS) / FPS
    end = base + max(timestamps)
    if stream_stop is not None:
        # Keep the final decoded frame up to the stop event if the times nearly agree.
        end = min(stream_stop, end + 1 / FPS)
    return start, max(start + 1 / FPS, math.ceil(end * FPS) / FPS)


def render_video(root, work, duration, pdf, page_base, events):
    screens = []
    for clip in sorted(root.glob('screenshare*.flv')):
        start, end = screen_interval(root, clip)
        end = min(duration, end)
        if end > start:
            screens.append((start, end, clip))
    screens.sort()
    if pdf:
        ink = annotation_events(root)
        coordinate_size = None
        if ink:
            pdfinfo = sp.check_output(['pdfinfo', str(pdf)], text=True)
            size = re.search(r'^Page size:\s*([\d.]+) x ([\d.]+) pts', pdfinfo, re.MULTILINE)
            if not size:
                raise ValueError(f'Could not identify page dimensions for annotations in {pdf}')
            coordinate_size = tuple(map(float, size.groups()))
            print(f'Found {len(ink)} recorded drawing updates and erasures', flush=True)
        sp.run(['pdftoppm', '-png', '-scale-to', str(WIDTH), str(pdf), str(work / 'page')], check=True)
        pages = sorted(work.glob('page-*.png'), key=lambda p: int(p.stem.split('-')[-1]))
        events = [(0 if i == 0 and t <= 1 else t, fields) for i, (t, fields) in enumerate(events)]
    viewport_states = list(viewport_timeline(events, ink, duration)) if pdf else []
    files = []
    cursor = 0
    pad = f'scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:force_divisible_by=2,pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1'

    def segment(start, end, clip=None):
        if end <= start:
            return
        output = work / f'video-{len(files):03}.mp4'
        length = end - start
        args = ['-filter_threads', '1', '-threads', '1']
        if clip:
            print(f'Rendering {clip.name} at {start:.1f}s', flush=True)
            args += ['-i', clip, '-map', '0:v:0', '-vf', f'setpts=PTS-STARTPTS,fps={FPS},{pad},tpad=stop_mode=clone:stop_duration=2']
        elif any(start <= time < end for time, _, _ in viewport_states):
            print(f'Rendering PDF viewport events at {start:.1f}s', flush=True)
            views = [item for item in viewport_states if start <= item[0] < end]
            earlier = [item for item in viewport_states if item[0] < start]
            if earlier and views[0][0] > start:
                views.insert(0, (start, *earlier[-1][1:]))
            entries = []
            if views[0][0] > start:
                from PIL import Image
                blank = work / 'intro.jpg'
                Image.new('RGB', (WIDTH, HEIGHT), 'black').save(blank, quality=94, subsampling=0)
                entries.append((blank, views[0][0] - start))
            for i, (time, fields, strokes) in enumerate(views):
                view = work / f'view-{len(files):03}-{i:04}.jpg'
                render_view(fields, pages, page_base, view, strokes, coordinate_size)
                end_time = views[i + 1][0] if i + 1 < len(views) else end
                entries.append((view, end_time - time))
            entries.append((view, None))
            playlist = work / 'slides.ffconcat'
            write_concat(playlist, entries)
            args += ['-f', 'concat', '-safe', '0', '-i', playlist,
                     '-vf', f'fps={FPS},setsar=1,tpad=stop_mode=clone:stop_duration=1']
        else:
            args += ['-f', 'lavfi', '-i', f'color=black:s={WIDTH}x{HEIGHT}:r={FPS}:d={length}']
        run('-stats_period', 15, '-stats', *args, '-t', length, *VIDEO, output)
        actual = float(probe(output, 'format=duration'))
        if abs(actual - length) > 0.06:
            raise ValueError(f'{output.name} rendered {actual}s, expected {length}s')
        files.append((output, None))

    for start, end, clip in screens:
        if start < cursor:
            raise ValueError('Overlapping screen shares require choosing a layout before export.')
        segment(cursor, start)
        segment(start, end, clip)
        cursor = end
    segment(cursor, duration)
    playlist = work / 'video.ffconcat'
    write_concat(playlist, files)
    return playlist


def render_chat(root, output, duration):
    end_cs = round(duration * 100)
    events = [event for path in sorted(root.glob('ftchat*.xml')) for event in xml_messages(path)]
    messages = []
    for m in events:
        if m.findtext('String') != 'sendMessage6':
            continue
        for o in m.findall('Object'):
            if o.findtext('type') != '0' or o.findtext('toName', '').strip() or o.findtext('toPID', '').strip():
                continue
            sender = ' '.join(unescape(o.findtext('fromName', '')).split())
            text = ' '.join(unescape(o.findtext('text', '')).split())
            if not text:
                continue
            time = round(int(m.findtext('./Object/time') or m.get('time')) / 10)
            if not 0 <= time < end_cs:
                continue
            expire = min(end_cs, time + max(900, min(2600, 100 * len(text.split()))))
            messages.append((time, expire, sender or 'Guest', text))
    messages.sort(key=lambda item: item[0])
    times = [m[0] for m in messages]
    boundaries = sorted({t for m in messages for t in m[:2]})

    def timestamp(centis):
        seconds, fraction = divmod(centis, 100)
        minutes, seconds = divmod(seconds, 60)
        hours, minutes = divmod(minutes, 60)
        return f'{hours}:{minutes:02}:{seconds:02}.{fraction:02}'

    def ass_text(value):
        return value.replace('\\', '＼').replace('{', '｛').replace('}', '｝')

    def direction(value):
        for char in value:
            kind = unicodedata.bidirectional(char)
            if kind in {'AL', 'R', 'L'}:
                return '\u200f' if kind in {'AL', 'R'} else '\u200e'
        return '\u200e'

    def lineblock(value, length):
        mark = direction(value)
        return [mark + ass_text(line) for line in wrap(value, width=length)]

    header = """[Script Info]
Title: Adobe Connect classroom chat
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1088
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Chat,DejaVu Sans,23,&H00FFFFFF,&H00FFFFFF,&H301C1713,&H00000000,0,0,0,0,100,100,0,0,3,4,0,9,20,20,20,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    with output.open('w', encoding='utf-8') as out:
        out.write(header)
        for start, end in zip(boundaries, boundaries[1:]):
            visible = [m for m in messages[:bisect_right(times, start)] if m[1] > start][-4:]
            y = 55
            for _, _, sender, text in visible:
                sender_lines = lineblock(sender, 28)
                text_lines = lineblock(text, 28)
                lines = r'\N'.join(sender_lines) + r'{\c&HFFFFFF&\b0}\N' + r'\N'.join(text_lines)
                out.write(f'Dialogue: 0,{timestamp(start)},{timestamp(end)},Chat,,0,0,0,,'
                          + rf'{{\pos(1880,{y})\c&HEED59A&\b1}}' + lines + '\n')
                y += 34 * (len(sender_lines) + len(text_lines)) + 15
    return len(messages)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path, help='Directory containing the extracted FLV and XML files')
    parser.add_argument('-o', '--output', type=Path, required=True, help='Output .mkv path')
    parser.add_argument('--pdf', type=Path, help='Original presentation PDF, if not the sole PDF in the archive')
    parser.add_argument('--recording-url', help='Original Adobe Connect recording URL, used for PDF download links')
    parser.add_argument('--video', type=Path, help='Skip rendering and add chat to an existing video')
    parser.add_argument('--skip-pdf', action='store_true', help='Export without PDF visuals')
    parser.add_argument('--page-base', type=int, choices=(0, 1), default=0, help='PDF event numbering convention')
    parser.add_argument('--duration', type=float, help='Limit an export to this many seconds')
    args = parser.parse_args()
    root = args.archive.resolve()
    output = args.output.resolve()
    if not root.is_dir():
        parser.error('Extract the Adobe Connect ZIP to a directory first.')
    if output.suffix.lower() != '.mkv':
        parser.error('Use an .mkv output to preserve the ASS track.')
    sidecar = output.with_suffix('.ass')
    partial = output.with_suffix('.partial.mkv')
    if any(p.exists() for p in (output, partial, sidecar)):
        parser.error('An output, partial output, or ASS sidecar already exists. Choose a new output name.')
    if args.duration is not None and (not math.isfinite(args.duration) or args.duration < 0.5):
        parser.error('--duration must be at least 0.5 seconds.')
    if args.recording_url:
        url = urlsplit(args.recording_url)
        if url.scheme not in ('http', 'https') or not url.hostname:
            parser.error('--recording-url must be a full HTTP or HTTPS URL.')
    pdf = args.pdf
    events = []
    if not args.video:
        if not args.skip_pdf:
            events, document = pdf_events(root)
        if events:
            pdf = resolve_pdf(root, pdf, document, args.recording_url)
        elif pdf:
            raise ValueError('No supported PDF viewport events found.')
    source = args.video or root / 'mainstream.flv'
    duration = float(probe(source, 'format=duration'))
    if args.duration is not None:
        duration = min(duration, args.duration)
    if not args.video:
        duration = math.floor(duration * FPS) / FPS

    with TemporaryDirectory(prefix='adobe-connect-', dir=output.parent) as temp:
        work = Path(temp)
        chat = work / 'chat.ass'
        count = render_chat(root, chat, duration)
        if args.video:
            command = ['-i', args.video]
            mapping = ['-map', '0:v:0', '-map', '0:a:0?']
            track = 1
        else:
            playlist = render_video(root, work, duration, pdf, args.page_base, events)
            sound = render_audio(root, work, duration)
            command = ['-f', 'concat', '-safe', '0', '-i', playlist, '-i', sound]
            mapping = ['-map', '0:v:0', '-map', '1:a:0']
            track = 2
        if count:
            command += ['-i', chat]
            mapping += ['-map', f'{track}:s:0', '-disposition:s:0', '0',
                        '-metadata:s:s:0', 'title=Adobe Connect Chat']
            font = Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
            if font.is_file():
                mapping += ['-attach', font, '-metadata:s:t:0', 'mimetype=application/x-truetype-font']
        run(*command, *mapping, '-t', duration, '-c', 'copy', partial)
        if not probe(partial, 'stream=index', 'v:0') or (count and probe(partial, 'stream=codec_name', 's:0') != 'ass'):
            raise RuntimeError('Could not verify the output video or chat track.')
        partial.replace(output)
        if count:
            shutil.copyfile(chat, sidecar)
        print(f'Created {output} ({count} public chat messages)', flush=True)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, RuntimeError, sp.CalledProcessError) as error:
        raise SystemExit(str(error))
