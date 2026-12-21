// SPDX-License-Identifier: GPL-2.0-or-later
// Common preprocessing only: multiply the MRC-oriented gain, sum 4x4 pixels.
#include <tiffio.h>
#include <array>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <vector>
#include <fcntl.h>
#include <unistd.h>
#include <omp.h>

int main(int argc, char** argv) {
    if (argc != 4) { std::cerr << "bin_k3 movie.tif oriented_gain.mrc out.mrcs\n"; return 2; }
    try {
        std::ifstream gainfile(argv[2], std::ios::binary);
        std::array<char,1024> header{};
        if (!gainfile.read(header.data(),header.size())) throw std::runtime_error("Gain header");
        auto integer = [&](int offset) { int32_t v; std::memcpy(&v,header.data()+offset,4); return v; };
        const int w=integer(0),h=integer(4),ns=integer(92);
        if (w!=11520 || h!=8184 || integer(8)!=1 || integer(12)!=2 || ns<0)
            throw std::runtime_error("Expected 11520x8184 float32 gain");
        std::vector<float> gain(size_t(w)*h);
        gainfile.seekg(1024+ns);
        if (!gainfile.read(reinterpret_cast<char*>(gain.data()),gain.size()*4)) throw std::runtime_error("Truncated gain");
        TIFF* first=TIFFOpen(argv[1],"r");
        if (!first) throw std::runtime_error("TIFF open");
        const int n=TIFFNumberOfDirectories(first); TIFFClose(first);
        if(n!=76) throw std::runtime_error("Expected 76 frames");
        const int nx=w/4,ny=h/4;
        header.fill(0);
        auto put = [&](int offset, auto v) { std::memcpy(header.data()+offset,&v,4); };
        put(0,nx);put(4,ny);put(8,n);put(12,int32_t(2));
        put(28,nx);put(32,ny);put(36,n);
        put(40,float(nx*.7988));put(44,float(ny*.7988));put(48,float(n*.7988));
        put(52,90.f);put(56,90.f);put(60,90.f);
        put(64,int32_t(1));put(68,int32_t(2));put(72,int32_t(3));
        std::memcpy(header.data()+208,"MAP ",4);header[212]=header[213]=0x44;
        const int fd=open(argv[3],O_CREAT|O_TRUNC|O_WRONLY,0664);
        if(fd<0)throw std::runtime_error("Output open");
        const off_t framesize=off_t(nx)*ny*4;
        if(ftruncate(fd,1024+framesize*n) || pwrite(fd,header.data(),1024,0)!=1024)throw std::runtime_error("Output header");
        int failed=0;
        #pragma omp parallel for num_threads(8) reduction(|:failed)
        for(int z=0;z<n;z++) {
            TIFF* t=TIFFOpen(argv[1],"r");
            if(!t || !TIFFSetDirectory(t,z)) { failed=1; if(t)TIFFClose(t);continue; }
            uint32_t tw=0,th=0;uint16_t bits=0,samples=1;
            TIFFGetField(t,TIFFTAG_IMAGEWIDTH,&tw);TIFFGetField(t,TIFFTAG_IMAGELENGTH,&th);
            TIFFGetField(t,TIFFTAG_BITSPERSAMPLE,&bits);TIFFGetFieldDefaulted(t,TIFFTAG_SAMPLESPERPIXEL,&samples);
            if(tw!=uint32_t(w)||th!=uint32_t(h)||bits!=8||samples!=1) {failed=1;TIFFClose(t);continue;}
            std::vector<uint8_t> raw(size_t(w)*h);
            size_t offset=0;
            for(tstrip_t strip=0;strip<TIFFNumberOfStrips(t);strip++) {
                auto got=TIFFReadEncodedStrip(t,strip,raw.data()+offset,raw.size()-offset);
                if(got<0 || size_t(got)>raw.size()-offset){failed=1;break;}
                offset+=size_t(got);
            }
            TIFFClose(t);
            if(offset!=raw.size()){failed=1;continue;}
            std::vector<float> out(size_t(nx)*ny);
            for(int y=0;y<ny;y++)for(int x=0;x<nx;x++) {
                // Match numpy's contiguous four-pixel sums followed by row sums.
                float sum=0;
                for(int dy=0;dy<4;dy++) {
                    const size_t gi=size_t(4*y+dy)*w+4*x;
                    const size_t ri=size_t(h-1-(4*y+dy))*w+4*x;
                    float row=0;
                    for(int dx=0;dx<4;dx++)row+=float(raw[ri+dx])*gain[gi+dx];
                    sum+=row;
                }
                out[size_t(y)*nx+x]=sum;
            }
            if(pwrite(fd,out.data(),framesize,1024+framesize*z)!=framesize)failed=1;
        }
        if(close(fd))failed=1;
        if(failed)throw std::runtime_error("Frame decode or write failed");
    } catch(const std::exception& e) {std::cerr<<e.what()<<'\n';return 1;}
    return 0;
}
