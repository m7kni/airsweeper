// Exercise the finished plugin against stand-ins, never USB. The executable's
// exported functions interpose the matching libhackrf symbols at load time.
#include <SoapySDR/Device.hpp>
#include <SoapySDR/Registry.hpp>
#include <hackrf.h>
#include <cassert>
#include <memory>
#include <stdexcept>

static hackrf_device_list_t devices{};
static int writes, ampWrites, closed;
static bool refuse;

int hackrf_init() { return 0; }
int hackrf_exit() { return 0; }
hackrf_device_list_t *hackrf_device_list() {
    devices.devicecount = 1;
    return &devices;
}
void hackrf_device_list_free(hackrf_device_list_t *) {}
int hackrf_open_by_serial(const char *, hackrf_device **out) {
    *out = reinterpret_cast<hackrf_device *>(&devices);
    return 0;
}
int hackrf_device_list_open(hackrf_device_list_t *, int, hackrf_device **out) {
    return hackrf_open_by_serial(nullptr, out);
}
int hackrf_close(hackrf_device *) { ++closed; return 0; }
int hackrf_set_amp_enable(hackrf_device *, uint8_t value) {
    assert(value == 0);
    ++ampWrites;
    return 0;
}
int hackrf_set_antenna_enable(hackrf_device *, uint8_t value) {
    assert(value == 0);
    ++writes;
    return refuse ? -1 : 0;
}

template<class F> void mustFail(F operation) {
    try { operation(); }
    catch (const std::runtime_error &) { return; }
    throw std::logic_error("expected a rejected receiver operation");
}

int main() {
    auto find = SoapySDR::Registry::listFindFunctions().at("hackrf");
    auto make = SoapySDR::Registry::listMakeFunctions().at("hackrf");
    const SoapySDR::Kwargs args{{"serial", "invented"}};
    refuse = true;
    mustFail([&] { find(args); });
    assert(writes == 1 && closed == 1);
    mustFail([&] { delete make(args); });
    assert(writes == 2 && closed == 2);
    refuse = false;
    std::unique_ptr<SoapySDR::Device> radio(make(args));
    assert(writes == 3 && ampWrites == 1);
    assert(radio->getNumChannels(SOAPY_SDR_TX) == 0);
    radio->writeSetting("bias_tx", "false");
    assert(writes == 4 && radio->readSetting("airsweeper_bias_off_verified") == "true");
    mustFail([&] { radio->writeSetting("bias_tx", "true"); });
    refuse = true;
    mustFail([&] { radio->writeSetting("bias_tx", "false"); });
    assert(writes == 5 && radio->readSetting("airsweeper_bias_off_verified") == "false");
}
