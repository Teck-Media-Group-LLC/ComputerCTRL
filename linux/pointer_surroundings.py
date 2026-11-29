"""Read-only local screen map. OCR boxes are text evidence, not click targets."""
import hashlib
import math
import time
from collections import OrderedDict
from PIL import Image


class RegionObserver:
    def __init__(self, cell_size=64):
        if cell_size not in (32, 64, 128):
            raise ValueError('Cell size must be 32, 64 or 128 pixels')
        self.cell_size = cell_size
        self.scope = None
        self.regions = OrderedDict()
        self.max_regions = 8

    def observe(self, backend, path, x=None, y=None, width=480, height=320, ocr=True, recognize=None, wait_text=None, timeout=3):
        if not .05 <= timeout <= 10:
            raise ValueError('Timeout must be 0.05–10 seconds')
        if wait_text is not None and (not ocr or not wait_text.strip()):
            raise ValueError('Waiting for text requires OCR and nonempty text')
        started=time.perf_counter(); attempts=0; bound=None
        while True:
            result=self._observe_once(backend,path,x,y,width,height,ocr,recognize)
            if wait_text is None:return result
            identity=(result['captureId'],result['screenIndex'],tuple(result['screenSize']),tuple(result['region']))
            if bound is not None and identity!=bound:
                raise RuntimeError('Capture source or anchor changed while waiting; take a fresh observation')
            bound=identity;attempts+=1
            matched=any(wait_text.casefold() in t['text'].casefold() for t in result['targets'])
            if matched or time.perf_counter()-started>=timeout:
                result['wait']={'matched':matched,'attempts':attempts,'timeoutSeconds':timeout}
                result['timingMs']['total']=round((time.perf_counter()-started)*1000,2)
                return result
            time.sleep(.05)

    def _observe_once(self, backend, path, x=None, y=None, width=480, height=320, ocr=True, recognize=None):
        if (x is None) != (y is None):
            raise ValueError('Supply both x and y, or neither')
        if not (64 <= width <= 1024 and 64 <= height <= 1024):
            raise ValueError('Region dimensions must be 64–1024 pixels')
        started=time.perf_counter()
        frame=backend._in('frame_region',path,'auto' if x is None else x,'auto' if y is None else y,width,height)
        if not isinstance(frame,dict) or not frame.get('ok'):
            raise RuntimeError(f'Surroundings unavailable: {frame}')
        received=time.perf_counter();received_wall=time.time()
        with Image.open(path) as picture:
            picture=picture.convert('RGB')
            digest=hashlib.blake2s(picture.tobytes()).hexdigest()
            cells={}
            for top in range(0,picture.height,self.cell_size):
                for left in range(0,picture.width,self.cell_size):
                    box=(left,top,min(left+self.cell_size,picture.width),min(top+self.cell_size,picture.height))
                    cells[(left,top)]=hashlib.blake2s(picture.crop(box).tobytes(),digest_size=8).hexdigest()
        scope=(frame['captureId'],frame['screenIndex'],tuple(frame['screenSize']))
        if scope!=self.scope:self.regions.clear();self.scope=scope
        key=tuple(frame['region'])
        previous=self.regions.get(key)
        reset=previous is None
        changed=[point for point,value in cells.items() if reset or previous['cells'].get(point)!=value]
        hit=bool(ocr and previous is not None and digest==previous.get('ocrDigest'))
        recognition_ms=0
        marks=previous['marks'] if previous else []
        ocr_digest=previous.get('ocrDigest') if previous else None
        if ocr and not hit:
            before=time.perf_counter()
            marks=recognize(path) if recognize else []
            recognition_ms=(time.perf_counter()-before)*1000
            ocr_digest=digest
        self.regions[key]={'cells':cells,'marks':marks,'ocrDigest':ocr_digest}
        self.regions.move_to_end(key)
        while len(self.regions)>self.max_regions:self.regions.popitem(last=False)
        ox,oy,_,_=frame['region'];anchor=frame['anchor']
        targets=[]
        for mark in marks if ocr else []:
            left,top=ox+mark['x'],oy+mark['y'];w,h=mark['w'],mark['h']
            dx=max(left-anchor['x'],0,anchor['x']-(left+w))
            dy=max(top-anchor['y'],0,anchor['y']-(top+h))
            targets.append({'text':mark['text'],'bounds':[left,top,w,h],
                'center':[left+w//2,top+h//2], 'distanceFromAnchor':round(math.hypot(dx,dy),1),
                'containsAnchor':left<=anchor['x']<left+w and top<=anchor['y']<top+h,
                'ocrConfidence':mark.get('conf'),'source':'ocr','role':'text-region','actionability':'unknown'})
        targets.sort(key=lambda target:target['distanceFromAnchor'])
        processing_ms=(time.perf_counter()-received)*1000
        source_age=frame.get('ageMs')
        age=round(source_age+processing_ms,2) if source_age is not None else None
        pointer=dict(frame['pointer'])
        if pointer.get('ageMs') is not None:pointer['ageMs']+=round((time.perf_counter()-started)*1000)
        return {'ok':True,'artifact':str(path),'captureId':frame['captureId'],'screenIndex':frame['screenIndex'],
            'screenSize':frame['screenSize'],'region':frame['region'],'anchor':anchor,'pointer':pointer,
            'observedAt':received_wall-source_age/1000 if source_age is not None else None,
            'completedAt':time.time(),'frameAgeMs':age,'sourceFrameAgeMs':source_age,
            'contentAgeMs':round(frame['contentAgeMs']+processing_ms,2) if frame.get('contentAgeMs') is not None else None,
            'coordinateSpace':'selected-screenshot-pixels','imageOrigin':[ox,oy],
            'imageCoordinateSpace':'crop-local-pixels',
            'coordinateMapping':'Add imageOrigin to coordinates read from the crop. Target bounds and centers are already screenshot-relative.',
            'grid':{'cellSize':self.cell_size,'reset':reset,'changedCellCount':len(changed),'cellCount':len(cells),
                    'changedCells':[[ox+a,oy+b] for a,b in changed]},
            'ocrEnabled':bool(ocr),'ocrCacheHit':hit,'cachedRegionCount':len(self.regions),'targets':targets[:30],
            'focusVerified':False,'notice':'Text boxes are not verified widgets or keyboard focus. The cursor can obscure text; a nearby blank anchor can help. Wait for the expected visible state before continuing after input.',
            'timingMs':{'ocr':round(recognition_ms,2),'total':round((time.perf_counter()-started)*1000,2)}}


observer=RegionObserver()
