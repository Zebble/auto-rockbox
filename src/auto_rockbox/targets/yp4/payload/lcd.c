/* YP4 display test from ROM USB: brings up the GC9307 panel on the SL6806
 * LCDC with programmed I/O and fills the screen, to answer whether the
 * display facts in docs/yp4/hardware.md ("Panel") are right. Written from
 * those facts only: the pads, the clock steps, the controller words, the
 * reset timing and the panel's init table listed there.
 *
 * Delays use the counter at 0x40082104, measured at 1.000 MHz in ROM USB
 * (hardware.md, "Boot chain"); a loop bound stands in if it does not move. Nothing here is tuned: longer
 * waits than the panel needs are harmless.
 */
#include "svc.h"

/* ---- pads (bank 4 = 0x40081100, bank 1 = 0x40081040) ---- */
#define BANK1 0x40081040u
#define BANK4 0x40081100u
#define MUX(b, pin)   ((b) + 0x00u + ((pin) >> 3) * 4u)   /* 4 bits per pad */
#define DIR(b, pin)   ((b) + 0x14u + ((pin) >> 4) * 4u)   /* 2 bits per pad */
#define PULLA(b, pin) ((b) + 0x24u + ((pin) >> 4) * 4u)
#define PULLB(b, pin) ((b) + 0x2cu + ((pin) >> 4) * 4u)
#define SET(b)        ((b) + 0x34u)
#define CLR(b)        ((b) + 0x38u)

#define MUX_GPIO_OUT 1u
#define MUX_LCD      7u
#define MUX_PWM      4u

/* Mux, level, drive field, pull fields A/B (2 bits each). */
static void pad(uint32_t bank, uint32_t pin, uint32_t mux, uint32_t level,
                uint32_t dir, uint32_t pull_a, uint32_t pull_b)
{
    uint32_t s4 = (pin & 7u) * 4u, s2 = (pin & 15u) * 2u;
    rmw32(MUX(bank, pin), 0xfu << s4, mux << s4);
    W32(level ? SET(bank) : CLR(bank), 1u << pin);
    rmw32(DIR(bank, pin), 3u << s2, dir << s2);
    rmw32(PULLA(bank, pin), 3u << s2, pull_a << s2);
    rmw32(PULLB(bank, pin), 3u << s2, pull_b << s2);
}

#define LCD_RESET_PIN 15u

/* ---- clocks ---- */
#define CLK_A      0x40080064u      /* bit 15: LCDC (GUESS: gate) */
#define CLK_B      0x40080074u      /* bit 15: LCDC (GUESS: reset) */
#define CLK_LCD    (1u << 15)
#define CLK_SEL_3F 0x4008010cu      /* bit 0 enable, bit 4 source 8, [11:8] divider - 1 */

/* ---- LCDC ---- */
#define LCDC        0x400d9000u
#define LCD_CFG0    (LCDC + 0x00u)
#define LCD_CFG1    (LCDC + 0x04u)
#define LCD_IF      (LCDC + 0x08u)
#define LCD_STATUS  (LCDC + 0x14u)
#define LCD_CTRL    (LCDC + 0x20u)
#define LCD_CMD     (LCDC + 0x24u)
#define LCD_COUNT   (LCDC + 0x28u)
#define LCD_FIFO    (LCDC + 0x30u)
#define LCD_PINSEL0 (LCDC + 0x40u)
#define LCD_PINSEL1 (LCDC + 0x44u)

#define ST_BUSY 0x60000000u
#define ST_DONE 0x80000000u
#define CTRL_START    (1u << 0)
#define CTRL_WRITE    (1u << 1)
#define CTRL_NO_DATA  (1u << 2)
#define CTRL_NO_CMD   (1u << 3)
#define CTRL_KIND     (7u << 1)
#define CTRL_CMDBYTES (3u << 8)
#define POLLS 2000000u

/* ---- panel ---- */
#define WIDTH  240u
#define HEIGHT 296u

/* ---- 1 MHz counter (measured in ROM USB) ---- */
#define US_LO 0x40082104u
static uint32_t timer_moved;

static void delay_ms(uint32_t ms)
{
    uint32_t t0 = R32(US_LO);
    /* At most ~ms * 1e6 loop passes: far beyond ms at any plausible clock. */
    for (uint32_t i = 0; i < (ms + 1u) * 1000000u; ++i) {
        uint32_t now = R32(US_LO);
        if (now != t0) timer_moved = 1;
        if (now - t0 > ms * 1000u) return;
    }
}

