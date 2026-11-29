#!/usr/bin/env python3
"""Offline comparison: same pixels/edits, varied change-grid granularity."""
import json, statistics, sys, tempfile, time
from pathlib import Path
from PIL import Image, ImageDraw
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pointer_surroundings import RegionObserver

def main():
    results=[]
    with tempfile.TemporaryDirectory() as directory:
        path=Path(directory)/'frame.png'
        baseline=Image.new('RGB',(480,320),'white')
        draw=ImageDraw.Draw(baseline)
        for y in range(20,300,35):draw.text((30,y),'A stable application label',fill='black')
        class Backend:
            def _in(self,*args):
                return {'ok':True,'captureId':'fixture','screenIndex':0,'screenSize':[480,320],
                        'region':[0,0,480,320],'anchor':{'x':240,'y':160},'pointer':{},'ageMs':0}
        for size in (32,64,128):
            observer=RegionObserver(size);baseline.save(path)
            observer.observe(Backend(),path,ocr=False)
            timings=[]
            for _ in range(100):
                t=time.perf_counter();observer.observe(Backend(),path,ocr=False)
                timings.append((time.perf_counter()-t)*1000)
            edited=baseline.copy();ImageDraw.Draw(edited).rectangle((235,155,244,164),fill='red');edited.save(path)
            result=observer.observe(Backend(),path,ocr=False)
            cells=result['grid']['changedCells']
            for x in range(235,245):
                for y in range(155,165):
                    assert any(cx<=x<cx+size and cy<=y<cy+size for cx,cy in cells)
            covered=sum(min(size,480-x)*min(size,320-y) for x,y in cells)
            results.append({'cellSize':size,'cells':result['grid']['cellCount'],
                            'medianObservationMs':round(statistics.median(timings),3),
                            'changedCells':len(cells),'changedPixelArea':100,'flaggedPixelArea':covered})
    print(json.dumps({'scope':'Synthetic 480x320 crop; decoding and hashing only, no capture or OCR',
                      'samplesPerSize':100,'results':results},indent=2))
if __name__=='__main__':main()
