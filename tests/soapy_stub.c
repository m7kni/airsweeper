/* Minimal SoapySDR 0.8 C boundary for the CLI tests. IQ comes from airsweeper.synth. */
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <unistd.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

typedef struct { size_t size; char **keys, **vals; } Args;
typedef struct { double minimum, maximum, step; } Range;
static char *keys[] = {"driver", "serial"};
static char *values[] = {"bladerf", "standin"};
static char *second[] = {"bladerf", "other"};
static Args found[] = {{2, keys, values}, {2, keys, second}};
static char *local_keys[] = {"driver", "path", "label"};
static char *local_vals[] = {"fixture", "receiver-slot", "private fixture label"};
static Args local = {3, local_keys, local_vals};
static char *remote_keys[] = {"driver", "remote", "remote:driver", "serial"};
static char *remote_vals[] = {"remote", "tcp://receiver.invalid:55132", "fixture", "remote-choice"};
static Args remote = {4, remote_keys, remote_vals};
static char *play_values[] = {"sdrplay", "isolated"};
static Args play = {2, keys, play_values};
static bool is_play, is_dual, is_hack;
static char *duo_keys[] = {"driver", "serial", "mode"};
static char *single_values[] = {"sdrplay", "isolated", "ST"};
static char *dual_values[] = {"sdrplay", "isolated", "DT"};
static Args duo[] = {{3, duo_keys, single_values}, {3, duo_keys, dual_values}};
static char *hack_values[] = {"hackrf", "receiver"};
static Args hack = {2, keys, hack_values};
static size_t offset_b;
static bool reset_done[2];
static int stream_b;
static double reductions[2][2], tuned[2];
static bool settings[2][3];
int tx_calls;
static char *modules[] = {"/modules/libbladeRFSupport.so"};
static int device, stream, quiet;
static bool is_local, is_remote, integer_stream;
static double rate;
double gain;
size_t offset;
int opened, active, streams, allocated, attempts;
float *iq;
int16_t *native_iq;
size_t samples;

