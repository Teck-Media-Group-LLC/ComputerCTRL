"""Bind visual targets to their observed window and local pixels."""
import base64
import time
import zlib
from PIL import Image, ImageChops, ImageFilter, ImageStat


def _patch(image, box):
    return image.crop(box).convert('L').resize((64, 24)).filter(ImageFilter.FIND_EDGES)


def make_guard(mark, image, origin=(0, 0), window=None, screen_size=None, captured_at=None, scope=None):
    x, y = int(mark['x']) - origin[0], int(mark['y']) - origin[1]
    w, h = int(mark['w']), int(mark['h'])
    box = (max(0, x-3), max(0, y-3), min(image.width, x+w+3), min(image.height, y+h+3))
    return {'at': time.time() if captured_at is None else captured_at, 'window': window, 'size': list(image.size),
            'screenSize': list(screen_size) if screen_size else None,
            'scope': scope,
            'origin': list(origin), 'box': list(box),
            'pixels': base64.b64encode(zlib.compress(_patch(image, box).tobytes())).decode()}


def validate_guard(guard, image, window=None, max_age=30, scope=None):
    if time.time() - guard['at'] > max_age:
        raise RuntimeError('Target observation expired; scan again before clicking')
    if scope is not None and guard.get('scope') != scope:
        raise RuntimeError('Captured screen/session changed; scan again before clicking')
    if guard.get('window') and window != guard['window']:
        raise RuntimeError('Active window changed; scan again before clicking')
    if guard.get('screenSize') and list(image.size) != guard['screenSize']:
        raise RuntimeError('Display geometry changed; scan again')
    ox, oy = guard['origin']
    width, height = guard['size']
    if ox + width > image.width or oy + height > image.height:
        raise RuntimeError('Display geometry changed; scan again')
    image = image.crop((ox, oy, ox+width, oy+height))
    previous = Image.frombytes('L', (64,24), zlib.decompress(base64.b64decode(guard['pixels'])))
    difference = ImageStat.Stat(ImageChops.difference(previous, _patch(image, guard['box']))).mean[0]
    if difference > 8:
        raise RuntimeError('Target pixels changed; scan again before clicking')
    return difference