static int fail_step;
static int step;

static int wait(uint32_t mask, uint32_t want, int err)
{
    for (uint32_t i = 0; i < POLLS; ++i)
        if ((R32(LCD_STATUS) & mask) == want) return ST_OK;
    fail_step = step;
    return err;
}

static int transfer(uint32_t kind)
{
    int r;
    if ((r = wait(ST_BUSY, 0, ST_LCD_BUSY))) return r;
    W32(LCD_CTRL, (R32(LCD_CTRL) & ~(CTRL_KIND | CTRL_CMDBYTES)) | kind | CTRL_START);
    if ((r = wait(ST_DONE, ST_DONE, ST_LCD_DONE))) return r;
    W32(LCD_STATUS, ST_DONE);
    ++step;
    return ST_OK;
}

static int command(uint8_t c)
{
    W32(LCD_CMD, c);
    return transfer(CTRL_WRITE | CTRL_NO_DATA);
}

/* 1..4 bytes; the FIFO sends a word low byte first. */
static int data(uint32_t word, uint32_t bytes)
{
    W32(LCD_FIFO, word);
    W32(LCD_COUNT, bytes - 1u);
    return transfer(CTRL_WRITE | CTRL_NO_CMD);
}

/* The panel's init table (hardware.md, "Panel"): command, count, bytes;
 * a count of 0xff ends it. Delays: 0x80 in count = 120 ms after. */
#define DELAY120 0x80u
static const uint8_t init_table[] = {
    0xfe, 0, 0xef, 0,
    0x36, 1, 0x48,  0x3a, 1, 0x05,  0x84, 1, 0x40,  0x86, 1, 0x98,
    0x89, 1, 0x13,  0x8b, 1, 0x80,  0x8d, 1, 0x33,  0x8e, 1, 0x0f,
    0xb6, 3, 0x00, 0x00, 0x24,  0xe8, 2, 0x13, 0x00,  0xec, 3, 0x33, 0x00, 0xf0,
    0xff, 1, 0x62,  0x99, 1, 0x3e,  0x9d, 1, 0x4b,  0x98, 1, 0x3e,  0x9c, 1, 0x4b,
    0xc3, 1, 0x2a,  0xc4, 1, 0x14,  0xc9, 1, 0x34,
    0xf0, 6, 0x1d, 0x21, 0x0c, 0x0b, 0x06, 0x43,
    0xf1, 6, 0x56, 0x78, 0x94, 0x2c, 0x2d, 0xaf,
    0xf2, 6, 0x1d, 0x21, 0x0c, 0x0b, 0x06, 0x43,
    0xf3, 6, 0x56, 0x78, 0x94, 0x2c, 0x2d, 0xaf,
    0x2a, 4, 0x00, 0x00, 0x00, 0xef,  0x2b, 4, 0x00, 0x00, 0x01, 0x27,
    0x44, 2, 0x00, 0x0a,
    0x11, DELAY120,  0x29, 0,  0x36, 1, 0x48,
    0x00, 0xff,
};

static int send_table(void)
{
    int r;
    for (unsigned i = 0; init_table[i + 1] != 0xffu; ) {
        uint8_t c = init_table[i], n = init_table[i + 1];
        if ((r = command(c))) return r;
        i += 2;
        if (n == DELAY120) { delay_ms(120); continue; }
        for (unsigned j = 0; j < n; ++j, ++i)
            if ((r = data(init_table[i], 1))) return r;
    }
    return ST_OK;
}

static void report(uint32_t *out)
{
    out[0] = (uint32_t)fail_step;
    out[1] = R32(LCD_STATUS);
    out[2] = R32(LCD_CTRL);
    out[3] = R32(LCD_IF);
    out[4] = R32(CLK_A);
    out[5] = R32(CLK_B);
    out[6] = R32(CLK_SEL_3F);
    out[7] = timer_moved;
    out[8] = (uint32_t)step;
}

