#include "board/stm32f4/lladc_declarations.h"
#include "board/drivers/drivers.h"

// F413 ADC is 12-bit; full scale is 4095.
#define ADC_FULL_SCALE 4095U

static uint32_t adc_avdd_mV = 3300U;


void f4_adc_init(ADC_TypeDef *adc, uint32_t avdd_mV) {
  (void)adc;
  adc_avdd_mV = avdd_mV;

  // shared analog supply: enable the internal reference on VREF+ and the VREFINT buffer
  register_set(&(ADC->CCR), ADC_CCR_TSVREFE | ADC_CCR_VBATE, 0xC30000U);

  // power the ADC on. Sample times are programmed per conversion (see
  // adc_set_sample_time) instead of once here, matching the H7/lladc.h model.
  register_set(&(ADC1->CR2), ADC_CR2_ADON, 0xFF7F0F03U);
}

// Sample time is a per-channel field, and on this part the two registers cover
// different halves of the channel list (see board/stm32f4/inc/stm32f413xx.h):
//
//   ADC_SMPR1_SMP10_Pos = 0   ->  SMPR1 holds channels 10..19
//   ADC_SMPR2_SMP0_Pos  = 0   ->  SMPR2 holds channels  0..9
//
// The previous version had this backwards and additionally aimed the long
// sample time at channels 0/3/12 instead of the channels this board actually
// uses (2 = supply divider, 10 = SBU1, 13 = SBU2). Every real channel was left
// at the 3-cycle reset value, which is far too short for those high-impedance
// dividers: PandaState.voltage came back as 143..176 mV in the 00000018/19
// segments instead of ~12.1 V, and the SBU lines came back as 0.2/0.3 V --
// i.e. two near-zero noise samples whose comparison decides harness.status.
static void adc_set_sample_time(const adc_signal_t *sig) {
  const uint32_t shift = ((sig->channel < 10U) ? sig->channel : (sig->channel - 10U)) * 3U;
  volatile uint32_t *smpr = (sig->channel < 10U) ? &ADC1->SMPR2 : &ADC1->SMPR1;
  register_set(smpr, ((uint32_t) sig->sample_time) << shift, 0x7U << shift);
}

// Single-conversion injected sequence: JSQR[19:15] holds the channel, and the
// result lands in JDR1.
//
// The wait for JEOC is bounded. adc_get_raw() runs this with interrupts masked,
// so a conversion that never completes would otherwise wedge the whole MCU with
// no IRQ left to run the heartbeat-loop watchdog that main() relies on.
#define ADC_CONVERSION_TIMEOUT_US 1000U

static uint16_t adc_convert(const adc_signal_t *sig) {
  adc_set_sample_time(sig);
  register_set(&(ADC1->JSQR), ((uint32_t) sig->channel << 15U), 0x3FFFFFU);

  ADC1->SR &= ~(ADC_SR_JEOC);
  ADC1->CR2 |= ADC_CR2_JSWSTART;

  const uint32_t start = microsecond_timer_get();
  while (((ADC1->SR & ADC_SR_JEOC) == 0U) &&
         (get_ts_elapsed(microsecond_timer_get(), start) < ADC_CONVERSION_TIMEOUT_US)) {}

  if ((ADC1->SR & ADC_SR_JEOC) == 0U) {
    // adc_get_mV() maps a 0 sample to 0 mV, so a timeout can only degrade the
    // voltage/harness readings, never produce a wild number.
    return 0U;
  }
  return ADC1->JDR1;
}

uint16_t adc_get_raw(const adc_signal_t *sig) {
  // Two interrupt contexts share ADC1 and both rewrite JSQR/SMPRx before reading
  // JDR1: the USB control-request handler reads the supply voltage for the
  // health packet, and the 8 Hz tick handler (harness_tick) reads the two SBU
  // lines. An interrupt landing between the conversion start and the JDR1 read
  // hands this caller the *other* channel's sample. For the harness that is
  // worse than a bad reading: harness.status is derived from sbu1 < sbu2, and a
  // single wrong answer makes main() run can_init_all() + set_safety_mode(),
  // which clears the CAN TX queues and swaps CAN1/CAN3 -- the steering torque
  // command that was queued is dropped with no error reported anywhere.
  //
  // Serializing with a spin flag would deadlock here (both callers are ISRs), so
  // mask interrupts for the whole read.
  //
  // Today every IRQ is left at its default priority (nothing in the tree calls
  // NVIC_SetPriority), so the two callers cannot preempt each other anyway and
  // this is belt-and-braces. Keep it anyway: it makes the guarantee explicit and
  // it survives someone adding priorities later.
  //
  // Cost: ~10 us with interrupts masked at SAMPLETIME_480_CYCLES, ~10 Hz from the
  // USB path plus 8 Hz from the tick. The bounded wait in adc_convert() caps the
  // worst case at ADC_CONVERSION_TIMEOUT_US.
  uint16_t ret;
  ENTER_CRITICAL();
  ret = adc_convert(sig);
  EXIT_CRITICAL();
  return ret;
}

// ADC_SM_3 (supply plausibility) needs a calibrated VREFINT, which this F4 port
// doesn't have; the black board runs from a fixed 3.3 V rail.
void adc_check(uint32_t expected_avdd_mV) {
  (void)expected_avdd_mV;
}

uint32_t adc_get_mV(const adc_signal_t *sig) {
  uint32_t raw = adc_get_raw(sig);
  if (raw == 0U) {
    return 0U;
  }
  return (raw * adc_avdd_mV) / ADC_FULL_SCALE;
}