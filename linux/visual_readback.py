"""Bounded visual input readback: OCR changed regions, never resend input."""
from pathlib import Path
import subprocess
import tempfile
import time
from PIL import Image, ImageChops


def changed_regions(before, after, tile=32, limit=6):
    if before.size != after.size:
        raise RuntimeError('Capture dimensions changed during input verification')
    difference = ImageChops.difference(before.convert('RGB'), after.convert('RGB')).convert('L')
    difference = difference.point(lambda value: 255 if value > 18 else 0)
    width, height = before.size
    changed = set()
    for y in range(0,height,tile):
        for x in range(0,width,tile):
            region = difference.crop((x,y,min(width,x+tile),min(height,y+tile)))
            if region.histogram()[255] >= 8:
                changed.add((x//tile,y//tile))
    regions = []
    while changed:
        pending=[changed.pop()]; component=[]
        while pending:
            x,y=pending.pop();component.append((x,y))
            for dx in (-1,0,1):
                for dy in (-1,0,1):
                    neighbor=(x+dx,y+dy)
                    if neighbor in changed:changed.remove(neighbor);pending.append(neighbor)
        xs,ys=zip(*component, strict=True)
        box=(max(0,min(xs)*tile-24),max(0,min(ys)*tile-16),
             min(width,(max(xs)+1)*tile+24),min(height,(max(ys)+1)*tile+16))
        regions.append((len(component),box))
    # Large scene transitions are not evidence of a text field changing.
    regions.sort(reverse=True)
    return [box for _,box in regions[:limit] if (box[2]-box[0])*(box[3]-box[1]) < width*height*.65]


def recognize(image, box, directory, label):
    crop=image.crop(box)
    if crop.width*crop.height < 400000:
        crop=crop.resize((crop.width*2,crop.height*2))
    path=Path(directory)/(label+'.png');crop.save(path);path.chmod(0o600)
    result=subprocess.run(['tesseract',str(path),'stdout','--psm','6'],
                          capture_output=True,text=True,timeout=3)
    if result.returncode:raise RuntimeError('Visual readback OCR unavailable')
    return ''.join(result.stdout.split()).casefold()


def verify(be, text, perform, state_dir, timeout=3):
    needle=''.join(text.split()).casefold()
    if not needle:
        raise RuntimeError('Cannot visually verify empty text; use an accessible field')
    Path(state_dir).mkdir(parents=True,exist_ok=True,mode=0o700)
    with tempfile.TemporaryDirectory(prefix='readback-',dir=state_dir) as directory:
        def capture(name):
            path=str(Path(directory)/(name+'.png'))
            if not be.screenshot(path):raise RuntimeError('Fresh verification screenshot unavailable')
            with Image.open(path) as img: result=img.convert('RGB').copy()
            return result,(getattr(be,'_last_capture',{}) or {}).get('captureId')
        before,scope=capture('before')
        perform()
        deadline=time.monotonic()+timeout
        cache={}; polls=0; ocr_calls=0
        previous_pixels=None
        while True:
            after,current_scope=capture('after');polls+=1
            if scope != current_scope:raise RuntimeError('Capture source changed; input delivery is unverified')
            pixels=after.tobytes()
            if pixels != previous_pixels:
                previous_pixels=pixels
                for box in changed_regions(before,after):
                    if time.monotonic() >= deadline:break
                    observed=recognize(after,box,directory,'after-region');ocr_calls+=1
                    if needle not in observed:continue
                    if box not in cache:
                        cache[box]=recognize(before,box,directory,'before-region');ocr_calls+=1
                    if observed.count(needle)>cache[box].count(needle):
                        return {'verified':True,'via':'changed-region-ocr','polls':polls,'ocrCalls':ocr_calls}
            if time.monotonic() >= deadline:
                raise RuntimeError('input delivery UNVERIFIED: changed screen regions did not confirm text; input may have arrived; do not retry blindly')
            time.sleep(.08)
