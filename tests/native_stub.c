/* Test both native receive ABIs. The caller owns the generated IQ. */
#include <stdint.h>
#include <stddef.h>

typedef struct {
    void *device, *context, *samples;
    int count;
    uint64_t lost;
    int type;
} Transfer;
typedef int (*Receiver)(Transfer *);
static Receiver receiver;
static int device, packed, is_hf;
int opened, running, gain;
uint64_t tuned;
Transfer block;

static int start(Receiver callback) {
    if (packed || !tuned || !block.samples || running) return -1;
    running = 1;
    receiver = callback;
    callback(&block);
    return 0;
}
int emit(void) { return running ? receiver(&block) : -1; }
static int rates(uint32_t *out, uint32_t n) {
    *out = n ? (is_hf ? 768000 : 2500000) : 1;
    return 0;
}
static int stop(void) { running = 0; return 0; }
static int release(void) { if (running) return -1; opened--; return 0; }
int airspyhf_open(void **out) { *out = &device; opened++; is_hf = 1; return 0; }
int airspyhf_get_samplerates(void *d, uint32_t *out, uint32_t n) { return rates(out,n); }
int airspyhf_set_samplerate(void *d, uint32_t hz) { return hz != 768000; }
int airspyhf_set_freq(void *d, uint32_t hz) { tuned = hz; return 0; }
int airspyhf_set_hf_agc(void *d, uint8_t mode) { return mode; }
int airspyhf_set_hf_att(void *d, uint8_t att) { gain = -6 * att; return att > 8; }
int airspyhf_start(void *d, Receiver cb, void *ctx) { return start(cb); }
int airspyhf_stop(void *d) { return stop(); }
int airspyhf_close(void *d) { return release(); }
int hydrasdr_open(void **out) { *out = &device; opened++; is_hf = 0; packed = 1; return 0; }
int hydrasdr_set_packing(void *d, uint8_t mode) { packed = mode; return 0; }
int hydrasdr_set_rf_bias(void *d, uint8_t enabled) { return enabled; }
int hydrasdr_get_samplerates(void *d, uint32_t *out, uint32_t n) { return packed || rates(out,n); }
int hydrasdr_set_samplerate(void *d, uint32_t hz) { return hz != 2500000 || !tuned; }
int hydrasdr_set_sample_type(void *d, int type) { block.type = type; return type != 2; }
int hydrasdr_set_freq(void *d, uint64_t hz) { tuned = hz; return 0; }
int hydrasdr_set_linearity_gain(void *d, uint8_t db) { gain = db; return db > 21; }
int hydrasdr_start_rx(void *d, Receiver cb, void *ctx) { return start(cb); }
int hydrasdr_stop_rx(void *d) { return stop(); }
int hydrasdr_close(void *d) { return release(); }
