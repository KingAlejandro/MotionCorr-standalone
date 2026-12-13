// SPDX-License-Identifier: GPL-2.0-or-later
#pragma once
#include <charconv>
#include <set>
#include <stdexcept>
#include <string>
#include <vector>

namespace mc_cli {
// Resolve ordinals in the caller's CUDA namespace. nvidia-smi indices need
// not match CUDA_VISIBLE_DEVICES order. Keep argv boundaries intact.
template<class Lookup>
std::vector<std::string> datasetCommand(const std::string &exe, const std::string &script,
    const std::string &input, const std::string &output, const std::string &ids,
    int count, Lookup lookup, const std::vector<std::string> &options)
{
	std::set<int> seen;
	std::string devices;
	for (size_t begin = 0; ; )
	{
		const size_t end = ids.find(':', begin);
		const std::string token = ids.substr(begin, end - begin);
		int id = -1;
		const auto parsed = std::from_chars(token.data(), token.data() + token.size(), id);
		if (parsed.ec != std::errc() || parsed.ptr != token.data() + token.size() ||
		    token.front() == '-' || id < 0 || id >= count || !seen.insert(id).second)
			throw std::runtime_error("--gpu " + ids + " requires distinct visible CUDA ordinals");
		const auto uuid = lookup(id);
		devices += devices.empty() ? "GPU-" : ",GPU-";
		const char *hex = "0123456789abcdef";
		for (int i = 0; i < 16; ++i)
		{
			if (i == 4 || i == 6 || i == 8 || i == 10) devices += '-';
			unsigned char byte = uuid[i];
			devices += hex[byte >> 4];
			devices += hex[byte & 15];
		}
		if (end == std::string::npos) break;
		begin = end + 1;
	}
	std::vector<std::string> args = {"python3", "-E", "-s", "-B", script,
	    "--native-output", "--binary", exe, "--star=" + input,
	    "--out=" + output, "--launcher-args=--devices " + devices, "--"};
	std::set<std::string> owned;
	for (size_t i = 0; i < options.size(); ++i)
	{
		const auto &arg = options[i];
		if (arg == "--gpu" || arg == "--i" || arg == "--o")
		{
			if (!owned.insert(arg).second || ++i == options.size())
				throw std::runtime_error("Invalid or repeated " + arg);
			continue;
		}
		if (arg == "--only_do_unfinished" || arg == "--do_at_most" ||
		    arg == "--aggregate_only" || arg == "--skip_report_pdf" ||
		    arg == "--pipeline_control" || arg == "--ingest_witness")
			throw std::runtime_error(arg + " is incompatible with multi-GPU execution");
		args.push_back(arg);
	}
	return args;
}
} // namespace mc_cli
