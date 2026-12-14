/* YP4 (SL6806) ROM USB service payload.
 *
 * Runs inside the boot ROM's USB RUNRAM handler (exec_ret), on a private
 * stack, at SRAM 0x806000 (above the ROM's own data and stack). The host
 * writes a struct svc_args at ARGS, runs `exec_ret 0x806001 64` and gets the
 * 64-byte reply (also left at RESULT).
 *
 * Facts used (docs/yp4/hardware.md): PMU bridge at 0x400F7104 with the
 * SL6801 command protocol (polls spaced, as the YP3 payload found a tight
 * loop fails); boot reason = ((PMU13 & 3) << 1) | (PMU14 & 1), 7 = USB
 * download in the stock bootloader, 0 = boot the firmware; PMU reset =
 * PMU20 bit 7. Flash is not done here: the SL6806 ROM's own flash commands
 * work and the host uses them.
 */
#include "svc.h"

#define ARGS    0x808000u
#define RESULT  0x808040u

#define PMU_CMD    0x400f7104u
#define PMU_OUT    0x400f7108u
#define PMU_IN     0x400f710cu
#define PMU_STATUS 0x400f7110u
#define START      0x80000000u

#define PMU_REASON_A 0x13u          /* bits 1:0: boot reason bits 2:1 */
#define PMU_REASON_B 0x14u          /* bit 0: boot reason bit 0; bits 7:1 charger settings */
#define PMU_RESET    0x20u          /* bit 7: PMU reset */

#define SVC_MAGIC   0x56533459u     /* "Y4SV" */
#define REPLY_MAGIC 0x50523459u     /* "Y4RP" */

enum op {
    OP_INFO = 0, OP_READ32 = 1, OP_WRITE32 = 2, OP_PMU_READ = 3,
    OP_PMU_WRITE = 4, OP_RESET = 5,
    OP_LCD_INIT = 6, OP_LCD_FILL = 7, OP_LCD_BACKLIGHT = 8, OP_CPU_CLOCK = 9, OP_LAUNCH = 10,
    OP_ADC_KEYS = 11, OP_SD_PROBE = 12,
};

struct svc_args { uint32_t magic, op, a0, a1, a2; };

static void delay(unsigned n)
{
    for (volatile unsigned i = 0; i < n; ++i) { }
}

/* One bridge transfer; polls spaced ~0.5 ms at the ROM's clock (GUESS). */
static int pmu_xfer(uint32_t index, int writing, uint32_t *value)
{
    uint32_t cmd = (index << 8) | (writing ? 0x40000060u : 0x40000061u);
    if ((R32(PMU_CMD) & START) || (R32(PMU_STATUS) & 0xf000u)) return ST_PMU;
    if (writing) W32(PMU_OUT, *value & 0xffu);
    W32(PMU_CMD, cmd);
    if (R32(PMU_CMD) != cmd) return ST_PMU;
    W32(PMU_CMD, cmd | START);
    for (unsigned poll = 0; poll < 64; ++poll) {
        delay(5000);
        uint32_t v = R32(PMU_CMD);
        if (v & START) continue;
        if (v != cmd) return ST_PMU;
        if (!writing) *value = R32(PMU_IN) & 0xffu;
        return (R32(PMU_STATUS) & 0xf000u) ? ST_PMU : ST_OK;
    }
    return ST_PMU;
}

static int pmu_rmw(uint32_t index, uint32_t clear, uint32_t set, uint32_t *after)
{
    uint32_t v;
    int r = pmu_xfer(index, 0, &v);
    if (r) return r;
    v = (v & ~clear) | set;
    if ((r = pmu_xfer(index, 1, &v))) return r;
    return pmu_xfer(index, 0, after);
}

/* Set the boot reason (0..7, only its 3 bits change), then PMU reset. On
 * success this never returns: the chip resets under the ROM. */
static int reset(uint32_t reason, uint32_t *out)
{
    uint32_t a, b, c;
    int r;
    if (reason > 7) return ST_BAD_ARGS;
    if ((r = pmu_rmw(PMU_REASON_B, 1u, reason & 1u, &b)) ||
        (r = pmu_rmw(PMU_REASON_A, 3u, reason >> 1, &a)))
        return r;
    out[0] = a; out[1] = b;
    if ((((a & 3u) << 1) | (b & 1u)) != reason) return ST_PMU;
    if ((r = pmu_xfer(PMU_RESET, 0, &c))) return r;
    c |= 0x80u;
    if ((r = pmu_xfer(PMU_RESET, 1, &c))) return r;
    for (;;) delay(1000);
}

/* Processor clock: SysTick on the processor clock (CLKSOURCE = 1) over
 * 10 ms of the 1 MHz counter at 0x40082104 (hardware.md). This core has no
 * DWT cycle counter (DWT_CTRL NOCYCCNT). Returns Hz; SysTick left off. */
