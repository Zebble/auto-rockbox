/* Shared by the YP4 service payload's sources. */
#ifndef YP4_SVC_H
#define YP4_SVC_H
#include <stdint.h>

#define R32(a)   (*(volatile uint32_t *)(uintptr_t)(a))
#define W32(a,v) (*(volatile uint32_t *)(uintptr_t)(a) = (uint32_t)(v))

static inline void rmw32(uint32_t a, uint32_t clear, uint32_t set)
{
    W32(a, (R32(a) & ~clear) | set);
}

enum status {
    ST_OK = 0, ST_BAD_ARGS = 1, ST_PMU = 9,
    ST_LCD_BUSY = 10,           /* the LCDC stayed busy (status bits 30:29) */
    ST_LCD_DONE = 11,           /* a transfer never reported done (bit 31) */
};

/* Display test (lcd.c). OUT gets up to 12 result words. */
int lcd_init(uint32_t *out);
int lcd_fill(uint32_t colour, uint32_t pattern, uint32_t *out);
int lcd_backlight(uint32_t level, uint32_t *out);
/* Key ADC test (adc.c): OUT gets 6 words */
int adc_keys(uint32_t *out);
/* SD host probe (sd.c): OUT gets 8 words */
int sd_probe(uint32_t which, uint32_t *out);
#endif
