/***************************************************************************
 *
 * Author: "Takanori Nakane"
 * MRC Laboratory of Molecular Biology
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 * GNU General Public License for more details.
 *
 * This complete copyright notice must be included in any revised version of the
 * source code. Additional authorship citations may be added, but existing
 * author citations must be preserved.
 ***************************************************************************/

#ifndef RWTIFF_H
#define RWTIFF_H

#ifdef HAVE_CONFIG_H
#include "config.h"
#endif

// I/O prototypes
/** TIFF Reader
  * @ingroup TIFF
*/
int readTIFF(TIFF* ftiff, long int img_select, bool readdata=false, bool isStack=false, const FileName &name="", TiffErrorContext* err_ctx=nullptr)
{
//#define DEBUG_TIFF
#ifdef DEBUG_TIFF
	printf("DEBUG readTIFF: Reading TIFF file. img_select %d\n", img_select);
#endif

	long int _xDim,_yDim,_zDim;
	long int _nDim;

	// These are libtiff's types.
	uint32_t width, length; // apparent dimensions in the file
	uint16_t sampleFormat, bitsPerSample, resolutionUnit;
	float xResolution;
	
	if (!err_ctx)
		err_ctx = g_tls_tiff_error_context;
	TiffErrorScope scope(err_ctx);

	if (err_ctx) err_ctx->clear();

	if (TIFFGetField(ftiff, TIFFTAG_IMAGEWIDTH, &width) != 1 ||
	    TIFFGetField(ftiff, TIFFTAG_IMAGELENGTH, &length) != 1)
	{
		std::string detail = (err_ctx && err_ctx->has_error) ? (": " + err_ctx->last_error) : "";
		REPORT_ERROR(name + ": The input TIFF file does not have the width or height field" + detail + ".");
	}

	// true image dimensions
	_xDim = width;
	_yDim = length;
	_zDim = 1;
	_nDim = 1;
	TIFFGetFieldDefaulted(ftiff, TIFFTAG_BITSPERSAMPLE, &bitsPerSample);
	TIFFGetFieldDefaulted(ftiff, TIFFTAG_SAMPLEFORMAT, &sampleFormat);

	// Find the number of frames.
	// TIFFNumberOfDirectories walks the IFD offset chain. If the file is truncated
	// or has corrupted directory structures, LibTIFF reports an error and returns
	// the count reached prior to the corruption. We intercept LibTIFF errors to
	// distinguish legitimate EOF (error count == 0) from truncated/corrupted IFD chains.
	if (err_ctx) err_ctx->clear();
	_nDim = TIFFNumberOfDirectories(ftiff);
	if (err_ctx && err_ctx->has_error)
	{
		REPORT_ERROR(name + ": Corrupted TIFF directory structure: " + err_ctx->last_error);
	}
	if (_nDim <= 0)
	{
		REPORT_ERROR(name + ": No valid TIFF directories found.");
	}
	// and go back to the start
	if (err_ctx) err_ctx->clear();
	if (TIFFSetDirectory(ftiff, 0) == 0 || (err_ctx && err_ctx->has_error))
	{
		std::string detail = (err_ctx && err_ctx->has_error) ? (": " + err_ctx->last_error) : "";
		REPORT_ERROR(name + ": Failed to set TIFF directory 0" + detail);
	}

#ifdef DEBUG_TIFF
	printf("TIFF width %d, length %d, nDim %d, sample format %d, bits per sample %d\n", 
	       width, length, _nDim, sampleFormat, bitsPerSample);
#endif

	// Detect 4-bit packed TIFFs. This is IMOD's own extension.
	// It is not easy to detect this format. Here we check only the image size.
	// See IMOD's iiTIFFCheck() in libiimod/iitif.c and sizeCanBe4BitK2SuperRes() in libiimod/mrcfiles.c.
	bool packed_4bit = false;
	if (bitsPerSample == 8 && ((width == 5760 && length == 8184)  || (width == 8184  && length == 5760) || // K3 SR: 11520 x 8184
	                           (width == 4092 && length == 11520) || (width == 11520 && length == 4092) ||
	                           (width == 3710 && length == 7676)  || (width == 7676  && length == 3710) || // K2 SR: 7676 x 7420
	                           (width == 3838 && length == 7420)  || (width == 7420  && length == 3838)))
	{
		packed_4bit = true;
        	_xDim *= 2;
	}

	DataType datatype;

	if (packed_4bit)
	{
		datatype = UHalf;
	}
	else if (bitsPerSample == 8 && sampleFormat == SAMPLEFORMAT_UINT)
	{
		datatype = UChar;
	}
	else if (bitsPerSample == 8 && sampleFormat == SAMPLEFORMAT_INT)
	{
		datatype = SChar;
	}
	else if (bitsPerSample == 16 && sampleFormat == SAMPLEFORMAT_UINT)
	{
		datatype = UShort;
	}
	else if (bitsPerSample == 16 && sampleFormat == SAMPLEFORMAT_INT)
	{
		datatype = SShort;
	}
	else if (bitsPerSample == 32 && sampleFormat == SAMPLEFORMAT_IEEEFP)
	{
		datatype = Float;
	}
	else
	{
		std::cerr << "Unsupported TIFF format in " << name << ": sample format = " << sampleFormat << ", bits per sample = " << bitsPerSample << std::endl;
		REPORT_ERROR("Unsupported TIFF format.\n");
	}
	
	MDMainHeader.setValue(EMDL_IMAGE_DATATYPE, (int)datatype);

	if (TIFFGetField(ftiff, TIFFTAG_RESOLUTIONUNIT, &resolutionUnit) == 1 &&
	    TIFFGetField(ftiff, TIFFTAG_XRESOLUTION, &xResolution) == 1)
	{
		// We don't support anistropic pixel size
		if (resolutionUnit == RESUNIT_INCH)
		{
			MDMainHeader.setValue(EMDL_IMAGE_SAMPLINGRATE_X, RFLOAT(2.54E8 / xResolution)); // 1 inch = 2.54 cm
			MDMainHeader.setValue(EMDL_IMAGE_SAMPLINGRATE_Y, RFLOAT(2.54E8 / xResolution));
		}
		else if (resolutionUnit == RESUNIT_CENTIMETER)
		{
			MDMainHeader.setValue(EMDL_IMAGE_SAMPLINGRATE_X, RFLOAT(1.00E8 / xResolution));
			MDMainHeader.setValue(EMDL_IMAGE_SAMPLINGRATE_Y, RFLOAT(1.00E8 / xResolution));
		}
#ifdef DEBUG_TIFF
		std::cout << "resolutionUnit = " << resolutionUnit << " xResolution = " << xResolution << std::endl;
		RFLOAT angpix;
		MDMainHeader.getValue(EMDL_IMAGE_SAMPLINGRATE_X, angpix);
		std::cout << "pixel size = " << angpix << std::endl;
#endif
	}

	// TODO: TIFF is always a stack, isn't it?
	if (isStack)
	{
		_zDim = 1;
		replaceNsize=_nDim;
		std::stringstream Num;
		std::stringstream Num2;
		if (img_select >= (int)_nDim)
		{
			Num  << (img_select + 1);
			Num2 << _nDim;
			REPORT_ERROR((std::string)"readTIFF: Image number " + Num.str() + " exceeds stack size " + Num2.str() + " of image " + name);
		}
	}
	else
		replaceNsize=0;

	// Map the parameters
	if (isStack && img_select==-1)
		_zDim = 1;
	else if(isStack && img_select!=-1)
		_zDim = _nDim = 1;

	data.setDimensions(_xDim, _yDim, _zDim, _nDim);
	// Only reserve the pixel buffer when the pixels are actually wanted. A
	// header-only read reserved the whole stack -- 1.37 GB for a 24-frame
	// 3710x3838 movie -- and the runner does two of those per movie before any
	// frame is read. setDimensions still runs, so XSIZE/YSIZE/NSIZE callers are
	// unaffected. readMRC already allocates inside its own readdata guard.
	if (readdata)
	{
		const bool fresh = !data.mmapOn && (!data.data || data.nzyxdim > data.nzyxdimAlloc);
		data.coreAllocateReuse();
		if (fresh) adviseMovieHeap(data.data, data.nzyxdim * sizeof(T));
	}
	
	/*
	if ( header->mx && header->a!=0)//ux
		MDMainHeader.setValue(EMDL_IMAGE_SAMPLINGRATE_X,(RFLOAT)header->a/header->mx);
	if ( header->my && header->b!=0)//yx
		MDMainHeader.setValue(EMDL_IMAGE_SAMPLINGRATE_Y,(RFLOAT)header->b/header->my);
	if ( header->mz && header->c!=0)//zx
		MDMainHeader.setValue(EMDL_IMAGE_SAMPLINGRATE_Z,(RFLOAT)header->c/header->mz);
	*/

	if (readdata)
	{
		if (img_select == -1) img_select = 0; // img_select starts from 0

		TiffLzwFast::Workspace lzw_ws;

		for (int i = 0; i < _nDim; i++)
		{
			if (err_ctx) err_ctx->clear();
			if (TIFFSetDirectory(ftiff, img_select) == 0 || (err_ctx && err_ctx->has_error))
			{
				std::string detail = (err_ctx && err_ctx->has_error) ? (": " + err_ctx->last_error) : "";
				REPORT_ERROR(name + ": Failed to select TIFF frame " + integerToString(img_select) + detail);
			}

			// Make sure image property is consistent for all frames
			uint32_t cur_width, cur_length;
			uint16_t cur_sampleFormat, cur_bitsPerSample;

			if (TIFFGetField(ftiff, TIFFTAG_IMAGEWIDTH, &cur_width) != 1 ||
			    TIFFGetField(ftiff, TIFFTAG_IMAGELENGTH, &cur_length) != 1)
			{
				REPORT_ERROR(name + ": The input TIFF file does not have the width or height field.");
			}
			TIFFGetFieldDefaulted(ftiff, TIFFTAG_BITSPERSAMPLE, &cur_bitsPerSample);
			TIFFGetFieldDefaulted(ftiff, TIFFTAG_SAMPLEFORMAT, &cur_sampleFormat);
			if ((cur_width != width) || (cur_length != length) || (cur_bitsPerSample != bitsPerSample) ||
			    (cur_sampleFormat != sampleFormat))
			{
				REPORT_ERROR(name + ": All frames in a TIFF should have same width, height and pixel format.\n");
			}

			tsize_t stripSize = TIFFStripSize(ftiff);
			tstrip_t numberOfStrips = TIFFNumberOfStrips(ftiff);
			if (stripSize <= 0)
				REPORT_ERROR(name + ": Invalid TIFF strip size.");
#ifdef DEBUG_TIFF
			size_t readsize_n = stripSize * 8 / bitsPerSample;
			std::cout << "TIFF stripSize=" << stripSize << " numberOfStrips=" << numberOfStrips << " readsize_n=" << readsize_n << std::endl;
#endif
			// Bytes backing one decoded row. For packed 4-bit data the file
			// reports 8 bits per sample but _xDim was doubled to the logical
			// pixel count, so a logical pixel occupies 4 bits, not 8.
			const size_t row_bytes = packed_4bit ? (size_t)_xDim / 2
			                                     : (size_t)_xDim * bitsPerSample / 8;
			const size_t frame_base = (size_t)i * _xDim * _yDim;
			const bool native_row = !packed_4bit &&
			                        row_bytes == (size_t)_xDim * sizeof(T) &&
			                        checkMmapT(datatype);
			// A one-row strip already has the final representation. Let
			// LibTIFF write that row directly at its Y-reversed position.
			const bool direct_row = native_row && (size_t)stripSize == row_bytes &&
			                        numberOfStrips == (size_t)_yDim;
			const auto spec = TiffLzwFast::probeFrame(ftiff, width, length, bitsPerSample,
			                                         packed_4bit, row_bytes, stripSize, numberOfStrips);
			bool fast = spec.eligible && !(err_ctx && err_ctx->has_error);
			struct StripBuffer {
				tdata_t ptr = nullptr;
				~StripBuffer() { if (ptr) _TIFFfree(ptr); }
			} strip_buffer;
			size_t rows_read = 0;
			for (tstrip_t strip = 0; strip < numberOfStrips; strip++)
			{
				const size_t first_row = rows_read;
				tdata_t buf = nullptr;
				tsize_t actually_read = 0;
				if (fast) {
					const size_t remaining = (size_t)_yDim - first_row;
					const size_t n = std::min<size_t>(spec.rows_per_strip, remaining);
					actually_read = n * row_bytes;
					buf = TiffLzwFast::readAndDecodeStrip(ftiff, strip, actually_read, lzw_ws);
					// Replay any declined strip through the original decoder and
					// keep it in charge of diagnostics for the rest of the frame.
					fast = buf && !(err_ctx && err_ctx->has_error);
				}
				if (!fast) {
					if (!strip_buffer.ptr) strip_buffer.ptr = _TIFFmalloc(stripSize);
					buf = strip_buffer.ptr;
					if (!buf) REPORT_ERROR(name + ": Failed to allocate TIFF strip buffer.");
					if (err_ctx) err_ctx->clear();
					void *dest = buf;
					if (direct_row)
						dest = MULTIDIM_ARRAY(data) + frame_base + (_yDim - 1 - strip) * (size_t)_xDim;
					actually_read = TIFFReadEncodedStrip(ftiff, strip, dest, stripSize);
				}
				if (actually_read <= 0 || actually_read > stripSize || row_bytes == 0 ||
				    (size_t)actually_read % row_bytes != 0 || (err_ctx && err_ctx->has_error))
				{
					std::string detail = (err_ctx && err_ctx->has_error) ? (" (" + err_ctx->last_error + ")") : "";
					REPORT_ERROR(name + ": Invalid decoded TIFF strip size" + detail + ".");
				}
				tsize_t actually_read_n = actually_read * 8 / bitsPerSample;
#ifdef DEBUG_TIFF
				std::cout << "Reading strip: " << strip << "actually read byte:" << actually_read << std::endl;
#endif
				if (packed_4bit)
					actually_read_n *= 2; // convert physical size to logical size
				// A strip always holds whole rows, so convert each one directly
				// into its Y-flipped destination (see the axis note below).
				const size_t n_rows = (size_t)actually_read / row_bytes;
				if (first_row > (size_t)_yDim || n_rows > (size_t)_yDim - first_row)
				{
					REPORT_ERROR(name + ": Decoded TIFF strips exceed the frame height.");
				}
				for (size_t r = 0; (fast || !direct_row) && r < n_rows; r++)
				{
					const size_t dest_row = _yDim - 1 - (first_row + r);
					castPage2T((char*)buf + r * row_bytes,
					           MULTIDIM_ARRAY(data) + frame_base + dest_row * _xDim,
					           datatype, _xDim);
				}
				rows_read += n_rows;
			}

			if (rows_read != (size_t)_yDim)
				REPORT_ERROR(name + ": Decoded TIFF strips do not fill the frame.");
			img_select++;
		}

		/* Flip the Y axis.
 
		   In an MRC file, the origin is bottom-left, +X to the right, +Y to the top.
		   (c.f. Fig. 2 of Heymann et al, JSB 2005 https://doi.org/10.1016/j.jsb.2005.06.001
		   IMOD's interpretation http://bio3d.colorado.edu/imod/doc/mrc_format.txt)
		   3dmod (from IMOD) and e2display.py (from EMAN2) display like this.

		   relion_display has the origin at top-left, +X to the right, +Y to the bottom.
		   GIMP and ImageJ display in this way as well.
		   A TIFF file, with TIFFTAG_ORIENTATION = 1 (default), shares this convention.

		   So, the origin and the direction of the Y axis are the opposite between MRC and TIFF.
		   IMOD, EMAN2, SerialEM and MotionCor2 flip the Y axis whenever they read or write a TIFF file.
		   We follow this; the flip is applied per row as each strip is decoded above,
		   which produces the same image as the separate reversing pass it replaces.
		*/
	}

	return 0;
}

#endif