static bool fault(const char *name) {
    const char *value = getenv("TEST_SOAPY_FAULT");
    return value && !strcmp(value, name);
}
static const char *arg(const Args *args, const char *key) {
    if (args) for (size_t i = 0; i < args->size; i++)
        if (!strcmp(args->keys[i], key)) return args->vals[i];
    return "";
}
static bool rx(int dir, size_t ch) {
    if (dir != 1) tx_calls++;
    if (is_dual) return dir == 1 && ch < 2;
    return dir == 1 && ch == (is_local || is_remote ? 1u : 0u);
}
const char *SoapySDR_getABIVersion(void) { return fault("abi") ? "0.7" : "0.8"; }
void SoapySDR_setLogLevel(int level) { quiet = level == 0; }
char **SoapySDR_listModules(size_t *n) {
    *n = fault("module") ? 0 : 1;
    allocated++;
    return modules;
}
void SoapySDRStrings_clear(char ***p, size_t n) { allocated--; }
Args *SoapySDRDevice_enumerate(const Args *filter, size_t *n) {
    *n = 0;
    if (!quiet) return NULL;
    const char *driver = arg(filter, "driver");
    if (!strcmp(driver, "hackrf") && getenv("TEST_HACK")) {
        *n = 1;
        allocated++;
        return &hack;
    }
    if (!strcmp(driver, "sdrplay")) {
        if (fault("service-stopped")) return NULL;
        if (fault("stall-open")) pause();
        if (getenv("TEST_DUO")) {
            *n = 2;
            allocated++;
            return duo;
        }
        *n = 1;
        allocated++;
        return &play;
    }
    if (!strcmp(driver, "remote")) {
        if (!strcmp(arg(filter, "remote:driver"), "sdrplay") && !strcmp(arg(filter, "remote"), "receiver.invalid")) {
            remote_vals[2] = "sdrplay";
            remote_vals[3] = "isolated";
            *n = 1;
            allocated++;
            return &remote;
        }
        if (strcmp(arg(filter, "remote"), "receiver.invalid") ||
            strcmp(arg(filter, "remote:driver"), "fixture")) return NULL;
        *n = 1;
        allocated++;
        return &remote;
    }
    if (!strcmp(driver, "fixture")) {
        *n = 1;
        allocated++;
        return &local;
    }
    if (strcmp(driver, "bladerf") || filter->size != 1) return NULL;
    values[1] = fault("permission") ? "ANY" : "standin";
    second[1] = fault("duplicate") ? "standin" : "other";
    *n = fault("two") || fault("duplicate") ? 2 : 1;
    allocated++;
    return found;
}
static bool powered;
static char *antenna;
int SoapySDRDevice_writeSetting(void *d, const char *name, const char *value) {
    if (strcmp(name, is_hack ? "bias_tx" : "biasT_ctrl") || fault("bias-write")) return -1;
    if (strcmp(value, "false") && (!is_play || !active || !antenna || strcmp(antenna, "Tuner 2 50 ohm"))) return -1;
    const char *log = getenv("TEST_POWER_LOG");
    if (log) {
        FILE *out = fopen(log, "a");
        fprintf(out, "%s\n", value);
        fclose(out);
    }
    powered = fault("bias-stuck") || (!strcmp(value, "true") && !fault("bias-ignored"));
    return 0;
}
char *SoapySDRDevice_readSetting(void *d, const char *name) {
    allocated++;
    if (!strcmp(name, "airsweeper_bias_off_verified")) return fault("unverified") ? "" : "true";
    return powered ? "true" : "false";
}
static int setting(const char *name) {
    if (!strcmp(name, "biasT_ctrl")) return 0;
    if (!strcmp(name, "rfnotch_ctrl")) return 1;
    if (!strcmp(name, "dabnotch_ctrl")) return 2;
    return -1;
}
int SoapySDRDevice_writeChannelSetting(void *d, int dir, size_t ch, const char *name, const char *value) {
    int index = setting(name);
    if (!rx(dir,ch) || index < 0) return -1;
    settings[ch][index] = !strcmp(value, "true");
    return 0;
}
char *SoapySDRDevice_readChannelSetting(void *d, int dir, size_t ch, const char *name) {
    allocated++;
    return settings[ch][setting(name)] ? "true" : "false";
}
static int gain_status;
int SoapySDRDevice_lastStatus(void) { return gain_status; }
void SoapySDRKwargsList_clear(Args *p, size_t n) { allocated--; }
void *SoapySDRDevice_make(const Args *args) {
    const char *driver = arg(args, "driver");
    is_local = !strcmp(driver, "fixture");
    is_remote = !strcmp(driver, "remote");
    is_play = !strcmp(driver, "sdrplay") || (is_remote && !strcmp(arg(args, "remote:driver"), "sdrplay"));
    is_dual = is_play && !strcmp(arg(args,"mode"),"DT");
    is_hack = !strcmp(driver,"hackrf");
    if (is_hack) {
        powered = true;
    } else if (is_play) {
        antenna = NULL;
        powered = true;
        settings[0][0] = settings[1][0] = true;
        const char *path = getenv("TEST_PLAY_IQ");
        FILE *file = path ? fopen(path, "rb") : NULL;
        if (!file || strcmp(arg(args, "serial"), "isolated")) return NULL;
        samples = 300001;
        native_iq = malloc(samples * 4);
        if (!native_iq || fread(native_iq, 4, samples, file) != samples) return NULL;
        fclose(file);
    } else if (is_local) {
        if (args->size != 2 || strcmp(arg(args, "path"), "receiver-slot")) return NULL;
    } else if (is_remote) {
        if (args->size != 4 || strcmp(arg(args, "remote"), "receiver.invalid") ||
            strcmp(arg(args, "remote:driver"), "fixture") ||
            strcmp(arg(args, "serial"), "remote-choice")) return NULL;
    } else if (args->size != 2 || strcmp(driver, "bladerf") ||
               strcmp(arg(args, "serial"), fault("two") ? "other" : "standin")) return NULL;
    opened++;
    return &device;
}
char *SoapySDRDevice_getHardwareKey(void *d) {
    allocated++;
    return fault("unknown-model") ? "RSPduoNext" : "RSPduo";
}
Args SoapySDRDevice_getHardwareInfo(void *d) {
    allocated++;
    static char *hw_keys[] = {"serial", "airsweeper_bias_checked"};
    static char *hw_values[] = {"isolated", "true"};
    if (is_play && !fault("unverified")) {
        hw_values[0] = fault("swapped") ? "other" : "isolated";
        return (Args){2, hw_keys, hw_values};
    }
    return is_hack ? hack : is_play ? play : is_remote ? remote : found[fault("two") || fault("swapped")];
}
size_t SoapySDRDevice_getNumChannels(void *d, int dir) {
    return d == &device && dir == 1 ? (is_dual || is_local || is_remote ? 2 : 1) : 0;
}
char *SoapySDRDevice_getNativeStreamFormat(void *d, int dir, size_t ch, double *full) {
    if (d != &device || !rx(dir, ch)) return NULL;
    *full = fault("native-scale") ? NAN : (is_remote ? 4096 : is_local ? 8192 : 2048);
    allocated++;
    if (is_hack) { *full = 128; return "CS8"; }
    return fault("native-format") ? "CF32" : "CS16";
}
void SoapySDRKwargs_clear(Args *p) { allocated--; }
int SoapySDRDevice_unmake(void *d) {
    if (d == &device && !streams) opened--;
    if (is_play) free(native_iq);
    return 0;
}
Range *SoapySDRDevice_getFrequencyRange(void *d, int dir, size_t ch, size_t *n) {
    static Range band = {40000000, 0, 1};
    band.maximum = fault("wide") ? 3000000000.0 : 300000000;
    *n = d == &device && rx(dir, ch) && !fault("range");
    allocated++;
    return &band;
}
Range *SoapySDRDevice_getSampleRateRange(void *d, int dir, size_t ch, size_t *n) {
    static Range rates = {1000000, 2000000, 1}, discrete = {2400000, 2400000, 0};
    *n = d == &device && rx(dir, ch);
    allocated++;
    if (*n && fault("fast-rates")) {
        static Range fast[] = {{2000000, 2000000, 0}, {8000000, 8000000, 0},
                               {10000000, 10000000, 0}, {10660000, 10660000, 0}};
        *n = sizeof fast / sizeof fast[0];
        return fast;
    }
    return is_local || is_remote ? &discrete : &rates;
}
void SoapySDR_free(void *p) { allocated--; }
Range SoapySDRDevice_getGainRange(void *d, int dir, size_t ch) {
    return rx(dir, ch) ? (Range){0, 25, 1} : (Range){NAN, NAN, NAN};
}
int SoapySDRDevice_setSampleRate(void *d, int dir, size_t ch, double hz) {
    if (!rx(dir, ch)) return -2;
    rate = hz;
    return 0;
}
double SoapySDRDevice_getSampleRate(void *d, int dir, size_t ch) {
    return !rx(dir, ch) || fault("rate") ? rate/2 : rate;
}
int SoapySDRDevice_setFrequency(void *d, int dir, size_t ch, double hz, Args *args) {
    if (rx(dir, ch) && !args && hz == 51050000 && fault("limit")) {
        gain = 9.5;
        return 0;
    }
    if (is_play && rx(dir,ch) && hz == 70000000) return 0;
    if (is_dual && rx(dir,ch) && (hz == 50050000 || hz == 51050000)) {
        tuned[ch] = hz;
        return 0;
    }
    return !rx(dir, ch) || args || hz != 50050000;
}
bool SoapySDRDevice_hasGainMode(void *d, int dir, size_t ch) {
    return rx(dir, ch) && (is_play || (!is_local && !is_remote));
}
static bool if_agc[2];
bool SoapySDRDevice_getGainMode(void *d, int dir, size_t ch) {
    return if_agc[ch] != fault("bad-mode");
}
int SoapySDRDevice_setGainMode(void *d, int dir, size_t ch, bool automatic) {
    if (is_play && rx(dir, ch)) { if_agc[ch] = automatic; return 0; }
    if (automatic && fault("timed-agc")) {
        gain = 17.5;
        return 0;
    }
    return automatic || !SoapySDRDevice_hasGainMode(d, dir, ch);
}
static char *ports[] = {"RX", "RX2"};
static char *stages[] = {"LNA", "Mixer", "VGA"};
static double stage_gains[3], correction, bandwidth;
static char *clock_source, *time_source;
char **SoapySDRDevice_listAntennas(void *d, int dir, size_t ch, size_t *n) {
    static char *duo_ports[] = {"Tuner 1 50 ohm", "Tuner 2 50 ohm"};
    allocated++; *n = rx(dir, ch) ? 2 : 0; return is_play && getenv("TEST_POWER_LOG") ? duo_ports : ports;
}
char **SoapySDRDevice_listGains(void *d, int dir, size_t ch, size_t *n) {
    static char *play_stages[] = {"IFGR", "RFGR"};
    static char *hack_stages[] = {"AMP", "LNA", "VGA"};
    allocated++; *n = rx(dir, ch) ? (is_play ? 2 : 3) : 0;
    return is_play ? play_stages : is_hack ? hack_stages : stages;
}
int SoapySDRDevice_setAntenna(void *d, int dir, size_t ch, const char *name) {
    if (!rx(dir, ch)) return -2;
    if (is_play && !strcmp(name, "Tuner 2 50 ohm")) antenna = "Tuner 2 50 ohm";
    else antenna = strcmp(name, "RX2") ? ports[0] : ports[1];
    return 0;
}
char *SoapySDRDevice_getAntenna(void *d, int dir, size_t ch) {
    allocated++;
    // Report the default impedance only until the caller selects RX or RX2.
    if (is_play && !antenna) return fault("hiz") ? "Tuner 1 Hi-Z" : "Tuner 1 50 ohm";
    return antenna;
}
int SoapySDRDevice_setClockSource(void *d, const char *source) {
    clock_source = !strcmp(source, "gpsdo") ? "gpsdo" : "internal"; return 0;
}
char *SoapySDRDevice_getClockSource(void *d) { allocated++; return clock_source; }
int SoapySDRDevice_setTimeSource(void *d, const char *source) {
    time_source = !strcmp(source, "external") ? "external" : "internal"; return 0;
}
char *SoapySDRDevice_getTimeSource(void *d) { allocated++; return time_source; }
bool SoapySDRDevice_hasFrequencyCorrection(void *d, int dir, size_t ch) { return rx(dir, ch); }
int SoapySDRDevice_setFrequencyCorrection(void *d, int dir, size_t ch, double ppm) { correction = ppm; return 0; }
double SoapySDRDevice_getFrequencyCorrection(void *d, int dir, size_t ch) { return correction; }
int SoapySDRDevice_setBandwidth(void *d, int dir, size_t ch, double hz) { bandwidth = round(hz / 1000) * 1000; return 0; }
double SoapySDRDevice_getBandwidth(void *d, int dir, size_t ch) { return bandwidth; }
Range SoapySDRDevice_getGainElementRange(void *d, int dir, size_t ch, const char *name) {
    return !strcmp(name,"IFGR") ? (Range){20,59,1} : (Range){0,9,1};
}
int SoapySDRDevice_setGainElement(void *d, int dir, size_t ch, const char *name, double db) {
    if (!rx(dir,ch)) return -1;
    if (is_play) {
        if (!strcmp(name,"IFGR") && fault("agc-only")) return -1;
        reductions[ch][!strcmp(name,"IFGR")] = db; return 0;
    }
    if (is_hack && !strcmp(name,"AMP")) return db == 0 ? 0 : -1;
    for (int i=0; i<3; i++) if (!strcmp(stages[i], name)) {
        stage_gains[i] = round(db); gain = stage_gains[0] + stage_gains[1] + stage_gains[2]; return 0;
    }
    return -2;
}
double SoapySDRDevice_getGainElement(void *d, int dir, size_t ch, const char *name) {
    if (is_play) return reductions[ch][!strcmp(name,"IFGR")] + fault("bad-reduction");
    if (is_hack && !strcmp(name,"AMP")) return 0;
    for (int i=0; i<3; i++) if (!strcmp(stages[i], name)) return stage_gains[i];
    return NAN;
}
int SoapySDRDevice_setGain(void *d, int dir, size_t ch, double db) {
    if (is_hack || !rx(dir, ch) || db < 0 || db > 25) return -2;
    gain = round(db);
    return 0;
}
double SoapySDRDevice_getGain(void *d, int dir, size_t ch) {
    if (is_dual) return reductions[ch][0] + reductions[ch][1];
    gain_status = fault("gain-status") ? -1 : 0;
    return fault("gain") || !rx(dir, ch) ? NAN : gain;
}
void *SoapySDRDevice_setupStream(void *d, int dir, const char *fmt, size_t *ch, size_t n, Args *args) {
    if (dir != 1) { tx_calls++; return NULL; }
    if (d != &device || n != 1 || !ch || !rx(dir, *ch)) return NULL;
    if ((is_hack || is_play) && powered) return NULL;
    if (is_dual && settings[*ch][0]) return NULL;
    if (is_hack && !strcmp(fmt, "CS8")) { streams++; return &stream; }
    integer_stream = !strcmp(fmt, "CS16");
    if (!integer_stream && (is_local || is_remote || strcmp(fmt, "CF32"))) return NULL;
    if (is_remote) {
        if (!args || args->size != 2 || strcmp(arg(args, "remote:mtu"), "1400") ||
            strcmp(arg(args, "remote:window"), "65536")) return NULL;
    } else if (args) return NULL;
    streams++;
    return is_dual && *ch ? &stream_b : &stream;
}
int SoapySDRDevice_activateStream(void *d, void *s, int flags, long long ns, size_t n) {
    if (s == &stream_b) { active++; offset_b = 0; return 0; }
    if (s != &stream || flags || ns || n || fault("activate")) return -2;
    if (is_play && fault("fast-rates") && rate == 10660000) return -2;
    active++;
    attempts++;
    offset = 0;
    return 0;
}
// TEST_PLAY_LIVE: count samples in real time for that many seconds, then fail like an unplugged radio.
static int live(bool b, void *buffer, size_t n, int *flags, long long *ns) {
    static struct timespec began;
    size_t *pos = b ? &offset_b : &offset;
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    if (!began.tv_sec) began = now;
    if (*pos >= atof(getenv("TEST_PLAY_LIVE")) * rate) return -2;
    if (n > 4093) n = 4093;
    double spent = now.tv_sec - began.tv_sec + 1e-9 * (now.tv_nsec - began.tv_nsec);
    double due = (*pos + n) / rate - spent;
    if (due > 0) usleep(due * 1e6);
    uint32_t *out = buffer;
    for (size_t i = 0; i < n; i++) out[i] = *pos + i;
    if (is_dual) { *flags = 4; *ns = (long long)(1e9 / rate) * *pos; }
    *pos += n;
    return n;
}
int SoapySDRDevice_readStream(void *d, void *s, void **buffers, size_t n, int *flags, long long *ns, long timeout) {
    if (is_play && getenv("TEST_PLAY_LIVE")) return live(s == &stream_b, buffers[0], n, flags, ns);
    if (is_dual) {
        bool b = s == &stream_b;
        if (active != 2 || (b && fault("duo-lost"))) return -2;
        if (!getenv("TEST_FIXED") && (tuned[0] != 50050000 || tuned[1] != 51050000)) return -2;
        if (getenv("TEST_FIXED") && tuned[1] != 50050000) return -2;
        if (reductions[b][0] != 1+b || reductions[b][1] != 30+b) return -2;
        size_t *pos = b ? &offset_b : &offset;
        if (!reset_done[b] && ((!b && fault("startup-a") && *pos == 0) ||
                              (b && fault("startup-b") && *pos == 4093))) {
            // A fresh fixture starts after the lost block. Discard the full prefix again.
            reset_done[b] = true;
            *pos = 0;
            return -4;
        }
        if (b && fault("startup-repeat")) { usleep(1000); return -4; }
        if (b && fault("startup-abrupt")) { *flags = 8; return -4; }
        if (b && fault("startup-timeout")) return -1;
        if (b && fault("kept-first") && *pos == 100000) return -4;
        if (!b && fault("kept-later") && *pos == 104093) return -4;
        if (b && fault("kept-tail") && *pos == samples - 1) return -4;
        if (n > 4093) n = 4093;
        if (*pos + n > samples) return -2;
        *flags = getenv("TEST_UNTIMED") ? 0 : 4;
        *ns = 500LL * (*pos + (b && *pos > 100000 ? 17 : 0));
        int16_t *out = buffers[0];
        for (size_t i=0; i<2*n; i++) out[i] = native_iq[2*(*pos)+i] * (b ? -1 : 1);
        *pos += n;
        return n;
    }
    if (!active || s != &stream || timeout <= 0 || fault("timeout")) return -1;
    if (is_play && fault("startup-a") && !reset_done[0]) { reset_done[0] = true; return -4; }
    if (is_play && fault("crash-read")) _exit(23);
    if (is_play && fault("stall-read")) pause();
    if (offset == samples - 1 && (fault("overflow") || (fault("retry") && attempts == 1))) return -4;
    if (fault("abrupt")) *flags = 8;
    if (fault("timed-agc")) {
        *flags = 4;
        *ns = 1000000000LL + 500LL * offset;
    }
    if (n > 4093) n = 4093;
    if (offset + n > samples) return -2;
    if (is_hack) {
        int8_t *out = buffers[0];
        for (size_t i=0; i<2*n; i++) out[i] = (int8_t)(iq[2*offset+i]*128);
    } else if (integer_stream) {
        if (!native_iq) return -2;
        memcpy(buffers[0], native_iq + 2*offset, n*2*sizeof(int16_t));
    } else memcpy(buffers[0], iq + 2*offset, n*2*sizeof(float));
    offset += n;
    return (int)n;
}
int SoapySDRDevice_deactivateStream(void *d, void *s, int flags, long long ns) { active--; return 0; }
int SoapySDRDevice_closeStream(void *d, void *s) { if (!active || is_dual) streams--; return 0; }
