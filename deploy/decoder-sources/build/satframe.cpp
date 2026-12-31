// SPDX-License-Identifier: MIT
// Run only the SatDump file-to-frame steps. No parser, network or audio sinks.
#include "logger.h"
#include "init.h"
#include "pipeline/pipeline.h"
#include <cstdlib>
#include <filesystem>
int main(int argc,char **argv){
  if(argc!=2 || std::string(argv[1]).rfind("inmarsat_",0)!=0)return 2;
  initLogger();
  logger->set_level(slog::LOG_ERROR);
  satdump::tle_do_update_on_init=false;
  satdump::initSatDump();
  completeLoggerInit();
  auto p=satdump::pipeline::getPipelineFromID(argv[1]);
  if(p.steps.size()!=4 || p.steps.at(2).level!="frm" || p.steps.back().level!="msg")return 3;
  p.steps.pop_back();
  std::filesystem::create_directories("out");
  nlohmann::json params={{"samplerate",50000},{"baseband_format","f32"}};
  p.run("in.f32","out",params,"baseband");
  // All file stages have finished. Avoid unloading global DSP plugins out of order.
  std::_Exit(0);
}
