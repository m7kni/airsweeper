"""Build-time changes to the pinned Soapy sources, never to an installed driver."""

import hashlib
from pathlib import Path


def patch(name: str, digest: str, edits: dict[tuple[int, int], str]) -> None:
    """Apply inclusive source line ranges only to the exact reviewed file."""
    path = Path(name)
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"review receiver changes against new source: {name}")
    lines = data.decode().splitlines(keepends=True)
    for (start, end), text in sorted(edits.items(), reverse=True):
        lines[start - 1 : end] = [text + "\n"] if text else []
    path.write_text("".join(lines))


patch(
    "hack/SoapyHackRF.hpp",
    "8245f8bb35b01a0fd9d731b9040a7c980952a78b99d18bc188ff4c228875ee96",
    {(26, 25): '#include "receive.hpp"', (361, 360): "    ReceiverPower power;"},
)
patch(
    "hack/HackRF_Registration.cpp",
    "af08b9aff4551c1b31b8a9611b2063b1214841ede34cee13abfc5c4ff97ee929",
    {
        (51, 51): """
                try { ReceiverPower().opened(device); }
                catch (...) { hackrf_device_list_free(list); throw; }""",
    },
)
patch(
    "hack/HackRF_Settings.cpp",
    "dda060c44c072c16b29dedceca8fe199e534e6ad3378510b1472ac3d3bb3573a",
    {
        (78, 78): "    power.opened(_dev);",
        (160, 160): "    return dir == SOAPY_SDR_RX ? 1 : 0;",
        (192, 198): """
        if (value != "false") throw std::runtime_error("antenna power forbidden");
        power.disable(_dev);""",
        (205, 207): """
    std::lock_guard<std::mutex> lock(_device_mutex);
    if (key == "airsweeper_bias_off_verified") return power.verified ? "true" : "false";
    if (key == "bias_tx") return power.verified ? "false" : "";""",
        # Neither gain API can address the transmitter.
        (322, 341): "",
        (395, 405): "",
    },
)
patch(
    "hack/HackRF_Streaming.cpp",
    "3a4b9c66c2f3469f8e682a190c5569fb6e6c889f6c8c74fd16f067a4c5f09b7b",
    {
        (208, 249): "",  # setupStream: keep only RX and invalid direction
        (295, 340): "",  # no switching from TX
        # Never reopen after a streaming error behind the caller's back.
        # Return the error so the next attempt goes through the checked open.
        (
            353,
            374,
        ): "            return SOAPY_SDR_STREAM_ERROR;\n        }\n        ret = hackrf_is_streaming(_dev);",
        (382, 474): "    } else { return SOAPY_SDR_NOT_SUPPORTED;",
        (499, 510): "    } else { return SOAPY_SDR_NOT_SUPPORTED;",
    },
)

# SDRplay stages settings in the parameters passed to Init. Set them before
# processing constructor arguments, on reselection and before saving tuner B.
off = '    for (auto ch : getAllChannels()) writeChannelSetting(ch, "biasT_ctrl", "false");'
settings = Path("play/Settings.cpp").read_text().splitlines()
patch(
    "play/Settings.cpp",
    "491cac52480907d47a783c694bd54a75aa4ce7f97601c56cc8001a108b5b414a",
    {
        (90, 90): "    streamActive = false;",
        (184, 184): """    hwArgs["serial"] = device.SerNo;
    hwArgs["airsweeper_bias_checked"] = "true";""",
        (2376, 2376): off,
        **{(n, n): '       BiasTArg.value = "false";' for n in (1534, 1560, 1586, 1612, 1646)},
        (1791, 1793): """
      if (value != "false" && (value != "true" || !streamActive ||
          !(device.hwVer == SDRPLAY_RSP1A_ID || device.hwVer == SDRPLAY_RSP1B_ID ||
            (device.hwVer == SDRPLAY_RSPduo_ID && tuner == sdrplay_api_Tuner_B))))
          throw std::runtime_error("unsupported antenna power request");
      const unsigned char biasTen = value == "true";""",
        **{
            (
                n,
                n,
            ): f"            if ({settings[n - 1].strip().removesuffix(';')} != sdrplay_api_Success)"
            '\n                throw std::runtime_error("SDRplay antenna power not confirmed");'
            for n in (1799, 1807, 1815, 1823, 1831)
        },
        (2135, 2135): '        throw std::runtime_error("SDRplay tuner B restore failed");',
    },
)
patch(
    "play/Streaming.cpp",
    "cdd72683bb08a2210e60da212e4a9334e624979dc566e5e06fb1438344489e17",
    {(516, 515): off},
)
