/***************************************************************************
 *
 * Author: "Sjors H.W. Scheres"
 * MRC Laboratory of Molecular Biology
 *
 * This program is free software; you can redistribute it and/or modify
 * it under the terms of the GNU General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or
 * (at your option) any later version.
 *
 * This program is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.
 *
 * This complete copyright notice must be included in any revised version of the
 * source code. Additional authorship citations may be added, but existing
 * author citations must be preserved.
 ***************************************************************************/
#include <exception>
#include <string>
#include <fstream>
#include <src/motioncorr_runner.h>
#if defined(__GLIBC__)
#include <malloc.h>
#endif

// Host THP mode and any user GLIBC_TUNABLES, for the benchmark record. The THP
// mode changes CPU-path timings substantially (docs/issue10_allocator_control/).
static std::string hostMemoryNote()
{
	std::string thp = "unknown";
	std::ifstream in("/sys/kernel/mm/transparent_hugepage/enabled");
	std::string line;
	if (std::getline(in, line))
	{
		const size_t open = line.find('['), close = line.find(']');
		if (open != std::string::npos && close != std::string::npos && close > open)
			thp = line.substr(open + 1, close - open - 1);
	}
	std::string note = "; THP " + thp;
	const char *tunables = getenv("GLIBC_TUNABLES");
	if (tunables != NULL && tunables[0] != '\0')
		note += "; GLIBC_TUNABLES=" + std::string(tunables);
	return note;
}

/* Host allocator policy (docs/host_buffer_reuse.md).
 *
 * Default: unchanged glibc behaviour. Full-frame per-movie buffers are reused
 * through a bounded, scoped pool instead (src/frame_buffer_pool.h), so no
 * process-wide allocator setting is needed and other allocations, including
 * per-frame movie storage, keep their normal release behaviour.
 *
 * MOTIONCORR_MALLOC_REUSE=1 opts in to raising glibc's mmap and trim
 * thresholds to 512 MiB. That keeps every large freed allocation in the heap
 * (including float movie frames), which can retain hundreds of MB that
 * M_TRIM_THRESHOLD does not cap: it only triggers trimming of the top-most
 * free chunk. It is kept for measurement and for hosts that want it.
 *  - glibc < 2.35 refuses a mmap threshold above 32 MiB, and any successful
 *    setter disables the dynamic threshold. So the mmap threshold is set first,
 *    and if it is refused nothing else is touched.
 *  - Never applied over user settings (MALLOC_MMAP_THRESHOLD_,
 *    MALLOC_TRIM_THRESHOLD_, GLIBC_TUNABLES).
 */
static std::string configureHostAllocator()
{
	// The pool reads MOTIONCORR_FRAME_POOL itself; report its real state so a
	// benchmark record names the policy that produced its timings.
	const char *pool_env = getenv("MOTIONCORR_FRAME_POOL");
	const bool pooled = !(pool_env != NULL && pool_env[0] == '0' && pool_env[1] == '\0');
	const std::string pool = pooled ? "full-frame buffers pooled" : "frame pool disabled (MOTIONCORR_FRAME_POOL=0)";
#if defined(__GLIBC__)
	const char *opt = getenv("MOTIONCORR_MALLOC_REUSE");
	if (opt == NULL || !(opt[0] == '1' && opt[1] == '\0'))
		return "glibc defaults; " + pool;
	if (getenv("MALLOC_MMAP_THRESHOLD_") || getenv("MALLOC_TRIM_THRESHOLD_") || getenv("GLIBC_TUNABLES"))
		return "user malloc settings kept; " + pool;
	const int threshold = 512 << 20;
	if (mallopt(M_MMAP_THRESHOLD, threshold) != 1)
		return "glibc defaults (this glibc refuses a mmap threshold above 32 MiB); " + pool;
	if (mallopt(M_TRIM_THRESHOLD, threshold) != 1)
		return "mmap threshold raised (MOTIONCORR_MALLOC_REUSE); trim threshold unchanged; " + pool;
	return "mmap/trim thresholds raised (MOTIONCORR_MALLOC_REUSE); " + pool;
#else
	return "platform allocator defaults; " + pool;
#endif
}

#if defined(_CUDA_ENABLED) && defined(__linux__)
#include <cuda_runtime_api.h>
#include <charconv>
#include <filesystem>
#include <set>
#include <unistd.h>

