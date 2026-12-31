#pragma once
#include <stdexcept>

// A cached request is not an acknowledgement. Only a successful USB write
// allows either enumeration or a caller to keep the handle.
struct ReceiverPower {
    bool verified = false;

    void disable(hackrf_device *device) {
        verified = hackrf_set_antenna_enable(device, 0) == HACKRF_SUCCESS;
        if (!verified) throw std::runtime_error("HackRF antenna power not confirmed off");
    }

    void opened(hackrf_device *device) {
        try {
            disable(device);
            if (hackrf_set_amp_enable(device, 0) != HACKRF_SUCCESS)
                throw std::runtime_error("HackRF amplifier not confirmed off");
        } catch (...) {
            hackrf_close(device);
            throw;
        }
    }
};
