/* YP4 SD host probe (host tooling, not a driver): brings one SD host up in
 * the order re-yp4/out/sd-facts.md gives (pads, card clock, gate cycle,
 * controller setup), sends CMD0 and CMD8 at ~375 kHz and reports what came
 * back. a0 = host: 0 = A (0x40003000, pads 1.12-1.17 mux 2), 1 = B
 * (0x40004000, pads 3.1-3.6 mux 0xB). */
#include "svc.h"

#define COUNTER 0x40082104u

struct pad { uint8_t pin, drive, pull_a, pull_b; };
struct host {
    uint32_t base, gate_bit, clk_sel, bank, mux;
    struct pad pads[6];
};
/* Pads in the facts' order: (CMD?), x, x, x, x, (CLK?) */
static const struct host hosts[2] = {
    { 0x40003000u, 1u << 4, 0x40080080u, 0x40081040u, 2u,
      { {14, 3, 2, 0}, {13, 2, 2, 2}, {15, 3, 2, 2}, {16, 3, 2, 2},
        {17, 3, 2, 2}, {12, 3, 0, 0} } },
    { 0x40004000u, 1u << 11, 0x40080084u, 0x400810c0u, 0xbu,
      { {4, 3, 2, 0}, {5, 2, 2, 2}, {1, 3, 2, 2}, {2, 3, 2, 2},
        {3, 3, 2, 2}, {6, 3, 0, 0} } },
};

#define GATE_ACK 0x40080064u
#define GATE_REQ 0x40080074u

static void wait_us(uint32_t us)
{
    uint32_t t0 = R32(COUNTER);
    while (R32(COUNTER) - t0 < us) { }
}

static void pad(uint32_t bank, const struct pad *p, uint32_t mux)
{
    unsigned m = (p->pin & 7u) * 4u, s = (p->pin & 15u) * 2u, w = (p->pin >> 4) * 4u;
    rmw32(bank + (p->pin >> 3) * 4u, 0xfu << m, mux << m);
    rmw32(bank + 0x14u + w, 3u << s, (uint32_t)p->drive << s);
    rmw32(bank + 0x24u + w, 3u << s, (uint32_t)p->pull_a << s);
    rmw32(bank + 0x2cu + w, 3u << s, (uint32_t)p->pull_b << s);
}

/* Poll +0x34 for command done or an error; the events seen */
static uint32_t wait_cmd(uint32_t b)
{
    uint32_t t0 = R32(COUNTER), ev = 0;
    while (R32(COUNTER) - t0 < 100000u) {
        ev = R32(b + 0x34u);
        if (ev & 0x304u) break;
    }
    return ev;
}

static int send(uint32_t b, uint32_t cmd, uint32_t arg, uint32_t *ev, uint32_t *resp)
{
    uint32_t t0 = R32(COUNTER);
    while (R32(b + 0x04u) & 0x80000000u)
        if (R32(COUNTER) - t0 > 100000u) return ST_BAD_ARGS;
    W32(b + 0x34u, 0xbfc6u);
    W32(b + 0x08u, arg);
    W32(b + 0x04u, cmd);
    *ev = wait_cmd(b);
    *resp = R32(b + 0x38u);
    W32(b + 0x34u, 0xbfc6u);
    return ST_OK;
}

/* OUT: gate ok, CTRL after setup, CMD0 events, CMD8 events, CMD8 resp0,
 * STATUS after CMD8, ACMD41 events (after CMD55), ACMD41 resp0 */
int sd_probe(uint32_t which, uint32_t *out)
{
    if (which > 1) return ST_BAD_ARGS;
    const struct host *h = &hosts[which];
    uint32_t b = h->base;

    for (unsigned i = 0; i < 6; ++i)
        pad(h->bank, &h->pads[i], h->mux);
    /* card clock: off, crystal source, /64, on */
    rmw32(h->clk_sel, 1u, 0);
    rmw32(h->clk_sel, (1u << 4) | (0xfu << 16) | (1u << 8), (7u << 16) | (1u << 8));
    wait_us(10);
    rmw32(h->clk_sel, 0, 1u);
    /* gate cycle */
    rmw32(GATE_ACK, h->gate_bit, 0);
    rmw32(GATE_REQ, h->gate_bit, 0);
    wait_us(5000);
    rmw32(GATE_REQ, 0, h->gate_bit);
    rmw32(GATE_ACK, 0, h->gate_bit);
    uint32_t t0 = R32(COUNTER);
    while (!(R32(GATE_ACK) & h->gate_bit))
        if (R32(COUNTER) - t0 > 10000u) { out[0] = 0; return ST_BAD_ARGS; }
    out[0] = 1;
    /* controller setup */
    rmw32(b, 0, 7u);
    t0 = R32(COUNTER);
    while (R32(b) & 7u)
        if (R32(COUNTER) - t0 > 10000u) return ST_BAD_ARGS;
    rmw32(b, 0xc0000000u, 0x40000000u);
    W32(b + 0x04u, 0x80200000u);
    t0 = R32(COUNTER);
    while (R32(b + 0x04u) & 0x80000000u)
        if (R32(COUNTER) - t0 > 10000u) return ST_BAD_ARGS;
    W32(b + 0x34u, 4u);
    rmw32(b + 0x4cu, 0x7fff0fffu, 0x20070008u);
    W32(b + 0x64u, 0xfffu);
    rmw32(b + 0x100u, 0, 2u);
    W32(b + 0x14u, 0xffffff40u);
    rmw32(b + 0x18u, 1u, 0);
    W32(b, 0x40000000u);
    out[1] = R32(b);
    wait_us(2000);

    uint32_t ev, resp;
    if (send(b, 0x8000a400u, 0, &ev, &resp)) return ST_BAD_ARGS;
    out[2] = ev;
    wait_us(1000);
    if (send(b, 0x80002548u, 0x1aau, &ev, &resp)) return ST_BAD_ARGS;
    out[3] = ev; out[4] = resp; out[5] = R32(b + 0x48u);
    if (send(b, 0x80002577u, 0, &ev, &resp)) return ST_BAD_ARGS;
    if (send(b, 0x80002569u, 0xc0100000u, &ev, &resp)) return ST_BAD_ARGS;
    out[6] = ev; out[7] = resp;
    return ST_OK;
}