// Resolve ordinals in the caller's CUDA namespace before isolating each
// worker. nvidia-smi indices need not match CUDA_VISIBLE_DEVICES order.
static std::string visibleDevices(const std::string &ids)
{
	std::set<int> seen;
	std::string devices;
	int count = 0;
	const auto status = cudaGetDeviceCount(&count);
	if (status != cudaSuccess)
		throw std::runtime_error(cudaGetErrorString(status));
	for (size_t begin = 0; ; )
	{
		const size_t end = ids.find(':', begin);
		const std::string token = ids.substr(begin, end - begin);
		int id = -1;
		const auto parsed = std::from_chars(token.data(), token.data() + token.size(), id);
		if (parsed.ec != std::errc() || parsed.ptr != token.data() + token.size() ||
		    token.front() == '-' || id < 0 || id >= count || !seen.insert(id).second)
			throw std::runtime_error("--gpu " + ids + " requires distinct visible CUDA ordinals");
		cudaDeviceProp prop;
		const auto result = cudaGetDeviceProperties(&prop, id);
		if (result != cudaSuccess)
			throw std::runtime_error(cudaGetErrorString(result));
		devices += devices.empty() ? "GPU-" : ",GPU-";
		const char *hex = "0123456789abcdef";
		for (int i = 0; i < 16; ++i)
		{
			if (i == 4 || i == 6 || i == 8 || i == 10) devices += '-';
			unsigned char byte = prop.uuid.bytes[i];
			devices += hex[byte >> 4];
			devices += hex[byte & 15];
		}
		if (end == std::string::npos) return devices;
		begin = end + 1;
	}
}

static void launchDataset(const MotioncorrRunner &prm, int argc, char **argv)
{
	namespace fs = std::filesystem;
	const auto exe = fs::read_symlink("/proc/self/exe");
	const auto script = exe.parent_path() / "motioncorr-tools/run_dataset.py";
	if (!fs::is_regular_file(std::string(prm.fn_in)) || prm.fn_in.getExtension() != "star")
		throw std::runtime_error("--gpu " + prm.gpu_ids + " requests " +
		    std::to_string(1 + std::count(prm.gpu_ids.begin(), prm.gpu_ids.end(), ':')) +
		    " device entries and requires an existing input STAR file");
	if (!fs::is_regular_file(script))
		throw std::runtime_error("Missing multi-GPU coordinator " + script.string());
	std::vector<std::string> args = {"python3", "-E", "-s", "-B", script.string(),
	    "--native-output", "--binary", exe.string(), "--star=" + prm.fn_in,
	    "--out=" + prm.fn_out, "--launcher-args=--devices " + visibleDevices(prm.gpu_ids), "--"};
	std::set<std::string> owned;
	for (int i = 1; i < argc; ++i)
	{
		const std::string arg(argv[i]);
		if (arg == "--gpu" || arg == "--i" || arg == "--o")
		{
			if (!owned.insert(arg).second || ++i == argc)
				throw std::runtime_error("Invalid or repeated " + arg);
			continue;
		}
		if (arg == "--only_do_unfinished" || arg == "--do_at_most" ||
		    arg == "--aggregate_only" || arg == "--skip_report_pdf" ||
		    arg == "--pipeline_control" || arg == "--ingest_witness")
			throw std::runtime_error(arg + " is incompatible with multi-GPU execution");
		args.push_back(arg);
	}
	// Replace the parent so signals reach the existing process-tree owner.
	std::vector<char *> command;
	for (auto &arg : args) command.push_back(arg.data());
	command.push_back(nullptr);
	execvp(command.front(), command.data());
	throw std::system_error(errno, std::generic_category(), "Cannot launch python3");
}
#endif

int main(int argc, char *argv[])
{
	const std::string allocator_mode = configureHostAllocator() + hostMemoryNote();
	MotioncorrRunner prm;
	prm.host_allocator_mode = allocator_mode;

	try
	{
		prm.read(argc, argv);
#if defined(_CUDA_ENABLED) && defined(__linux__)
		if (prm.do_own && prm.gpu_ids.find(':') != std::string::npos)
			launchDataset(prm, argc, argv);
#endif
		prm.initialise();
		prm.run();
	}
	catch (RelionError XE)
	{
		//prm.usage();
		std::cerr << XE;
		return RELION_EXIT_FAILURE;
	}
	// Without these, anything that is not a RelionError (std::bad_alloc from a
	// 1.37 GB frame buffer, for instance) escapes main and calls std::terminate,
	// so no failure exit code is written and a RELION pipeliner job is left
	// marked Running for ever.
	catch (std::exception &e)
	{
		std::cerr << "ERROR: " << e.what() << std::endl;
		return RELION_EXIT_FAILURE;
	}
	catch (...)
	{
		std::cerr << "ERROR: unrecognised exception" << std::endl;
		return RELION_EXIT_FAILURE;
	}

	return RELION_EXIT_SUCCESS;
}