#define SYST_CSR 0xe000e010u
#define SYST_RVR 0xe000e014u
#define SYST_CVR 0xe000e018u
#define US_COUNTER 0x40082104u
static uint32_t cpu_clock(void)
{
    uint32_t csr = R32(SYST_CSR), rvr = R32(SYST_RVR);
    W32(SYST_CSR, 0);
    W32(SYST_RVR, 0xffffffu);
    W32(SYST_CVR, 0);
    uint32_t t0 = R32(US_COUNTER);
    while (R32(US_COUNTER) == t0) { }
    t0 = R32(US_COUNTER);
    W32(SYST_CSR, 5u);                  /* enable, processor clock, no IRQ */
    uint32_t start = R32(SYST_CVR);
    while (R32(US_COUNTER) - t0 < 10000u) { }
    uint32_t end = R32(SYST_CVR);
    W32(SYST_CSR, csr);
    W32(SYST_RVR, rvr);
    return ((start - end) & 0xffffffu) * 100u;
}

/* Hand the CPU to an image loaded in SRAM. We run inside the ROM's USB
 * interrupt (handler mode): interrupts off, every NVIC line disabled and
 * its pending bit cleared, SysTick off, VTOR = VTOR_ADDR (0 = leave), then
 * an exception return to thread mode on the MSP with a made-up frame whose
 * PC is ENTRY and whose SP ends at SP. PRIMASK stays set: the image enables
 * interrupts when it is ready. The ROM's USB stops answering. */
#define NVIC_ICER0 0xe000e180u
#define NVIC_ICPR0 0xe000e280u
#define SCB_ICSR   0xe000ed04u
#define SCB_VTOR   0xe000ed08u
static void __attribute__((noreturn)) launch(uint32_t entry, uint32_t sp, uint32_t vtor)
{
    __asm__ volatile ("cpsid i" ::: "memory");
    W32(SYST_CSR, 0);
    for (unsigned i = 0; i < 8; ++i) {
        W32(NVIC_ICER0 + 4u * i, 0xffffffffu);
        W32(NVIC_ICPR0 + 4u * i, 0xffffffffu);
    }
    W32(SCB_ICSR, (1u << 27) | (1u << 25));     /* PendSV, SysTick pending: clear */
    if (vtor) W32(SCB_VTOR, vtor);
    uint32_t *frame = (uint32_t *)((sp & ~7u) - 32u);
    for (unsigned i = 0; i < 5; ++i) frame[i] = 0;
    frame[5] = 0xffffffffu;                     /* LR */
    frame[6] = entry & ~1u;                     /* PC */
    frame[7] = 0x01000000u;                     /* xPSR: Thumb */
    __asm__ volatile ("dsb\n isb\n msr msp, %0\n bx %1"
                      :: "r"(frame), "r"(0xfffffff9u) : "memory");
    __builtin_unreachable();
}

void svc_main(uint32_t caller_msp, uint32_t *reply);
void svc_main(uint32_t caller_msp, uint32_t *reply)
{
    const volatile struct svc_args *a = (const volatile struct svc_args *)ARGS;
    uint32_t *res = (uint32_t *)RESULT;
    for (int i = 0; i < 16; ++i) res[i] = 0;
    res[0] = REPLY_MAGIC;
    res[1] = a->op;
    int st = ST_OK;
    if (a->magic != SVC_MAGIC) {
        st = ST_BAD_ARGS;
    } else switch (a->op) {
    case OP_INFO: {
        uint32_t ipsr, primask, control;
        __asm__ volatile ("mrs %0, ipsr" : "=r"(ipsr));
        __asm__ volatile ("mrs %0, primask" : "=r"(primask));
        __asm__ volatile ("mrs %0, control" : "=r"(control));
        res[3] = caller_msp; res[4] = ipsr; res[5] = primask; res[6] = control;
        res[7] = R32(0xe000ed08u);  /* VTOR */
        res[8] = R32(0xe000ed00u);  /* CPUID */
        res[9] = (uint32_t)(uintptr_t)reply;
        break;
    }
    case OP_READ32:
        res[3] = R32(a->a0);
        break;
    case OP_WRITE32:
        W32(a->a0, a->a1);
        res[3] = R32(a->a0);
        break;
    case OP_PMU_READ:
        st = pmu_xfer(a->a0, 0, &res[3]);
        break;
    case OP_PMU_WRITE: {
        uint32_t v = a->a1;
        if ((st = pmu_xfer(a->a0, 1, &v)) == ST_OK)
            st = pmu_xfer(a->a0, 0, &res[3]);
        break;
    }
    case OP_RESET:
        st = reset(a->a0, &res[3]);
        break;
    case OP_LAUNCH:
        if (!(a->a0 & 1u) || a->a1 < 0x808100u || a->a1 > 0x900000u) {
            st = ST_BAD_ARGS;
            break;
        }
        launch(a->a0, a->a1, a->a2);
    case OP_CPU_CLOCK:
        res[3] = cpu_clock();
        break;
    case OP_LCD_INIT:
        st = lcd_init(&res[3]);
        break;
    case OP_LCD_FILL:
        st = lcd_fill(a->a0, a->a1, &res[3]);
        break;
    case OP_LCD_BACKLIGHT:
        st = lcd_backlight(a->a0, &res[3]);
        break;
    case OP_ADC_KEYS:
        st = adc_keys(&res[3]);
        break;
    case OP_SD_PROBE:
        st = sd_probe(a->a0, &res[3]);
        break;
    default:
        st = ST_BAD_ARGS;
    }
    res[2] = (uint32_t)st;
    for (int i = 0; i < 16; ++i) reply[i] = res[i];
}
