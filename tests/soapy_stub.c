/* Minimal SoapySDR 0.8 C boundary for the CLI tests. IQ comes from airsweeper.synth. */
#include <math.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <unistd.h>
#include <stdlib.h>
#include <string.h>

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
static bool is_play;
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
    if (!strcmp(driver, "sdrplay")) {
        if (fault("stall-open")) pause();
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
int SoapySDRDevice_writeSetting(void *d, const char *name, const char *value) {
    if (strcmp(name, "biasT_ctrl") || strcmp(value, "false") || fault("bias-write")) return -1;
    powered = fault("bias-stuck");
    return 0;
}
char *SoapySDRDevice_readSetting(void *d, const char *name) {
    allocated++;
    return powered ? "true" : "false";
}
static int gain_status;
int SoapySDRDevice_lastStatus(void) { return gain_status; }
void SoapySDRKwargsList_clear(Args *p, size_t n) { allocated--; }
void *SoapySDRDevice_make(const Args *args) {
    const char *driver = arg(args, "driver");
    is_local = !strcmp(driver, "fixture");
    is_remote = !strcmp(driver, "remote");
    is_play = !strcmp(driver, "sdrplay") || (is_remote && !strcmp(arg(args, "remote:driver"), "sdrplay"));
    if (is_play) {
        powered = true;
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
Args SoapySDRDevice_getHardwareInfo(void *d) {
    allocated++;
    return is_play ? play : is_remote ? remote : found[fault("two") || fault("swapped")];
}
size_t SoapySDRDevice_getNumChannels(void *d, int dir) {
    return d == &device && dir == 1 ? (is_local || is_remote ? 2 : 1) : 0;
}
char *SoapySDRDevice_getNativeStreamFormat(void *d, int dir, size_t ch, double *full) {
    if (d != &device || !rx(dir, ch)) return NULL;
    *full = fault("native-scale") ? NAN : (is_remote ? 4096 : is_local ? 8192 : 2048);
    allocated++;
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
    return !rx(dir, ch) || args || hz != 50050000;
}
bool SoapySDRDevice_hasGainMode(void *d, int dir, size_t ch) {
    return rx(dir, ch) && !is_local && !is_remote;
}
int SoapySDRDevice_setGainMode(void *d, int dir, size_t ch, bool automatic) {
    if (automatic && fault("timed-agc")) {
        gain = 17.5;
        return 0;
    }
    return automatic || !SoapySDRDevice_hasGainMode(d, dir, ch);
}
static char *ports[] = {"RX", "RX2"};
static char *stages[] = {"LNA", "Mixer", "VGA"};
static double stage_gains[3], correction, bandwidth;
static char *antenna, *clock_source, *time_source;
char **SoapySDRDevice_listAntennas(void *d, int dir, size_t ch, size_t *n) {
    allocated++; *n = rx(dir, ch) ? 2 : 0; return ports;
}
char **SoapySDRDevice_listGains(void *d, int dir, size_t ch, size_t *n) {
    allocated++; *n = rx(dir, ch) ? 3 : 0; return stages;
}
int SoapySDRDevice_setAntenna(void *d, int dir, size_t ch, const char *name) {
    if (!rx(dir, ch)) return -2;
    antenna = strcmp(name, "RX2") ? ports[0] : ports[1]; return 0;
}
char *SoapySDRDevice_getAntenna(void *d, int dir, size_t ch) { allocated++; return antenna; }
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
int SoapySDRDevice_setGainElement(void *d, int dir, size_t ch, const char *name, double db) {
    for (int i=0; i<3; i++) if (!strcmp(stages[i], name)) {
        stage_gains[i] = round(db); gain = stage_gains[0] + stage_gains[1] + stage_gains[2]; return 0;
    }
    return -2;
}
double SoapySDRDevice_getGainElement(void *d, int dir, size_t ch, const char *name) {
    for (int i=0; i<3; i++) if (!strcmp(stages[i], name)) return stage_gains[i];
    return NAN;
}
int SoapySDRDevice_setGain(void *d, int dir, size_t ch, double db) {
    if (!rx(dir, ch) || db < 0 || db > 25) return -2;
    gain = round(db);
    return 0;
}
double SoapySDRDevice_getGain(void *d, int dir, size_t ch) {
    gain_status = fault("gain-status") ? -1 : 0;
    return fault("gain") || !rx(dir, ch) ? NAN : gain;
}
void *SoapySDRDevice_setupStream(void *d, int dir, const char *fmt, size_t *ch, size_t n, Args *args) {
    if (d != &device || n != 1 || !ch || !rx(dir, *ch)) return NULL;
    integer_stream = !strcmp(fmt, "CS16");
    if (!integer_stream && (is_local || is_remote || strcmp(fmt, "CF32"))) return NULL;
    if (is_remote) {
        if (!args || args->size != 2 || strcmp(arg(args, "remote:mtu"), "1400") ||
            strcmp(arg(args, "remote:window"), "65536")) return NULL;
    } else if (args) return NULL;
    streams++;
    return &stream;
}
int SoapySDRDevice_activateStream(void *d, void *s, int flags, long long ns, size_t n) {
    if (s != &stream || flags || ns || n || fault("activate")) return -2;
    active++;
    attempts++;
    offset = 0;
    return 0;
}
int SoapySDRDevice_readStream(void *d, void *s, void **buffers, size_t n, int *flags, long long *ns, long timeout) {
    if (!active || s != &stream || timeout <= 0 || fault("timeout")) return -1;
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
    if (integer_stream) {
        if (!native_iq) return -2;
        memcpy(buffers[0], native_iq + 2*offset, n*2*sizeof(int16_t));
    } else memcpy(buffers[0], iq + 2*offset, n*2*sizeof(float));
    offset += n;
    return (int)n;
}
int SoapySDRDevice_deactivateStream(void *d, void *s, int flags, long long ns) { active--; return 0; }
int SoapySDRDevice_closeStream(void *d, void *s) { if (!active) streams--; return 0; }
