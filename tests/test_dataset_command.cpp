// SPDX-License-Identifier: GPL-2.0-or-later
#include "../src/apps/dataset_command.h"
#include <array>
#include <iostream>

int main()
{
	using Args = std::vector<std::string>;
	auto build = [](const std::string &ids, const Args &options) {
		auto lookup = [](int id) {
			std::array<unsigned char, 16> bytes{};
			bytes[0] = 0xff - id;
			bytes[15] = id;
			return bytes;
		};
		return mc_cli::datasetCommand("/bin/mc", "/bin/run.py", "in.star", "out dir",
		                              ids, 2, lookup, options);
	};
	const Args args = build("1:0", {"--gpu","1:0","--use_own","--i","in.star","--j","8",
	                              "--o","out dir","--gainref","a b.mrc"});
	const Args expected = {"python3","-E","-s","-B","/bin/run.py","--native-output",
	    "--binary","/bin/mc","--star=in.star","--out=out dir",
	    "--launcher-args=--devices GPU-fe000000-0000-0000-0000-000000000001,"
	    "GPU-ff000000-0000-0000-0000-000000000000","--","--use_own","--j","8","--gainref","a b.mrc"};
	if (args != expected) return 1;
	auto rejected = [&](const std::string &ids, const Args &opts) {
		try { build(ids, opts); }
		catch (const std::runtime_error &) { return true; }
		std::cerr << "Accepted invalid command for " << ids << std::endl;
		return false;
	};
	for (auto ids : {"0:0","0:00","0:2","0:","0::1",":1","0:-1","1:2147483648","0:1,2"})
		if (!rejected(ids, {})) return 1;
	for (auto flag : {"--pipeline_control","--skip_report_pdf","--aggregate_only",
	                  "--only_do_unfinished","--do_at_most","--ingest_witness"})
		if (!rejected("0:1", {flag})) return 1;
	return rejected("0:1", {"--gpu","0:1","--gpu","0:1"}) ? 0 : 1;
}
