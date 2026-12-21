"""Streaming, common gain correction/binning for the K3 comparison."""
import gzip
import json
from pathlib import Path
import struct
import subprocess
import numpy as np
from scipy.ndimage import gaussian_filter, map_coordinates
import tifffile
from .common import read_mrc_2d, write_mrc_2d, read_star_loop, write_star_table, sha256_file
from .dataset2_download import ROOT, quiet_wait

ANGPIX = 0.7988

def bin_frame(frame, gain, factor=4):
    if frame.shape != gain.shape or frame.shape[0] % factor or frame.shape[1] % factor:
        raise ValueError('Gain/frame/bin geometry mismatch')
    corrected = frame.astype(np.float32) * gain
    h,w = corrected.shape
    return corrected.reshape(h//factor,factor,w//factor,factor).sum(axis=(1,3))

def prepare_movie(movie, gain):
    quiet_wait()
    dest=ROOT/'work'/(movie['stem']+'.mrcs')
    dest.parent.mkdir(exist_ok=True)
    if dest.exists() and dest.stat().st_size == 1024 + 76*2046*2880*4:
        return dest
    partial=dest.with_suffix('.part')
    subprocess.run([str(ROOT/'bin_k3'), str(ROOT/'raw'/movie['file']),
                    str(ROOT/'assets/oriented_gain.mrc'), str(partial)],check=True)
    partial.replace(dest)
    return dest


def orientation():
    m=json.loads((ROOT/'movies.json').read_text())[0]
    gain,_,_=read_mrc_2d(ROOT/'assets/gain.mrc')
    summed=np.zeros_like(gain)
    with tifffile.TiffFile(ROOT/'raw'/m['file']) as tif:
        for page in list(tif.pages)[:16]:
            summed += page.asarray(maxworkers=1)[::-1]
    # Score fixed-pattern residual at detector pixel scale. All candidates use
    # identical data; lower residual power favours the correct orientation.
    scores={}
    choices={'identity':gain,'flip_y':gain[::-1], 'flip_x':gain[:,::-1], 'rotate180':gain[::-1,::-1]}
    for name,g in choices.items():
        z=summed*g
        hp=z-gaussian_filter(z,2)
        valid=np.isfinite(hp)&(g>0)&(g<5)
        scores[name]=float(np.std(hp[valid]))
    winner=min(scores,key=scores.get)
    result=dict(scores=scores,selected=winner,movie=m['file'],frames=16,
                gain_sha256=sha256_file(ROOT/'assets/gain.mrc'),row_order='TIFF flip y once')
    (ROOT/'orientation.json').write_text(json.dumps(result,indent=2)+'\n')
    print(result,flush=True)
    chosen=choices[winner].copy()
    write_mrc_2d(ROOT/'assets/oriented_gain.mrc',chosen,.1997)
    return chosen

def reference_lowpass_filter(r2, resolution=50.0):
    """Cosine transition from 0.9/d to 1/d; no reference signal above 1/d."""
    frequency = np.sqrt(r2)
    transition = np.clip((frequency - 0.9/resolution)/(0.1/resolution), 0, 1)
    return 0.5*(1+np.cos(np.pi*transition))

def assets():
    manifest=json.loads((ROOT/'movies.json').read_text())
    cols,rows=read_star_loop(ROOT/'assets/particles.star','particles')
    mi=cols.index('_rlnMicrographName');xi=cols.index('_rlnCoordinateX');yi=cols.index('_rlnCoordinateY')
    keep={m['stem'] for m in manifest}
    # Deposited micrographs were already binned fourfold: all coordinates fit
    # 2880x2046 (global maxima 2795.8x1958.8), and must not be divided again.
    out=[]
    for r in rows:
        stem=Path(r[mi]).stem
        if stem in keep:
            x,y=float(r[xi]),float(r[yi])
            if not 0<x<2880 or not 0<y<2046:raise ValueError('Coordinates out of bounds')
            out.append([str(x),str(y),'MotionCorr/job002/Movies/'+stem+'.mrc','1'])
    optics=write_star_table('optics',['_rlnOpticsGroupName','_rlnOpticsGroup','_rlnMicrographOriginalPixelSize','_rlnVoltage','_rlnSphericalAberration','_rlnAmplitudeContrast','_rlnImagePixelSize','_rlnImageSize','_rlnImageDimensionality'],[['opticsGroup1','1',str(ANGPIX),'300','2.7','0.1','0.9985','256','2']])
    coords=write_star_table('particles',['_rlnCoordinateX','_rlnCoordinateY','_rlnMicrographName','_rlnOpticsGroup'],out)
    (ROOT/'assets/coords.star').write_text(optics+'\n'+coords)
    with gzip.open(ROOT/'assets/reference.map.gz','rb') as f:
        hdr=f.read(1024);nx,ny,nz,mode=struct.unpack_from('<4i',hdr);ns=struct.unpack_from('<i',hdr,92)[0]
        if mode!=2:raise ValueError('Unexpected reference mode')
        f.read(ns);a=np.frombuffer(f.read(),dtype='<f4').reshape(nz,ny,nx)
    mx=struct.unpack_from('<i',hdr,28)[0];px=struct.unpack_from('<f',hdr,40)[0]/mx
    # Resample about the map centre, then low-pass to 50 A before any refinement.
    k=np.fft.fftfreq(nx,d=px);r2=k[:,None,None]**2+k[None,:,None]**2+k[None,None,:]**2
    filt=reference_lowpass_filter(r2,20)
    sm=np.fft.ifftn(np.fft.fftn(a)*filt).real.astype(np.float32)
    del a,r2,filt
    q=(np.arange(256)-128)*0.9985/px+nx/2
    grid=np.meshgrid(q,q,q,indexing='ij')
    ref=map_coordinates(sm,grid,order=1,mode='constant').astype(np.float32)
    del sm,grid
    def write_volume(path,data):
        header=bytearray(1024);n=data.shape[0]
        struct.pack_into('<4i',header,0,n,n,n,2);struct.pack_into('<3i',header,28,n,n,n)
        struct.pack_into('<3f',header,40,*([n*.9985]*3));struct.pack_into('<3f',header,52,90,90,90)
        struct.pack_into('<3i',header,64,1,2,3);header[208:212]=b'MAP ';header[212:216]=b'DD\0\0'
        with path.open('wb') as f:f.write(header);data.astype('<f4').tofile(f)
    write_volume(ROOT/'assets/reference20.mrc',ref)
    q=np.arange(256)-128;r=np.sqrt(q[:,None,None]**2+q[None,:,None]**2+q[None,None,:]**2)
    mask=np.where(r<70,1,np.where(r<78,0.5*(1+np.cos(np.pi*(r-70)/8)),0)).astype(np.float32)
    write_volume(ROOT/'assets/mask.mrc',mask)
    protocol=dict(movie_stems=[m['stem'] for m in manifest],angpix=ANGPIX,voltage=300,cs=2.7,
      extract_size=320,scale_size=256,bg_radius=90,diameter=140,symmetry='O',
      reference='reference20.mrc',ini_high=20,mask='mask.mrc',mtf='',coordinates='coords.star',assets=str(ROOT/'assets'),band_A=[8,2.5],defocus_min=2000,defocus_max=15000)
    (ROOT/'protocol.json').write_text(json.dumps(protocol,indent=2)+'\n')
    print('ASSETS READY',len(out),'particles',flush=True)

if __name__=='__main__':
    assets()