int lcd_init(uint32_t *out)
{
    int r;
    step = 0; fail_step = -1; timer_moved = 0;

    /* Bus pads: mux 7, drive 3, no pull. Reset: GPIO out, high, pull-up. */
    static const uint8_t bus[] = { 0, 8, 10, 11 };
    for (unsigned i = 0; i < sizeof bus; ++i)
        pad(BANK4, bus[i], MUX_LCD, 0, 3, 0, 0);
    pad(BANK4, LCD_RESET_PIN, MUX_GPIO_OUT, 1, 0, 2, 2);

    /* Clock: both bit-15s low twice 100 us apart, then up; then clock
     * 0x3f = source 8 / 3, enabled. */
    rmw32(CLK_A, CLK_LCD, 0); rmw32(CLK_B, CLK_LCD, 0);
    delay_ms(1);
    rmw32(CLK_A, CLK_LCD, 0); rmw32(CLK_B, CLK_LCD, 0);
    delay_ms(1);
    rmw32(CLK_B, 0, CLK_LCD); rmw32(CLK_A, 0, CLK_LCD);
    rmw32(CLK_SEL_3F, 0xf10u, 0x210u);
    rmw32(CLK_SEL_3F, 0, 1u);

    /* Controller words. +0x20 [21:20] = 0: bytes go out as written. */
    rmw32(LCD_IF, (1u << 3) | 1u, 1u);
    W32(LCD_CFG0, 0);
    rmw32(LCD_CFG1, (1u << 1) | (1u << 2) | (1u << 5) | (1u << 6), 1u << 3);
    rmw32(LCD_CTRL, (3u << 20) | (0xfu << 12) | (3u << 10) | (1u << 4) | (3u << 16),
          3u << 10);
    W32(LCD_PINSEL0, 0xbbbbbbbdu);
    W32(LCD_PINSEL1, 0xbbbbc1b0u);

    /* Reset pulse: high 10 ms, low 10 ms, high 120 ms. */
    W32(SET(BANK4), 1u << LCD_RESET_PIN); delay_ms(10);
    W32(CLR(BANK4), 1u << LCD_RESET_PIN); delay_ms(10);
    W32(SET(BANK4), 1u << LCD_RESET_PIN); delay_ms(120);

    r = send_table();
    report(out);
    return r;
}

/* RGB565 on the wire high byte first, two pixels per FIFO word. */
static uint32_t pixel_pair(uint32_t c)
{
    uint32_t wire = ((c >> 8) & 0xffu) | ((c & 0xffu) << 8);
    return wire | (wire << 16);
}

/* PATTERN 0: all COLOUR. 1: four bands top to bottom, red, green, blue,
 * white, with a COLOUR square at the top left (orientation, colour order
 * and byte order in one picture). */
int lcd_fill(uint32_t colour, uint32_t pattern, uint32_t *out)
{
    static const uint32_t bands[4] = { 0xf800u, 0x07e0u, 0x001fu, 0xffffu };
    int r;
    step = 0; fail_step = -1;
    if ((r = command(0x2a)) || (r = data(0x00u | 0x00u << 8 | 0x00u << 16 | (WIDTH - 1u) << 24, 4)) ||
        (r = command(0x2b)) ||
        (r = data(0x00u | 0x00u << 8 | ((HEIGHT - 1u) >> 8) << 16 | ((HEIGHT - 1u) & 0xffu) << 24, 4)) ||
        (r = command(0x2c)))
        goto done;
    for (uint32_t y = 0; y < HEIGHT; ++y) {
        uint32_t row = pattern ? bands[y * 4u / HEIGHT] : colour;
        for (uint32_t x = 0; x < WIDTH; x += 2) {
            uint32_t c = (pattern && x < 48u && y < 48u) ? colour : row;
            if ((r = data(pixel_pair(c), 4))) goto done;
        }
    }
done:
    report(out);
    return r;
}

/* LEVEL 0/1: pad 1.3 as a GPIO output at that level (backlight polarity
 * unknown). LEVEL 2: pad 1.3 back to the PWM mux (4) the facts name. */
int lcd_backlight(uint32_t level, uint32_t *out)
{
    if (level > 2) return ST_BAD_ARGS;
    if (level == 2)
        rmw32(MUX(BANK1, 3), 0xfu << 12, MUX_PWM << 12);
    else
        pad(BANK1, 3, MUX_GPIO_OUT, level, 0, 0, 0);
    out[0] = R32(MUX(BANK1, 3));
    out[1] = R32(BANK1 + 0x10u);
    return ST_OK;
}
