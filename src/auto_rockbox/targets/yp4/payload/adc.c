/* YP4 key ADC test (host tooling, not a driver): brings the ADC up the way
 * stock's ADC set-up orders its writes (re-yp4 keys fact sheet: clock id
 * 0x54 = 0x40080078/0x40080068 bit 20; +0x10/+0x18/+0x0C = 0, +0x04 =
 * 0x2a800, +0x00 = 0x80180000, then per key channel config 0x0fff33a0,
 * mode 0xE, +0x0C and +0x00 bit), key pads analog, detect pads GPIO input
 * with pull-up, then reports the samples. */
#include "svc.h"

#define ADC          0x40096000u
#define ADC_CTRL     (ADC + 0x00u)
#define ADC_RUN      (ADC + 0x04u)
#define ADC_0C       (ADC + 0x0cu)
#define ADC_MODE0    (ADC + 0x10u)
#define ADC_MODE1    (ADC + 0x18u)
#define ADC_CFG(ch)  (ADC + 0x20u + (ch) * 0x10u)
#define ADC_DATA(ch) (ADC + 0x24u + (ch) * 0x10u)
#define CLK_A        0x40080078u
#define CLK_B        0x40080068u
#define CLK_BIT      (1u << 20)
#define COUNTER      0x40082104u     /* 1 MHz */

#define BANK1        0x40081040u
#define MUX(pin)     (BANK1 + ((pin) >> 3) * 4u)
#define DRIVE        (BANK1 + 0x14u)
#define PULLA        (BANK1 + 0x24u)
#define PULLB        (BANK1 + 0x2cu)
#define INPUT        (BANK1 + 0x10u)

static const unsigned key_channels[] = { 0, 2, 3, 9 };
static const unsigned key_pads[] = { 9, 2, 1, 0 };      /* pad 1.N per channel */
static const unsigned detect_pads[] = { 5, 6, 7 };      /* jack, SD, pad 1.7 */

static void wait_us(uint32_t us)
{
    uint32_t t0 = R32(COUNTER);
    while (R32(COUNTER) - t0 < us) { }
}

static void pad(unsigned pin, unsigned mux, unsigned pull_a, unsigned pull_b)
{
    unsigned m = (pin & 7u) * 4u, p = pin * 2u;
    rmw32(MUX(pin), 0xfu << m, mux << m);
    rmw32(DRIVE, 3u << p, 0);
    rmw32(PULLA, 3u << p, pull_a << p);
    rmw32(PULLB, 3u << p, pull_b << p);
}

static int adc_start(void)
{
    rmw32(CLK_A, 0, CLK_BIT);
    rmw32(CLK_B, 0, CLK_BIT);
    uint32_t t0 = R32(COUNTER);
    while (!(R32(CLK_B) & CLK_BIT))
        if (R32(COUNTER) - t0 > 1000u) return ST_BAD_ARGS;
    wait_us(2);
    W32(ADC_MODE0, 0);
    W32(ADC_MODE1, 0);
    W32(ADC_0C, 0);
    W32(ADC_RUN, 0x0002a800u);
    W32(ADC_CTRL, 0x80180000u);
    wait_us(5);
    for (unsigned i = 0; i < 4; ++i) {
        unsigned ch = key_channels[i];
        W32(ADC_CFG(ch), 0x0fff33a0u);
        if (ch < 8) rmw32(ADC_MODE0, 0xfu << (ch * 4), 0xeu << (ch * 4));
        else rmw32(ADC_MODE1, 0xfu << ((ch - 8) * 4), 0xeu << ((ch - 8) * 4));
        rmw32(ADC_0C, 0, 1u << ch);
        rmw32(ADC_CTRL, 0, 1u << ch);
        pad(key_pads[i], 0xf, 0, 0);
    }
    for (unsigned i = 0; i < 3; ++i)
        pad(detect_pads[i], 0, 2, 2);
    wait_us(5000);
    return ST_OK;
}

/* OUT: samples of channels 0, 2, 3, 9, bank 1's input word, ADC CTRL */
int adc_keys(uint32_t *out)
{
    int st = ST_OK;
    if (!(R32(ADC_CTRL) & 0x80000000u) || !(R32(ADC_CTRL) & 1u))
        st = adc_start();
    for (unsigned i = 0; i < 4; ++i)
        out[i] = R32(ADC_DATA(key_channels[i]));
    out[4] = R32(INPUT);
    out[5] = R32(ADC_CTRL);
    return st;
}
