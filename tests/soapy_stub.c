/* Minimal SoapySDR 0.8 C boundary for the CLI tests. IQ comes from airsweeper.synth. */
#include <math.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

typedef struct { size_t size; char **keys, **vals; } Args;
typedef struct { double minimum, maximum, step; } Range;
static char *keys[] = {"driver", "serial"};
static char *values[] = {"bladerf", "standin"};
static char *second[] = {"bladerf", "other"};
static Args found[] = {{2, keys, values}, {2, keys, second}};
static char *modules[] = {"/modules/libbladeRFSupport.so"};
static int device, stream, quiet;
static double rate;
double gain;
size_t offset;
int opened, active, streams, allocated, attempts;
float *iq;
size_t samples;

static bool fault(const char *name) {
    const char *value = getenv("TEST_SOAPY_FAULT");
    return value && !strcmp(value, name);
}
const char *SoapySDR_getABIVersion(void) { return fault("abi") ? "0.7" : "0.8"; }
void SoapySDR_setLogLevel(int level) { quiet = level == 0; }
char **SoapySDR_listModules(size_t *n) {
    *n = fault("module") ? 0 : 1;
    allocated++;
    return modules;
}
void SoapySDRStrings_clear(char ***p, size_t n) { allocated--; }
Args *SoapySDRDevice_enumerateStrArgs(const char *filter, size_t *n) {
    values[1] = fault("permission") ? "ANY" : "standin";
    second[1] = fault("duplicate") ? "standin" : "other";
    *n = quiet && !strcmp(filter, "driver=bladerf") ? (fault("two") || fault("duplicate") ? 2 : 1) : 0;
    allocated++;
    return found;
}
int SoapySDRDevice_lastStatus(void) { return 0; }
void SoapySDRKwargsList_clear(Args *p, size_t n) { allocated--; }
void *SoapySDRDevice_make(const Args *args) {
    if (args->size != 2 || strcmp(args->keys[0], "driver") || strcmp(args->vals[0], "bladerf") ||
        strcmp(args->keys[1], "serial") || strcmp(args->vals[1], fault("two") ? "other" : "standin")) return NULL;
    opened++;
    return &device;
}
Args SoapySDRDevice_getHardwareInfo(void *d) {
    allocated++;
    return found[fault("two") || fault("swapped")];
}
void SoapySDRKwargs_clear(Args *p) { allocated--; }
int SoapySDRDevice_unmake(void *d) { if (d == &device && !streams) opened--; return 0; }
Range *SoapySDRDevice_getFrequencyRange(void *d, int dir, size_t ch, size_t *n) {
    static Range band = {40000000, 0, 1};
    band.maximum = fault("wide") ? 3000000000.0 : 300000000;
    *n = d == &device && dir == 1 && !ch && !fault("range");
    allocated++;
    return &band;
}
Range *SoapySDRDevice_getSampleRateRange(void *d, int dir, size_t ch, size_t *n) {
    static Range rates = {1000000, 2000000, 1};
    *n = 1;
    allocated++;
    return &rates;
}
void SoapySDR_free(void *p) { allocated--; }
Range SoapySDRDevice_getGainRange(void *d, int dir, size_t ch) { return (Range){0, 25, 1}; }
int SoapySDRDevice_setSampleRate(void *d, int dir, size_t ch, double hz) { rate = hz; return 0; }
double SoapySDRDevice_getSampleRate(void *d, int dir, size_t ch) { return fault("rate") ? rate/2 : rate; }
int SoapySDRDevice_setFrequency(void *d, int dir, size_t ch, double hz, Args *args) {
    return dir != 1 || ch || args || hz != 50050000;
}
int SoapySDRDevice_setGainMode(void *d, int dir, size_t ch, bool automatic) { return automatic; }
int SoapySDRDevice_setGain(void *d, int dir, size_t ch, double db) {
    if (dir != 1 || ch || db < 0 || db > 25) return -2;
    gain = round(db);
    return 0;
}
double SoapySDRDevice_getGain(void *d, int dir, size_t ch) {
    return fault("gain") || dir != 1 || ch ? NAN : gain;
}
void *SoapySDRDevice_setupStream(void *d, int dir, const char *fmt, size_t *ch, size_t n, Args *args) {
    if (d != &device || dir != 1 || strcmp(fmt, "CF32") || n != 1 || !ch || *ch || args) return NULL;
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
    if (offset == samples - 1 && (fault("overflow") || (fault("retry") && attempts == 1))) return -4;
    if (fault("abrupt")) *flags = 8;
    if (n > 4093) n = 4093;
    if (offset + n > samples) return -2;
    memcpy(buffers[0], iq + 2*offset, n*2*sizeof(float));
    offset += n;
    return (int)n;
}
int SoapySDRDevice_deactivateStream(void *d, void *s, int flags, long long ns) { active--; return 0; }
int SoapySDRDevice_closeStream(void *d, void *s) { if (!active) streams--; return 0; }
